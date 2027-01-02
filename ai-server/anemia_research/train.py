"""Train and replay a frozen-encoder head on development partitions only."""

import argparse
import copy
import platform
from importlib.metadata import version
from pathlib import Path
import random
import time
import numpy as np
import torch
from torch import nn
from sklearn.metrics import (
    confusion_matrix,
    precision_recall_fscore_support,
    roc_auc_score,
)

from .data import LABELS, development, save, sha
from .models import ARCHS, Head, backbone, features, load_head, meta


def metrics(y, p):
    y = np.asarray(y)
    p = np.asarray(p)
    if not np.isfinite(p).all():
        raise ValueError("invalid predictions")
    if p.ndim == 1:
        d = p - y
        return {
            "n": len(y),
            "mae": float(np.abs(d).mean()),
            "rmse": float(np.sqrt(np.mean(d * d))),
            "bias": float(d.mean()),
        }
    if (
        p.shape != (len(y), 2)
        or np.any(p < 0)
        or np.any(p > 1)
        or not np.allclose(p.sum(1), 1)
    ):
        raise ValueError("invalid probabilities")
    pred = p.argmax(1)
    pr, rc, f1, n = precision_recall_fscore_support(
        y, pred, labels=[0, 1], zero_division=0
    )
    both = bool(n.min())
    pos = p[:, 1]
    bins = np.minimum((pos * 10).astype(int), 9)
    return dict(
        accuracy=float((pred == y).mean()),
        balanced_accuracy=float(rc.mean()) if both else None,
        sensitivity=float(rc[1]) if n[1] else None,
        specificity=float(rc[0]) if n[0] else None,
        macro_f1=float(f1.mean()),
        precision=pr.tolist(),
        recall=rc.tolist(),
        f1=f1.tolist(),
        support=n.tolist(),
        confusion=confusion_matrix(y, pred, labels=[0, 1]).tolist(),
        roc_auc=float(roc_auc_score(y, pos)) if both else None,
        brier=float(np.mean((pos - y) ** 2)),
        ece10=float(sum(abs((pos - y)[bins == i].sum()) for i in range(10)) / len(y)),
    )


def weights(y):
    counts = torch.bincount(y, minlength=2)
    if len(counts) != 2 or not counts.min():
        raise ValueError("need both training classes")
    return len(y) / (2 * counts)


def predict(head, x, binary):
    with torch.no_grad():
        out = head.eval()(x)
        return (out.softmax(1) if binary else out[:, 0]).numpy()


def fit(spec, x, y, v, t, epochs, lr):
    binary = spec["target"] == "binary"
    head = Head(spec)
    head.center.copy_(x.mean(0))
    head.scale.copy_(x.std(0, unbiased=False).clamp_min(1e-5))
    if binary:
        criterion = nn.CrossEntropyLoss(weight=weights(y))
    else:
        head.offset.fill_(y.mean())
        head.spread.fill_(y.std(unbiased=False).clamp_min(0.001))
        criterion = nn.MSELoss()
    opt = torch.optim.AdamW(head.parameters(), lr=lr)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs)
    best = float("inf")
    history = []
    for epoch in range(1, epochs + 1):
        head.train()
        total = 0
        for idx in torch.randperm(len(x)).split(32):
            opt.zero_grad()
            out = head(x[idx])
            loss = criterion(out if binary else out[:, 0], y[idx])
            if not loss.isfinite():
                raise ValueError("nonfinite loss")
            loss.backward()
            opt.step()
            total += loss.item() * len(idx)
        scheduler.step()
        pred = predict(head, v, binary)
        m = metrics(t.numpy(), pred)
        score = -m["balanced_accuracy"] if binary else m["mae"]
        history.append(dict(epoch=epoch, loss=total / len(x), validation=m))
        if score < best:
            best = score
            selected = epoch
            state = copy.deepcopy(head.state_dict())
        elif epoch - selected >= 8:
            break
    head.load_state_dict(state)
    return head, selected, history


def run(args):
    spec, parts = development(args.root, args.split, args.pin)
    cfg = meta(args.arch, spec["target"], args.pin)
    binary = spec["target"] == "binary"
    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    seed = spec["seed"]
    random.seed(seed)
    torch.manual_seed(seed)
    np.random.seed(seed)
    torch.use_deterministic_algorithms(True)
    torch.set_num_threads(args.threads)
    lr = args.lr if args.lr is not None else (0.01 if args.arch == "color" else 0.0001)
    if not 1 <= args.epochs <= 50 or not 0 < lr <= 1:
        raise ValueError("invalid hyperparameters")
    src = Path(__file__).parent
    save(
        out / "run.json",
        dict(
            meta=cfg,
            epochs=args.epochs,
            lr=lr,
            batch=32,
            seed=seed,
            device=args.device,
            python=platform.python_version(),
            platform=platform.platform(),
            threads=args.threads,
            versions={
                pkg: version(pkg)
                for pkg in [
                    "torch",
                    "torchvision",
                    "scikit-learn",
                    "numpy",
                    "pillow",
                    "openpyxl",
                ]
            },
            code={
                p.name: sha(p)
                for p in [*src.glob("*.py"), src.parent / "training/skin_data_audit.py"]
            },
        ),
    )
    net = backbone(cfg, args.weights)
    if net is not None:
        net.to(args.device)

    def labels(rows):
        return torch.tensor(
            [LABELS.index(r["label"]) if binary else float(r["hb_g_dl"]) for r in rows]
        )

    rows = parts["validation"]
    t = labels(rows)
    start = time.perf_counter()
    v = features(rows, args.root, net, args.arch, False, args.device)
    elapsed = time.perf_counter() - start
    print("validation features", v.shape, round(elapsed, 2), flush=True)
    if args.replay:
        head = load_head(args.replay, args.checkpoint_pin, cfg)
        epoch = None
    else:
        train = parts["train"]
        x = features(train, args.root, net, args.arch, True, args.device)
        y = labels(train).repeat_interleave(2 if net is not None else 1)
        head, epoch, history = fit(cfg, x, y, v, t, args.epochs, lr)
        save(out / "history.json", history)
        path = out / "head.pt"
        torch.save(dict(meta=cfg, state=head.state_dict()), path)
        args.checkpoint_pin = sha(path)
        restored = load_head(path, args.checkpoint_pin, cfg)
        np.testing.assert_array_equal(
            predict(head, v, binary), predict(restored, v, binary)
        )
        head = restored
    preds = predict(head, v, binary)
    scores = metrics(t.numpy(), preds)
    sites = np.array([r["source"] for r in rows])
    per_site = {
        s: metrics(t.numpy()[sites == s], preds[sites == s]) for s in sorted(set(sites))
    }
    refs = {}
    if not binary:
        train_y = labels(parts["train"]).numpy()
        train_s = np.array([r["source"] for r in parts["train"]])
        refs["train_mean"] = metrics(t.numpy(), np.full(len(t), train_y.mean()))
        refs["site_mean"] = metrics(
            t.numpy(), np.array([train_y[train_s == s].mean() for s in sites])
        )
    save(
        out / "validation.json",
        dict(
            epoch=epoch,
            head_sha256=args.checkpoint_pin,
            validation=scores,
            by_source=per_site,
            controls=refs,
            feature_batch_seconds=elapsed,
            research_only=True,
            clinical_approved=False,
        ),
    )
    save(
        out / "predictions.json",
        [
            dict(
                image_sha256=r["sha256"],
                reference=t[i].item(),
                output=preds[i].tolist(),
                predicted_label=LABELS[int(preds[i].argmax())] if binary else None,
            )
            for i, r in enumerate(rows)
        ],
    )
    save(out / "hashes.json", {p.name: sha(p) for p in out.iterdir()})
    print(args.arch, epoch, scores, args.checkpoint_pin)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for field in ("root", "split", "out"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--pin", required=True)
    parser.add_argument("--arch", choices=ARCHS, required=True)
    parser.add_argument("--weights", type=Path)
    parser.add_argument("--epochs", type=int, default=50)
    parser.add_argument("--lr", type=float)
    parser.add_argument("--threads", type=int, default=3)
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--checkpoint-pin")
    args = parser.parse_args()
    if bool(args.replay) != bool(args.checkpoint_pin):
        parser.error("provide replay and checkpoint pin together")
    run(args)
