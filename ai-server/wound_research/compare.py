"""Replay the fixed candidate and compare to the archived native-resolution baseline."""

import argparse
import json
from pathlib import Path
import zipfile

import numpy as np
import torch

from .data import pair
from .experiment import evaluate, save
from .model import digest, load
from .phase2 import MANIFEST, PLAN, inputs

BASE = "cd6b71ddd636fcbf3e883c532bde16878123f3b123b05dfd72a53ca237ec28fc"


def source_digest(path):
    """Hash the canonical LF text; Kaggle normalizes CRLF before execution."""
    return digest(path.read_text(encoding="utf8").encode("utf8"))


def verified(folder, name, pin):
    raw = (folder / name).read_bytes()
    if digest(raw) != pin:
        raise ValueError("changed artifact: " + name)
    return json.loads(raw)


def breakdown(rows, sizes):
    if len(rows) != len(sizes) or not all(0 < s < 1 for s in sizes):
        raise ValueError("invalid native supports")
    report = {}
    for label, lo, hi in (
        ("all", 0, 1),
        ("under_1pct", 0, 0.01),
        ("1_to_under_5pct", 0.01, 0.05),
        ("5pct_plus", 0.05, 1),
    ):
        subset = [r for r, s in zip(rows, sizes) if lo <= s < hi]
        if not subset:
            continue
        out = dict(
            n=len(subset),
            empty=sum(r["empty"] for r in subset),
            zero_overlap=sum(r["dice"] == 0 for r in subset),
        )
        for k in ("dice", "iou", "precision", "recall", "relative_pixel_error"):
            values = [r[k] for r in subset]
            out[k] = dict(mean=float(np.mean(values)), median=float(np.median(values)))
        report[label] = out
    return report


def compare(archive, baseline, fit, script, pin, out):
    torch.set_num_threads(2)
    original = verified(baseline, "sha256.json", BASE)
    prior = verified(baseline, "validation.json", original["validation.json"])
    rows, spec = inputs(archive, baseline / "manifest.json")
    hashes = json.loads((fit / "sha256.json").read_bytes())
    if (
        set(hashes) != {"plan.json", "selection.json", "history.json", "best.pt"}
        or hashes["best.pt"] != pin
    ):
        raise ValueError("incomplete run")
    plan = verified(fit, "plan.json", hashes["plan.json"])
    history = verified(fit, "history.json", hashes["history.json"])
    selection = verified(fit, "selection.json", hashes["selection.json"])
    if (
        any(plan[k] != v for k, v in PLAN.items())
        or plan["smoke"]
        or plan["content"] != spec["content"]
        or plan["code"] != source_digest(script)
        or selection["pin"] != pin
        or selection["best"] != max(history, key=lambda r: r["dice"])
        or [r["epoch"] for r in history] != list(range(1, len(history) + 1))
    ):
        raise ValueError("training provenance mismatch")
    model = load(fit / "best.pt", pin, MANIFEST)
    if model.selected_epoch != selection["best"]["epoch"] or model.input_size != 256:
        raise ValueError("wrong selected model")
    out.mkdir(exist_ok=False)
    val = [r for r in rows if r["split"] == "val"]
    with zipfile.ZipFile(archive) as z:
        sizes = [float(pair(z, r)[1].mean()) for r in val]
        metrics = evaluate(model, z, val, out)
    current = json.loads((out / "validation.json").read_bytes())
    report = dict(
        baseline=breakdown(prior, sizes),
        candidate=breakdown(current, sizes),
        checkpoint=pin,
        manifest=MANIFEST,
        baseline_checkpoint=original["best.pt"],
        test_evaluated=False,
        replay_torch=str(torch.__version__),
        patient_independence_verified=False,
    )
    save(out / "metrics.json", metrics)
    save(out / "comparison.json", report)
    save(out / "sha256.json", {p.name: digest(p.read_bytes()) for p in out.iterdir()})
    for label in ("baseline", "candidate"):
        for k, r in report[label].items():
            print(
                label,
                k,
                r["n"],
                r["empty"],
                r["zero_overlap"],
                *[
                    round(x[s], 5)
                    for x in r.values()
                    if isinstance(x, dict)
                    for s in ("mean", "median")
                ],
            )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    for field in ("archive", "baseline", "fit", "script", "out"):
        ap.add_argument(field, type=Path)
    ap.add_argument("--pin", required=True)
    compare(**vars(ap.parse_args()))
