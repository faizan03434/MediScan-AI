"""Validation-only local replay. Never accepts test partitions."""

import argparse
import json
from pathlib import Path
import numpy as np
from PIL import Image
import torch

from .peru_training import inputs, restore, transform, evaluate, report, digest, dump
from .segmentation import load_segmentation_model
from .models import preprocess

OLD = "7b2501f3eaeb1882a4f17ae5c519ce2e9567c818754c4a15f0cca5011a220184"


def color(rgb, mask):
    if mask.sum() < 64:
        return None
    target = Image.fromarray(np.where(mask[:, :, None], rgb, 0).astype(np.uint8))
    if target.getbbox() is None:
        return None
    _, features = preprocess(target.crop(target.getbbox()))
    return features.numpy()


def contamination(rgb, pred, reference):
    p = pred > 127
    t = reference > 127
    manual = color(rgb, t)
    selected = color(rgb, p)
    overlap = color(rgb, p & t)
    if any(c is None for c in (manual, selected, overlap)):
        return None
    # Keep missed tissue fixed. Compare predicted selection with the intersection
    # to isolate the effect of pixels outside the reference annotation.
    return dict(
        outside=float((p & ~t).sum() / p.sum()),
        missed=float((t & ~p).sum() / t.sum()),
        rgb_mae=float(np.abs(manual[:3] - selected[:3]).mean() * 255),
        excess_rgb_mae=float(np.abs(overlap[:3] - selected[:3]).mean() * 255),
        red_fraction_mae=float(abs(manual[7] - selected[7])),
        feature_l2=float(np.linalg.norm(manual - selected)),
    )


def replay(root, phase, artifacts, out):
    out.mkdir(exist_ok=False)
    torch.set_num_threads(3)
    pin = json.loads((phase / "verification.json").read_text())["files"][
        "development.json"
    ]
    rows, x, y = inputs(phase / "dataset", pin)
    val = [i for i, r in enumerate(rows) if r["split"] == "validation"]
    groups = [rows[i]["group"] for i in val]
    old = root / "phase3b-v1"
    prior = json.loads((old / "splits/splits.json").read_text())["splits"]["validation"]
    previous = {r["sha256"] for r in prior}
    private = json.loads((phase / "prepared2/private.json").read_text())["development"]
    legacy = np.array([private[i]["sha256"] in previous for i in val])
    if legacy.sum() != 16:
        raise ValueError("assignment mismatch")
    tensors = {i: transform(x[i], y[i]) for i in val}
    if artifacts is None:
        path = old / "runs/phase3b_384_bce_dice_s42/best.pt"
        if digest(path) != OLD:
            raise ValueError("Phase 3B digest")
        model, metadata = load_segmentation_model(path, OLD)
        if metadata["size"] != 384:
            raise ValueError("wrong Phase 3B size")
    else:
        index = json.loads((artifacts / "hashes.json").read_text())
        required = {
            "metrics.json",
            "history.json",
            "environment.json",
            "best.pt",
            "predictions.npy",
            "validation.json",
            "lowest.png",
            "median.png",
            "highest.png",
        }
        if set(index) != required or any(
            digest(artifacts / f) != index[f] for f in required
        ):
            raise ValueError("artifact verification")
        m = json.loads((artifacts / "metrics.json").read_text())
        env = json.loads((artifacts / "environment.json").read_text())
        if (
            m["smoke"]
            or env["device"] != "cuda"
            or m["checkpoint_sha256"] != index["best.pt"]
        ):
            raise ValueError("invalid GPU metadata")
        model = restore(artifacts / "best.pt", index["best.pt"], pin)
    pred = np.stack(evaluate(model, val, tensors, "cpu"))
    result = {}
    if artifacts:
        gpu = np.load(artifacts / "predictions.npy", allow_pickle=False)
        if gpu.shape != pred.shape:
            raise ValueError("unexpected output size")
        _, original = report(gpu, y[val], groups)
        if original != m["validation"]:
            raise ValueError("GPU metrics mismatch")
        result["different_pixels"] = int((gpu != pred).sum())
        result["gpu"] = original
    for key, mask in [
        ("all", np.ones(len(val), bool)),
        ("old16", legacy),
        ("additional", ~legacy),
    ]:
        _, result[key] = report(pred[mask], y[val][mask], np.array(groups)[mask])
    comp = [contamination(x[i], a, y[i]) for i, a in zip(val, pred)]
    usable = [r for r in comp if r is not None]
    result["compare_count"] = len(usable)
    result["mean_color"] = (
        {k: float(np.mean([r[k] for r in usable])) for k in usable[0]} if usable else {}
    )
    dump(out / "colors.json", comp)
    dump(out / "summary.json", result)
    print(result)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for key in ("root", "phase", "out"):
        p.add_argument(key, type=Path)
    p.add_argument("--artifacts", type=Path)
    a = p.parse_args()
    replay(a.root, a.phase, a.artifacts, a.out)
