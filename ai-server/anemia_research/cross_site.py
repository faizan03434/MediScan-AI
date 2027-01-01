"""Development-only transfer comparisons. One fixed plan, no target-site adaptation."""

import argparse
import json
import platform
from pathlib import Path

import numpy as np
import torch
from .data import development, save, sha
from .dev_features import ARCHS
from .models import Head, load_head, meta, read_pinned
from .train import fit, metrics, predict

SITES = ("India", "Italy")
CHROMA = "chroma_ridge"
PREVIOUS = {
    "color": "c5a86be31f99de6c9e111ac06dae43ba74229e8fe9b2d8b9117b06606931eccc",
    "mobile": "1949599ee82a358c11e752f0690cec428ced0e72c7d482707932e0427ec6bd2e",
    "b4": "5c814a2628490384e04396d00942af98b47a32aaf0797d7226c25500572c1ff7",
}
PLAN = dict(
    seed=42,
    epochs=50,
    patience=8,
    batch=32,
    optimizer="AdamW",
    weight_decay=0.01,
    scheduler="cosine",
    loss="MSE",
    selection="source validation MAE",
    color_lr=0.01,
    encoder_lr=0.0001,
    ridge="standardized RGB fractions, lambda=n, unpenalized intercept",
    baseline="mean of fitting rows, site mean only for seen sites",
    bootstrap="10000 paired draws of target groups",
    research_only=True,
    clinical_approved=False,
)


def read(path):
    return json.loads(path.read_text())


def group_check(rows):
    for field in [
        "patient_id",
        "session_id",
        "group",
        "pixel_sha256",
        "sha256",
        "path",
    ]:
        sites = {}
        for r in rows:
            if r[field] and sites.setdefault(r[field], r["source"]) != r["source"]:
                raise ValueError("link across sites: " + field)


def folds(parts):
    n = len(parts["train"])
    rows = parts["train"] + parts["validation"]
    if set(r["source"] for r in rows) != set(SITES):
        raise ValueError("unexpected source")
    group_check(rows)
    for source in SITES:
        fit_ids = [i for i in range(n) if rows[i]["source"] == source]
        stop = [i for i in range(n, len(rows)) if rows[i]["source"] == source]
        target = [i for i, r in enumerate(rows) if r["source"] != source]
        if not fit_ids or not stop or not target:
            raise ValueError("empty fold")
        yield source, fit_ids, stop, target
    yield "mixed", list(range(n)), list(range(n, len(rows))), list(range(n, len(rows)))


def chroma(x):
    rgb = x[:, :3]
    total = rgb.sum(1, keepdim=True)
    if not (total > 0).all():
        raise ValueError("empty ROI")
    return rgb / total


def ridge(x, y, cfg):
    # Minimize mean squared error plus squared coefficients in standardized space.
    model = Head(cfg)
    model.center.copy_(x.mean(0))
    model.scale.copy_(x.std(0, unbiased=False).clamp_min(1e-5))
    model.offset.fill_(y.mean())
    z = (x - model.center) / model.scale
    beta = torch.linalg.solve(
        z.T @ z + len(y) * torch.eye(x.shape[1]), z.T @ (y - y.mean())
    )
    with torch.no_grad():
        model.fc[1].weight.copy_(beta[None])
    return model.eval()


def describe(y, pred, base, groups, fit_y):
    y, pred, base = [np.asarray(v, dtype=float) for v in (y, pred, base)]
    if not (len(y) == len(groups) == len(pred) == len(base)):
        raise ValueError("unaligned outcomes")
    units, index = np.unique(groups, return_inverse=True)
    ids = np.random.default_rng(42).integers(len(units), size=(10000, len(units)))
    counts = np.bincount(index)[ids].sum(1)

    def interval(values):
        draws = np.bincount(index, weights=values)[ids].sum(1) / counts
        return np.quantile(draws, [0.025, 0.975]).tolist()

    errors = np.abs(pred - y)
    delta = errors - np.abs(base - y)
    low, high = float(min(fit_y)), float(max(fit_y))
    return dict(
        **metrics(y, pred),
        groups=len(units),
        mae_interval=interval(errors),
        delta_mae=float(delta.mean()),
        delta_interval=interval(delta),
        worst_error=float(errors.max()),
        abs_error_gt_3=int((errors > 3).sum()),
        fit_range=[low, high],
        target_range=[float(y.min()), float(y.max())],
        below=int((y < low).sum()),
        above=int((y > high).sum()),
    )


def cache_inputs(cache, digest, parts, pin):
    if sha(cache / "index.json") != digest:
        raise ValueError("cache pin mismatch")
    hashes = read(cache / "index.json")
    if sha(cache / "inputs.json") != hashes["inputs.json"]:
        raise ValueError("cache header")
    info = read(cache / "inputs.json")
    if info["freeze"] != pin or info["input"] != {
        k: [r["sha256"] for r in rows] for k, rows in parts.items()
    }:
        raise ValueError("different partition")
    data = {}
    for arch in ARCHS:
        tensors = read_pinned(cache / (arch + ".pt"), hashes[arch + ".pt"])
        if tensors["meta"] != meta(arch, "hb", pin):
            raise ValueError("cache metadata")
        count = 1 if arch == "color" else 2
        dim = tensors["meta"]["features"]
        x = tensors["train"].reshape(len(parts["train"]), count, dim)
        data[arch] = (x, torch.cat([x[:, 0], tensors["validation"]]))
        if not all(torch.isfinite(t).all() for t in data[arch]):
            raise ValueError("invalid features")
    data[CHROMA] = (chroma(data["color"][0][:, 0])[:, None], chroma(data["color"][1]))
    return data


def run(root, split, pin, cache, digest, prior, out):
    torch.set_num_threads(3)
    torch.use_deterministic_algorithms(True)
    _, parts = development(root, split, pin)
    rows = parts["train"] + parts["validation"]
    data = cache_inputs(cache, digest, parts, pin)
    cross = list(folds(parts))
    out.mkdir(exist_ok=False, parents=True)
    plan = dict(
        **PLAN,
        freeze=pin,
        cache=digest,
        folds=cross,
        python=platform.python_version(),
        torch=str(torch.__version__),
        source={
            k: sha(Path(__file__).with_name(k))
            for k in (
                "models.py",
                "train.py",
                "cross_site.py",
                "dev_features.py",
                "data.py",
            )
        },
    )
    save(out / "plan.json", plan)
    y = torch.tensor([float(r["hb_g_dl"]) for r in rows])
    results = {}
    for name, train, stop, test in cross:
        directory = out / name
        directory.mkdir()
        fit_y = y[train]
        predictions = {"mean": np.full(len(test), float(fit_y.mean()))}
        if name == "mixed":
            site_means = {
                s: float(y[[i for i in train if rows[i]["source"] == s]].mean())
                for s in SITES
            }
            predictions["site"] = np.array(
                [site_means[rows[i]["source"]] for i in test]
            )
        pins = {}
        for arch, (aug, x) in data.items():
            torch.manual_seed(42)
            cfg = meta(arch if arch != CHROMA else "color", "hb", pin)
            if arch == CHROMA:
                cfg.update(
                    architecture=CHROMA,
                    features=3,
                    recipe="mean-foreground-rgb-fractions-v1",
                )
            if name == "mixed" and arch != CHROMA:
                d = prior / (arch + "1")
                path = d / "head.pt"
                h = PREVIOUS[arch]
                head = load_head(path, h, cfg)
                expected = read(d / "predictions.json")
                if [r["sha256"] for r in parts["validation"]] != [
                    r["image_sha256"] for r in expected
                ]:
                    raise ValueError("prior validation ordering")
                np.testing.assert_array_equal(
                    predict(head, x[test], False), [r["output"] for r in expected]
                )
            else:
                cfg.update(fold=name, plan=sha(out / "plan.json"))
                if arch == CHROMA:
                    head = ridge(x[train], fit_y, cfg)
                    epoch = None
                else:
                    a = aug[train]
                    head, epoch, history = fit(
                        cfg,
                        a.flatten(0, 1),
                        fit_y.repeat_interleave(a.shape[1]),
                        x[stop],
                        y[stop],
                        50,
                        0.01 if arch == "color" else 0.0001,
                    )
                    save(directory / (arch + "-history.json"), history)
                path = directory / (arch + ".pt")
                torch.save({"meta": cfg, "state": head.state_dict()}, path)
                h = sha(path)
                restored = load_head(path, h, cfg)
                np.testing.assert_array_equal(
                    predict(head, x[test], False), predict(restored, x[test], False)
                )
                head = restored
                save(
                    directory / (arch + ".json"), dict(meta=cfg, epoch=epoch, sha256=h)
                )
            pins[arch] = h
            predictions[arch] = predict(head, x[test], False)
        sites = np.array([rows[i]["source"] for i in test])
        groups = np.array([rows[i]["group"] for i in test])
        base = predictions["site" if name == "mixed" else "mean"]
        save(
            directory / "predictions.json",
            dict(
                indices=test,
                reference=y[test].tolist(),
                pins=pins,
                output={k: v.tolist() for k, v in predictions.items()},
            ),
        )
        results[name] = {}
        for site in ["all", *SITES] if name == "mixed" else sorted(set(sites)):
            mask = sites == site if site != "all" else np.ones(len(test), dtype=bool)
            results[name][site] = {
                k: describe(
                    y[test].numpy()[mask],
                    v[mask],
                    base[mask],
                    groups[mask],
                    fit_y.numpy(),
                )
                for k, v in predictions.items()
            }
        print(name, "complete", flush=True)
    save(out / "metrics.json", results)
    save(
        out / "hashes.json",
        {p.relative_to(out).as_posix(): sha(p) for p in out.rglob("*") if p.is_file()},
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for arg in ("root", "split", "cache", "prior", "out"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--pin", required=True)
    parser.add_argument("--cache-pin", required=True)
    args = parser.parse_args()
    run(
        args.root,
        args.split,
        args.pin,
        args.cache,
        args.cache_pin,
        args.prior,
        args.out,
    )
