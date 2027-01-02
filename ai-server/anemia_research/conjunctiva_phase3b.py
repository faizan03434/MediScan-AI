"""Phase 3B: expand the verified segmentation development set while preserving the sealed split.

Research-only. Never opens reserved test images, never predicts Hb or anaemia labels.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from PIL import Image

from .conjunctiva import (
    ConjunctivaDataError,
    aligned_resize,
    conflict_records,
    expanded_patient_grouped_split,
    image_phash_and_pixel_hash,
    load_split_manifest,
    load_tables,
    near_duplicate_candidates,
    protected_identity_seal,
    rasterize_polygons,
    sha256_file,
    validate_mask,
    verify_record,
    write_split_manifest,
)
from .segmentation import (
    TrainingExample,
    evaluate_segmentation,
    load_encoder_weights,
    load_segmentation_model,
    train_segmentation,
)


def resolve_image_path(root: Path, phase_dir: Path, file_name: str) -> Path:
    for folder in (phase_dir / "images_raw", root / "phase3-v1" / "images_raw"):
        candidate = folder / file_name
        if candidate.is_file():
            return candidate
    raise ConjunctivaDataError(f"verified image file missing for {file_name}")


def load_reserved_identity_seal(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    split_path = root / "phase3-v1/splits/splits.json"
    manifest_sha = sha256_file(split_path)
    original = load_split_manifest(split_path)
    seal = protected_identity_seal(original, manifest_sha256=manifest_sha)
    return original, seal


def load_expanded_dev_records(root: Path, phase_dir: Path) -> dict[str, Any]:
    """Load Phase 3B verified development records, cross-checking metadata-only test seal."""
    tables = load_tables(root / "phase2-v1/peru-metadata1")
    original, seal = load_reserved_identity_seal(root)
    manifest_path = phase_dir / "acquisition_manifest.json"
    if not manifest_path.is_file():
        raise ConjunctivaDataError("Phase 3B acquisition manifest missing")
    acquisition = json.loads(manifest_path.read_text(encoding="utf-8"))
    conflicts = conflict_records(tables)
    conflict_hashes = {c["sha256"].lower() for c in conflicts}
    by_name = {r["file_name"]: r for r in tables.images}
    protected_patients = set(seal["patient_ids"])
    protected_hashes = set(seal["hashes"])
    protected_names = set(seal["file_names"])
    records: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    seen_names: set[str] = set()
    seen_hashes: dict[str, str] = {}
    for rec in acquisition.get("records", []):
        name = rec["file_name"]
        status = rec.get("status", "")
        if not status.startswith("verified"):
            rejected.append({"file_name": name, "reason": status})
            continue
        meta = by_name.get(name)
        if meta is None:
            rejected.append({"file_name": name, "reason": "metadata record missing"})
            continue
        digest = meta["sha256"].lower()
        if meta["has_segmentation"].strip().lower() != "true":
            rejected.append({"file_name": name, "reason": "not annotated"})
            continue
        if meta["patient_id"] in protected_patients:
            raise ConjunctivaDataError(
                f"protected reserved-test patient appeared in development acquisition: {name}"
            )
        if digest in protected_hashes or name in protected_names:
            raise ConjunctivaDataError(
                f"protected reserved-test identity appeared in development acquisition: {name}"
            )
        if digest in conflict_hashes:
            rejected.append({"file_name": name, "reason": "quarantined conflict hash"})
            continue
        if name in seen_names or digest in seen_hashes:
            raise ConjunctivaDataError(f"duplicate name/hash in development records: {name}")
        path = resolve_image_path(root, phase_dir, name)
        if sha256_file(path) != digest:
            rejected.append({"file_name": name, "reason": "on-disk SHA-256 mismatch"})
            continue
        seen_names.add(name)
        seen_hashes[digest] = name
        records.append(meta)
    records.sort(key=lambda r: r["file_name"])
    return {
        "records": records,
        "rejected": rejected,
        "seal": seal,
        "original": original,
        "tables": tables,
        "acquisition_manifest_sha256": sha256_file(manifest_path),
    }


def prepare_expanded_split_and_audit(root: Path, phase_dir: Path) -> dict[str, Any]:
    loaded = load_expanded_dev_records(root, phase_dir)
    records = loaded["records"]
    original = loaded["original"]
    seal = loaded["seal"]
    split = expanded_patient_grouped_split(
        original, records, seed=42, new_val_fraction=0.20
    )
    split_dir = phase_dir / "splits"
    if split_dir.exists():
        existing = load_split_manifest(split_dir / "splits.json")
        if existing["hashes"] != split["hashes"]:
            raise ConjunctivaDataError("existing Phase 3B split differs from deterministic build")
        manifest = existing
    else:
        # Sealed test rows are copied verbatim from the original manifest; their
        # identity metadata is carried without opening any test image.
        record_map = {r["file_name"]: r for r in records}
        for row in original["splits"]["test"]:
            record_map.setdefault(row["file_name"], row)
        write_split_manifest(split_dir, split, record_map)
        manifest = load_split_manifest(split_dir / "splits.json")
    tables = loaded["tables"]
    path_by_name = {
        r["file_name"]: resolve_image_path(root, phase_dir, r["file_name"])
        for r in records
    }
    split_by_name = {}
    dev_records = []
    for name in ("train", "validation"):
        for row in manifest["splits"][name]:
            split_by_name[row["file_name"]] = name
            dev_records.append(dict(row, split=name))
    fingerprints: dict[str, dict[str, str]] = {}
    for row in dev_records:
        name = row["file_name"]
        with Image.open(path_by_name[name]) as image:
            image.load()
            info = verify_record(row, path_by_name[name].read_bytes(), tables)
            if info["sha256"] != row["sha256"].lower():
                raise ConjunctivaDataError(f"verification changed hash for {name}")
            phash, pixel_sha = image_phash_and_pixel_hash(image)
        fingerprints[name] = {"phash": phash, "pixel_sha256": pixel_sha}
    near = near_duplicate_candidates(dev_records, fingerprints, radius=4)
    audit = {
        "protected_test_identity_seal": seal,
        "metadata_cross_split_checks": {
            "possible_without_opening_test_images": True,
            "protected_test_patient_ids_checked": len(seal["patient_ids"]),
            "protected_test_hashes_checked": len(seal["hashes"]),
            "protected_test_patients_in_development": 0,
            "protected_test_exact_hashes_in_development": 0,
            "split_manifest_protocol": manifest.get("protocol"),
        },
        "acquisition_rejections": loaded["rejected"],
        "acquisition_manifest_sha256": loaded["acquisition_manifest_sha256"],
        "development_fingerprints": fingerprints,
        "duplicate_and_near_duplicate_audit": near,
    }
    (phase_dir / "near_duplicates.json").write_text(
        json.dumps(audit, indent=2, sort_keys=True), encoding="utf-8"
    )
    return {
        "split_manifest": manifest,
        "split_sha256": sha256_file(split_dir / "splits.json"),
        "records": records,
        "rejected": loaded["rejected"],
        "near": near,
    }


def build_examples(
    records: list[dict[str, Any]],
    root: Path,
    phase_dir: Path,
    tables,
    size: int,
) -> list[TrainingExample]:
    examples = []
    for rec in records:
        name = rec["file_name"]
        path = resolve_image_path(root, phase_dir, name)
        raw = path.read_bytes()
        info = verify_record(rec, raw, tables)
        if not info["has_segmentation"]:
            raise ConjunctivaDataError(f"unannotated image in segmentation records: {name}")
        ann = tables.annotations[info["image_id"]]
        with Image.open(path) as image:
            image.load()
            if image.size != (info["width"], info["height"]):
                raise ConjunctivaDataError(f"image size mismatch: {name}")
            mask = rasterize_polygons(image.size, ann["segmentation"])
            validate_mask(mask)
            rgb, resized_mask = aligned_resize(image, mask, size)
        examples.append(
            TrainingExample(name, rgb, Image.fromarray(resized_mask * 255, mode="L"))
        )
    return examples


def cmd_prepare(args: argparse.Namespace) -> int:
    result = prepare_expanded_split_and_audit(args.experiment_root, args.phase_dir)
    m = result["split_manifest"]
    print(json.dumps({
        "split_sha256": result["split_sha256"],
        "patient_counts": m["patient_counts"],
        "image_counts": m["image_counts"],
        "hashes": m["hashes"],
        "protocol": m.get("protocol", {}).get("new_patient_assignment"),
        "near_duplicate_pair_count": result["near"]["near_duplicate_pair_count"],
        "exact_pixel_duplicate_groups": result["near"]["exact_pixel_duplicate_groups"],
        "cross_split_near_duplicate_pairs": len(result["near"]["cross_split_near_duplicate_pairs"]),
        "acquisition_rejections": len(result["rejected"]),
    }, indent=2))
    return 0


def cmd_train(args: argparse.Namespace) -> int:
    loaded = load_expanded_dev_records(args.experiment_root, args.phase_dir)
    tables = loaded["tables"]
    manifest = load_split_manifest(args.phase_dir / "splits/splits.json")
    train_examples = build_examples(
        manifest["splits"]["train"], args.experiment_root, args.phase_dir, tables, args.size
    )
    val_examples = build_examples(
        manifest["splits"]["validation"], args.experiment_root, args.phase_dir, tables, args.size
    )
    encoder = args.encoder_weights
    load_encoder_weights(encoder)
    run_dir = args.phase_dir / "runs" / args.run_name
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    result = train_segmentation(
        train_examples,
        val_examples,
        run_dir,
        encoder_weights=encoder,
        seed=args.seed,
        size=args.size,
        epochs=args.epochs,
        patience=args.patience,
        batch_size=args.batch_size,
        lr=args.lr,
        weight_decay=args.weight_decay,
        loss_name=args.loss,
        tversky_alpha=args.tversky_alpha,
        tversky_beta=args.tversky_beta,
    )
    meta = result.metadata
    print(json.dumps({
        "run": args.run_name,
        "checkpoint": str(result.checkpoint),
        "checkpoint_sha256": meta["checkpoint_sha256"],
        "checkpoint_bytes": meta["checkpoint_bytes"],
        "size": meta["size"],
        "loss": meta["loss"],
        "best_epoch": meta["best_epoch"],
        "epochs_run": meta["epochs_run"],
        "best_val_dice": meta["best_val_dice"],
        "elapsed_seconds": meta["elapsed_seconds"],
        "train_count": meta["train_count"],
        "validation_count": meta["validation_count"],
    }, indent=2))
    return 0


def evaluate_model_matrix(
    root: Path,
    phase_dir: Path,
    *,
    out_root: Path,
    encoder_weights: Path,
    model_specs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate development validation only; never opens the sealed test partition."""
    manifest = load_split_manifest(phase_dir / "splits/splits.json")
    original = load_split_manifest(root / "phase3-v1/splits/splits.json")
    tables = load_tables(root / "phase2-v1/peru-metadata1")
    if manifest["hashes"]["test"] != original["hashes"]["test"]:
        raise ConjunctivaDataError("reserved test manifest hash changed")
    val_records = manifest["splits"]["validation"]
    orig_val_names = {r["file_name"] for r in original["splits"]["validation"]}
    examples_by_size = {
        size: build_examples(val_records, root, phase_dir, tables, size)
        for size in (256, 384)
    }
    orig_examples_by_size = {
        size: [e for e in examples if e.file_name in orig_val_names]
        for size, examples in examples_by_size.items()
    }
    out_root.mkdir(parents=True, exist_ok=False)
    results: dict[str, Any] = {}
    metadata_out: dict[str, Any] = {}
    load_encoder_weights(encoder_weights)
    for spec in model_specs:
        name = spec["name"]
        checkpoint = Path(spec["checkpoint"])
        model, meta = load_segmentation_model(
            checkpoint,
            expected_sha256=spec.get("expected_sha256"),
            encoder_weights=encoder_weights,
        )
        metadata_out[name] = {
            "checkpoint": str(checkpoint),
            "checkpoint_sha256": meta.get("loaded_sha256"),
            "architecture": meta["architecture"],
            "trained_size": meta.get("size"),
            "loss": meta.get("loss", "bce_dice"),
        }
        for cohort, examples_by_size_map in (
            ("expanded_validation", examples_by_size),
            ("original9_validation", orig_examples_by_size),
        ):
            for eval_size in (256, 384):
                label = f"{name}__{cohort}__{eval_size}"
                examples = examples_by_size_map[eval_size]
                native = int(meta.get("size", eval_size)) == eval_size
                out_dir = out_root / label
                evaluation = evaluate_segmentation(
                    model,
                    examples,
                    out_dir,
                    size=eval_size,
                    save_overlays=native and cohort == "expanded_validation",
                    sensitivity=native and cohort == "expanded_validation",
                )
                results[label] = {
                    "model": name,
                    "cohort": cohort,
                    "eval_size": eval_size,
                    "native_model_size": int(meta.get("size", eval_size)),
                    "validation_json": str(out_dir / "validation.json"),
                    "overlay_dir": str(out_dir / "overlays") if (out_dir / "overlays").is_dir() else None,
                    "count": evaluation["count"],
                    "mean_dice": evaluation["mean_dice"],
                    "mean_iou": evaluation["mean_iou"],
                    "mean_precision": evaluation["mean_precision"],
                    "mean_recall": evaluation["mean_recall"],
                    "mean_area_ratio": evaluation["mean_area_ratio"],
                    "mean_far_fp_fraction_of_prediction": evaluation["mean_far_fp_fraction_of_prediction"],
                    "empty_predictions": evaluation["empty_predictions"],
                    "failed_examples": evaluation["failed_examples"],
                    "latency_ms_mean": evaluation["latency_ms_mean"],
                    "latency_ms_median": evaluation["latency_ms_median"],
                    "resolution_dice": evaluation.get("resolution_dice"),
                    "capture_quality_dice": evaluation.get("capture_quality_dice"),
                }
    summary = {
        "split_manifest_sha256": sha256_file(phase_dir / "splits/splits.json"),
        "validation_images": manifest["image_counts"]["validation"],
        "validation_patients": manifest["patient_counts"]["validation"],
        "original9_validation_images": len(orig_val_names),
        "reserved_test_images": manifest["image_counts"]["test"],
        "reserved_test_opened": False,
        "models": metadata_out,
        "results": results,
        "research_only": True,
        "clinical_approved": False,
    }
    (out_root / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({
        label: {k: row[k] for k in (
            "count", "mean_dice", "mean_iou", "mean_precision", "mean_recall",
            "mean_area_ratio", "mean_far_fp_fraction_of_prediction", "empty_predictions",
        )}
        for label, row in results.items()
        if "__expanded_validation__" in label
    }, indent=2))
    return summary


def cmd_evaluate(args: argparse.Namespace) -> int:
    specs = json.loads(args.models_json.read_text(encoding="utf-8-sig"))
    evaluate_model_matrix(
        args.experiment_root,
        args.phase_dir,
        out_root=args.out_root,
        encoder_weights=args.encoder_weights,
        model_specs=specs,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("experiment_root", type=Path)
    p.add_argument("phase_dir", type=Path)
    p.set_defaults(func=cmd_prepare)

    t = sub.add_parser("train")
    t.add_argument("experiment_root", type=Path)
    t.add_argument("phase_dir", type=Path)
    t.add_argument("--run-name", required=True)
    t.add_argument("--size", type=int, required=True)
    t.add_argument("--encoder-weights", type=Path, required=True)
    t.add_argument("--loss", choices=("bce_dice", "bce_tversky"), default="bce_dice")
    t.add_argument("--tversky-alpha", type=float, default=0.65)
    t.add_argument("--tversky-beta", type=float, default=0.35)
    t.add_argument("--epochs", type=int, default=30)
    t.add_argument("--patience", type=int, default=8)
    t.add_argument("--batch-size", type=int, default=4)
    t.add_argument("--lr", type=float, default=5e-4)
    t.add_argument("--weight-decay", type=float, default=1e-4)
    t.add_argument("--seed", type=int, default=42)
    t.set_defaults(func=cmd_train)

    e = sub.add_parser("evaluate")
    e.add_argument("experiment_root", type=Path)
    e.add_argument("phase_dir", type=Path)
    e.add_argument("--out-root", type=Path, required=True)
    e.add_argument("--encoder-weights", type=Path, required=True)
    e.add_argument("--models-json", type=Path, required=True)
    e.set_defaults(func=cmd_evaluate)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
