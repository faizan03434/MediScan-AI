"""Descriptive validation-only contrasts with a control that knows the site."""

import argparse
import json
from pathlib import Path

import numpy as np
from .data import save, sha


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def compare(split, pin, runs):
    if sha(split / "freeze.json") != pin:
        raise ValueError("freeze mismatch")
    freeze = read(split / "freeze.json")

    def part(name):
        path = split / (name + ".json")
        if sha(path) != freeze["hashes"][name]:
            raise ValueError("manifest mismatch")
        return read(path)

    if freeze["target"] != "hb":
        raise ValueError("Hb runs only")
    train = part("train")
    val = part("validation")
    sites = np.array([r["source"] for r in val])
    means = {
        s: float(np.mean([float(r["hb_g_dl"]) for r in train if r["source"] == s]))
        for s in sorted(set(sites))
    }
    y = np.array([float(r["hb_g_dl"]) for r in val])
    err = np.abs(y - [means[s] for s in sites])
    groups, index = np.unique([r["group"] for r in val], return_inverse=True)
    picks = np.random.default_rng(42).integers(len(groups), size=(10000, len(groups)))
    sizes = np.bincount(index)
    results = {}
    for d in runs:
        hashes = read(d / "hashes.json")
        for key in ("run.json", "predictions.json"):
            if sha(d / key) != hashes[key]:
                raise ValueError("changed artifact")
        meta = read(d / "run.json")["meta"]
        pred = read(d / "predictions.json")
        if meta["freeze"] != pin or [r["image_sha256"] for r in pred] != [
            r["sha256"] for r in val
        ]:
            raise ValueError("different sample")
        output = np.array([r["output"] for r in pred])
        delta = np.abs(y - output) - err
        sums = np.bincount(index, weights=delta)
        boot = sums[picks].sum(1) / sizes[picks].sum(1)
        results[d.name] = dict(
            delta_mae=float(delta.mean()),
            interval=np.quantile(boot, [0.025, 0.975]).tolist(),
            by_site={s: float(delta[sites == s].mean()) for s in means},
        )
    return dict(validation_groups=len(groups), train_site_means=means, results=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("split", type=Path)
    parser.add_argument("pin")
    parser.add_argument("output", type=Path)
    parser.add_argument("runs", nargs="+", type=Path)
    args = parser.parse_args()
    result = compare(args.split, args.pin, args.runs)
    save(args.output, result)
    print(result)
