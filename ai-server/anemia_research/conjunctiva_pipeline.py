"""Phase 3 driver: qualify acquired Peruvian PNGs, split by patient, train and evaluate segmentation."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from PIL import Image

from .conjunctiva import (
    ConjunctivaDataError,
    aligned_resize,
    conflict_records,
    load_split_manifest,
    load_tables,
    patient_grouped_split,
    rasterize_polygons,
    validate_mask,
    verify_record,
    write_split_manifest,
)
from .segmentation import (
    DEFAULT_SIZE,
    TrainingExample,
    evaluate_segmentation,
    load_encoder_weights,
    load_segmentation_model,
    train_segmentation,
)


def build_examples(
    records: list[dict],
    images_dir: Path,
    tables,
    size: int = DEFAULT_SIZE,
) -> list[TrainingExample]:
    examples = []
    for rec in records:
        name = rec["file_name"]
        path = images_dir / name
        if not path.is_file():
            raise ConjunctivaDataError(f"acquired image missing: {name}")
        raw = path.read_bytes()
        info = verify_record({"file_name": name, **{k: str(rec[k]) for k in (
            "image_id", "patient_id", "visit_number", "visit_date", "width", "height",
            "hemoglobina_gdl", "has_segmentation", "sha256")}}, raw, tables)
        if not info["has_segmentation"]:
            raise ConjunctivaDataError(f"unannotated image in segmentation split: {name}")
        ann = tables.annotations[info["image_id"]]
        with Image.open(path) as im:
            im.load()
            if im.size != (info["width"], info["height"]):
                raise ConjunctivaDataError(f"image size mismatch: {name}")
            mask = rasterize_polygons(im.size, ann["segmentation"])
            validate_mask(mask)
            rgb, resized_mask = aligned_resize(im, mask, size)
        examples.append(TrainingExample(name, rgb, Image.fromarray(resized_mask * 255, mode="L")))
    return examples


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment_root", type=Path, help="private experiment root")
    parser.add_argument("--phase-dir", type=Path, default=None)
    parser.add_argument("--encoder-weights", type=Path, default=None)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE)
    parser.add_argument("--epochs", type=int, default=30)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    root = args.experiment_root
    phase = args.phase_dir or root / "phase3-v1"
    meta_dir = root / "phase2-v1/peru-metadata1"
    images_dir = phase / "images_raw"
    encoder = args.encoder_weights or phase / "encoder_mobilenet_v3_small.pth"

    if (phase/"results.json").exists() or (phase/"run1").exists():
        raise FileExistsError("use a new private run directory")
    tables = load_tables(meta_dir)
    acquisition = json.loads((phase / "acquisition_manifest.json").read_text(encoding="utf-8"))
    verified = [r for r in acquisition["images"] if r["status"].startswith("verified")]
    by_name = {r["file_name"]: r for r in tables.images}
    conflicts = conflict_records(tables)
    conflict_hashes = {c["sha256"] for c in conflicts}
    records = []
    for rec in verified:
        meta = by_name[rec["file_name"]]
        if meta["sha256"].lower() in conflict_hashes:
            continue
        if meta["has_segmentation"].strip().lower() != "true":
            continue
        # Only build_examples may open pixels, after grouping and only on development.
        records.append(meta)
    if len(records) < 12:
        raise ConjunctivaDataError(f"too few verified annotated images: {len(records)}")

    split = patient_grouped_split(records, seed=args.seed)
    split_dir = phase / "splits"
    if split_dir.exists():
        from .peru_expand import PINS, sha
        if sha(split_dir/"splits.json") != PINS[0]:
            raise ConjunctivaDataError("unexpected historical split")
    else:
        write_split_manifest(split_dir, split, {r["file_name"]: r for r in records})
    manifest = load_split_manifest(split_dir / "splits.json")
    train_examples = build_examples(manifest["splits"]["train"], images_dir, tables, args.size)
    val_examples = build_examples(manifest["splits"]["validation"], images_dir, tables, args.size)
    test_records = manifest["splits"]["test"]  # reserved: never used for training, tuning or debugging

    load_encoder_weights(encoder)
    run_dir = phase / "run1"
    trained = train_segmentation(
        train_examples, val_examples, run_dir,
        encoder_weights=encoder, seed=args.seed, size=args.size, epochs=args.epochs,
    )
    trained_model, _ = load_segmentation_model(
        trained.checkpoint, expected_sha256=trained.metadata["checkpoint_sha256"], encoder_weights=encoder
    )
    evaluation = evaluate_segmentation(
        trained_model, val_examples, run_dir / "evaluation", size=args.size,
        save_overlays=True, sensitivity=True,
    )
    summary = {
        "doi": "10.17632/pvzy2yvk8s.1",
        "acquisition": {
            "selected": acquisition["target"],
            "verified": len(verified),
            "downloaded_bytes": acquisition["downloaded_bytes"],
            "annotated_qualified": len(records),
            "quarantined_conflict_hashes": sorted(conflict_hashes),
        },
        "splits": {
            "seed": manifest["seed"],
            "fractions": manifest["fractions"],
            "patient_counts": manifest["patient_counts"],
            "image_counts": manifest["image_counts"],
            "hashes": manifest["hashes"],
            "reserved_test_count": len(test_records),
        },
        "training": trained.metadata,
        "validation": evaluation,
        "research_only": True,
        "clinical_approved": False,
    }
    (phase / "results.json").write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({
        "checkpoint": str(trained.checkpoint),
        "checkpoint_sha256": trained.metadata["checkpoint_sha256"],
        "checkpoint_bytes": trained.metadata["checkpoint_bytes"],
        "best_epoch": trained.metadata["best_epoch"],
        "mean_dice": evaluation["mean_dice"],
        "mean_iou": evaluation["mean_iou"],
        "empty_predictions": evaluation["empty_predictions"],
        "latency_ms_median": evaluation["latency_ms_median"],
        "resolution_dice": evaluation["resolution_dice"],
        "capture_quality_dice": evaluation["capture_quality_dice"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
