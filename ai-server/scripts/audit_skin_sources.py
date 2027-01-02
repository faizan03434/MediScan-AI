"""Development-only source checks and optional MobileNet predicted-class Grad-CAM.

Only aggregate statistics go to stdout. Keep all attribution outputs private.
"""
import argparse
import csv
import hashlib
import io
import json
import re
from collections import Counter
from pathlib import Path

from verify_skin_validation import TRAIN_SHA, VALIDATION_SHA, dimension_probe


def read_partition(directory, name, expected):
    data = (directory / (name + ".csv")).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Development manifest digest mismatch")
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    if not rows or any(row["partition"] != name for row in rows):
        raise ValueError("Unexpected partition")
    return rows


def compare(train, validation, metadata):
    by_id = {row["image_id"]: row for row in metadata}
    if len(by_id) != len(metadata) or "" in by_id:
        raise ValueError("Ambiguous metadata IDs")
    diagnoses = {"NV": "nv", "BKL": "bkl", "BCC": "bcc", "Melanoma": "mel"}
    groups = []
    result = {}
    for name, rows in (("train", train), ("validation", validation)):
        matches = []
        counts, token_counts, disagreements, dimensions = Counter(), Counter(), 0, Counter()
        for row in rows:
            label = row["proposed_class"]
            dimensions[label, row["width"], row["height"]] += 1
            stem = Path(row["relative_path"]).stem
            tokens = set(re.findall(r"ISIC_[0-9]{7}(?![0-9])", stem))
            if tokens.intersection(by_id):
                token_counts[label] += 1
            if stem not in by_id:
                continue
            entry = by_id[stem]
            if not entry["lesion_id"].strip():
                raise ValueError("Missing lesion identifier")
            matches.append((entry["image_id"], entry["lesion_id"], label))
            counts[label] += 1
            disagreements += diagnoses.get(label) != entry["dx"]
        groups.append(matches)
        result[name] = dict(exact_stems=counts, token_hits=token_counts,
                            label_disagreements=disagreements, common_sizes=dimensions.most_common(10),
                            distinct_lesions=len({m[1] for m in matches}))
    left, right = groups
    train_lesions = {m[1] for m in left}
    result["shared_image_ids"] = len({m[0] for m in left} & {m[0] for m in right})
    result["shared_lesions"] = len(train_lesions & {m[1] for m in right})
    result["validation_rows_with_training_lesion"] = Counter(
        label for _, lesion, label in right if lesion in train_lesions
    )
    return result


def gradcam(rows, image_root, checkpoint, output):
    import numpy as np
    import torch
    from PIL import Image, ImageOps
    from services.five_class_skin_inference import FiveClassSkinInferenceService

    service = FiveClassSkinInferenceService(checkpoint)
    if not service.load():
        raise RuntimeError(service.reason)
    output.mkdir(exist_ok=False)
    root = image_root.resolve()
    model = service.model
    activation = []
    hook = model.features[-1].register_forward_hook(lambda _m, _x, y: activation.append(y))
    records = []
    try:
        for label in service.classes:
            eligible = (r for r in rows if r["proposed_class"] == label)
            for row in sorted(eligible, key=lambda r: r["sha256"])[:3]:
                path = (root / row["relative_path"]).resolve()
                path.relative_to(root)
                raw = path.read_bytes()
                if hashlib.sha256(raw).hexdigest() != row["sha256"]:
                    raise ValueError("Development image digest mismatch")
                with Image.open(io.BytesIO(raw)) as im:
                    x = service.transform(ImageOps.exif_transpose(im).convert("RGB"))
                logits = model(x.unsqueeze(0))
                winner = int(logits[0].argmax())
                feature = activation.pop()
                grad = torch.autograd.grad(logits[0, winner], feature)[0]
                cam = (feature.detach() * grad.mean((2, 3), keepdim=True)).sum(1, keepdim=True).relu()
                heat = torch.nn.functional.interpolate(
                    cam, size=(300, 300), mode="bilinear", align_corners=False
                )[0, 0].numpy()
                if not np.isfinite(heat).all():
                    raise ValueError("Non-finite map")
                name = f"map-{len(records):02d}.npy"
                np.save(output / name, heat, allow_pickle=False)
                border = 1 - float(heat[30:-30, 30:-30].sum()/heat.sum()) if heat.sum() else None
                records.append(dict(file=name, image_sha256=row["sha256"], label=label,
                                    predicted=service.classes[winner], border_mass=border))
    finally:
        hook.remove()
    (output / "index.json").write_text(json.dumps(records, indent=2))
    shares = [r["border_mass"] for r in records if r["border_mass"] is not None]
    return dict(total=len(records), positive=len(shares),
                median_outer_30px=float(np.median(shares)) if shares else None,
                majority_outer_30px=sum(x > 0.5 for x in shares))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("split_dir", type=Path)
    parser.add_argument("ham_metadata", type=Path)
    parser.add_argument("--gradcam", nargs=3, type=Path, metavar=("ROOT", "CHECKPOINT", "NEW_DIR"))
    args = parser.parse_args()
    train = read_partition(args.split_dir, "train", TRAIN_SHA)
    validation = read_partition(args.split_dir, "validation", VALIDATION_SHA)
    dimension_probe(args.split_dir, validation)
    data = args.ham_metadata.read_bytes()
    metadata = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    results = compare(train, validation, metadata)
    results["metadata_sha256"] = hashlib.sha256(data).hexdigest()
    if args.gradcam:
        results["gradcam"] = gradcam(validation, *args.gradcam)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
