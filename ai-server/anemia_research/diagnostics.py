"""Development sensitivity and recovery assignments, without refitting any model."""

import argparse
import json
from pathlib import Path

import numpy as np
import torch

from .cross_site import PREVIOUS, read
from .data import development, save, sha
from .models import load_head, meta, read_pinned
from .train import predict


def attenuate(x, gains):
    """Exact feature-space effect of float RGB gains without clipping/rounding."""
    gain = x.new_tensor(gains)
    if gain.shape != (3,) or not torch.all((gain > 0) & (gain <= 1)):
        raise ValueError("invalid gains")
    rgb = x[:, :3] * gain
    return torch.cat(
        [
            rgb,
            x[:, 3:6] * gain,
            rgb[:, 0:1] - rgb[:, 1:2],
            rgb[:, 0:1] / rgb.sum(1, keepdim=True),
        ],
        1,
    )


def bind(parts, recovery):
    """Preserve original groups and prevent any new assignments before review."""
    manifest = read(recovery / "manifest.json")
    audit = read(recovery / "audit.json")
    rows = {
        r["path"]: dict(r, partition=k, origin="development")
        for k, v in parts.items()
        for r in v
    }
    if manifest["development"] != {k: r["partition"] for k, r in rows.items()}:
        raise ValueError("wrong development cohort")
    groups = {r["group"]: r["group"] for r in rows.values()}
    for r in manifest["recovered_unassigned"]:
        key = r["path"]
        if key in rows:
            raise ValueError("repeated file")
        rows[key] = dict(r, group=key, origin="recovered", partition=None)
        groups[key] = key

    def root(x):
        while x != groups[x]:
            x = groups[x]
        return x

    for link in audit["near"]:
        a, b = [root(rows[link[k]]["group"]) for k in ["left", "right"]]
        if a != b:
            groups[b] = a
    owners = {}
    for r in rows.values():
        r["component"] = root(r["group"])
        if (
            r["partition"]
            and owners.setdefault(r["component"], r["partition"]) != r["partition"]
        ):
            raise ValueError("link crosses development partitions")
    flags = []
    for link in audit["near"]:
        a, b = rows[link["left"]], rows[link["right"]]
        if float(a["hb_g_dl"]) != float(b["hb_g_dl"]):
            flags.append(dict(link, component=a["component"]))
    for r in rows.values():
        r["linked_partition"] = owners.get(r["component"])
        r["review"] = any(f["component"] == r["component"] for f in flags)
    return dict(rows=list(rows.values()), near_with_different_hb=flags)


def run(base, phase, pin, cache_pin, out):
    _, parts = development(base / "cohort2", base / "split2", pin)
    folder = phase / "transfer1"
    cache = phase / "features"
    recovery = phase / "recovery1"
    for d in [folder, recovery]:
        for name, digest in read(d / "hashes.json").items():
            if sha(d / name) != digest:
                raise ValueError("changed output")
    if sha(cache / "index.json") != cache_pin:
        raise ValueError("cache mismatch")
    inputs = read_pinned(cache / "color.pt", read(cache / "index.json")["color.pt"])
    x = torch.cat([inputs["train"], inputs["validation"]])
    plan = read(folder / "plan.json")
    if (
        plan["cache"] != cache_pin
        or plan["freeze"] != pin
        or read(recovery / "audit.json")["freeze"] != pin
    ):
        raise ValueError("wrong split")
    groups = bind(parts, recovery)
    analysis = {}
    for name, _, _, ids in plan["folds"]:
        cfg = meta("color", "hb", pin)
        if name == "mixed":
            model = load_head(base / "color1/head.pt", PREVIOUS["color"], cfg)
        else:
            cfg.update(fold=name, plan=sha(folder / "plan.json"))
            model = load_head(
                folder / name / "color.pt",
                read(folder / name / "color.json")["sha256"],
                cfg,
            )
        result = read(folder / name / "predictions.json")
        expected = np.asarray(result["output"]["color"])
        test = x[ids]
        np.testing.assert_array_equal(predict(model, test, False), expected)
        changes = {}
        for key, gains in {
            "dimmer": [0.9, 0.9, 0.9],
            "less_red": [0.95, 1, 1],
            "less_blue": [1, 1, 0.95],
        }.items():
            shift = predict(model, attenuate(test, gains), False) - expected
            changes[key] = {
                "mean_change": float(shift.mean()),
                "mean_abs_change": float(abs(shift).mean()),
                "max_abs_change": float(abs(shift).max()),
            }
        y = np.array(result["reference"])
        bins = {}
        for label, mask in [
            ("below10", y < 10),
            ("10to13", (y >= 10) & (y < 13)),
            ("13plus", y >= 13),
        ]:
            if mask.any():
                err = expected[mask] - y[mask]
                bins[label] = dict(
                    n=int(mask.sum()),
                    bias=float(err.mean()),
                    mae=float(abs(err).mean()),
                )
        analysis[name] = dict(shifts=changes, bands=bins)
    out.mkdir(exist_ok=False)
    save(
        out / "grouped.json",
        dict(**groups, freeze=pin, reserve_checked=False, clinical_approved=False),
    )
    save(out / "sensitivity.json", analysis)
    save(
        out / "audit.json",
        dict(
            plan=sha(folder / "plan.json"),
            code=sha(Path(__file__)),
            grouped=sha(out / "grouped.json"),
            sensitivity=sha(out / "sensitivity.json"),
        ),
    )
    print(json.dumps(analysis))
    print(
        "review recovered",
        [
            r["record"]
            for r in groups["rows"]
            if r["origin"] == "recovered" and r["review"]
        ],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for field in ("base", "phase", "out"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--pin", required=True)
    parser.add_argument("--cache-pin", required=True)
    args = parser.parse_args()
    run(args.base, args.phase, args.pin, args.cache_pin, args.out)
