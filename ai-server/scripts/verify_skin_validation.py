"""Private validation replay for the frozen demo. Only aggregate output."""
import argparse
import csv
import hashlib
import io
import sys
from collections import Counter, defaultdict
from pathlib import Path

TRAIN_SHA = "bbf65e95e74b4b88edae033818b8a87e5c13b8003553e93809927a6e865650ad"
VALIDATION_SHA = "217e4d00b3530a1101784ace38829081109f9268d808c2dafd513d519733eec9"


def dimension_probe(split_dir, validation):
    """Estimate source confounding without feeding metadata to the CNN."""
    raw = (split_dir / "train.csv").read_bytes()
    if hashlib.sha256(raw).hexdigest() != TRAIN_SHA:
        raise ValueError("Unexpected training manifest")
    train = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    if len({r["sha256"] for r in train + validation}) != len(train) + len(validation):
        raise ValueError("Repeated image digest in development partitions")
    by_size = defaultdict(Counter)
    majority = Counter(r["proposed_class"] for r in train).most_common(1)
    for row in train:
        by_size[row["width"], row["height"]][row["proposed_class"]] += 1
    correct = Counter()
    for row in validation:
        candidates = by_size[row["width"], row["height"]].most_common(1) or majority
        if candidates[0][0] == row["proposed_class"]:
            correct[row["proposed_class"]] += 1
    print("Correct from dimensions alone", dict(correct), sum(correct.values()), "/", len(validation))


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("split_dir", type=Path)
    parser.add_argument("image_root", type=Path)
    parser.add_argument("checkpoint", type=Path)
    return parser.parse_args()


def main():
    args = parse_args()
    import numpy as np
    import torch
    from PIL import Image, ImageOps
    from sklearn.metrics import classification_report, confusion_matrix, roc_auc_score

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from services.five_class_skin_inference import FiveClassSkinInferenceService

    manifest = (args.split_dir / "validation.csv").read_bytes()
    if hashlib.sha256(manifest).hexdigest() != VALIDATION_SHA:
        raise ValueError("Unexpected validation manifest")
    rows = list(csv.DictReader(io.StringIO(manifest.decode("utf-8-sig"))))
    if len(rows) != 2668 or any(r["partition"] != "validation" for r in rows):
        raise ValueError("Invalid validation partition")
    dimension_probe(args.split_dir, rows)
    service = FiveClassSkinInferenceService(args.checkpoint)
    if not service.load():
        raise RuntimeError(service.reason)
    root = args.image_root.resolve()
    labels, scores = [], []
    for start in range(0, len(rows), 16):
        batch = []
        for row in rows[start:start + 16]:
            path = (root / row["relative_path"]).resolve()
            path.relative_to(root)
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != row["sha256"]:
                raise ValueError("Validation image hash mismatch")
            with Image.open(io.BytesIO(raw)) as image:
                batch.append(service.transform(ImageOps.exif_transpose(image).convert("RGB")))
            labels.append(service.classes.index(row["proposed_class"]))
        with torch.inference_mode():
            logits = service.model(torch.stack(batch))
            scores.extend(logits.softmax(1).numpy())
        if start % 400 == 0:
            print(len(labels), flush=True)
    y, p = np.array(labels), np.array(scores)
    pred, confidence = p.argmax(1), p.max(1)
    print(classification_report(y, pred, target_names=service.classes, digits=6))
    print(confusion_matrix(y, pred))
    print("OvR AUC", roc_auc_score(y, p, multi_class="ovr", average=None))
    print("Mean confidence", confidence.mean(), "wrong >=0.90", ((pred != y) & (confidence >= .9)).sum())
    bins = np.minimum((confidence * 10).astype(int), 9)
    print("Top-label ECE (10 equal bins)", sum(
        abs(((pred == y) - confidence)[bins == i].sum()) for i in range(10)
    ) / len(y))


if __name__ == "__main__":
    main()
