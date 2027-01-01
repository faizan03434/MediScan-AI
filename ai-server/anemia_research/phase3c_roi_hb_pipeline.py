"""Phase 3C ROI-to-Hb development pipeline (research-only).

Executable pipeline: Phase 3C development validation dataset -> verified
Phase 3C segmentation checkpoint -> ROI quality checks (manual annotation
ROI vs automatic service ROI) -> existing compatible Hb research models
(frozen cross-cohort colour heads) -> structured research results.

Research-only. Never touches the reserved test partitions. Never emits Hb
estimates as clinical advice; all Hb values are cross-cohort exploratory
predictions compared against linked metadata Hb values.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import torch
from PIL import Image

from .conjunctiva import ConjunctivaDataError
from .peru_expand import PINS, sha
from .conjunctiva_roi_eval import manual_roi_from_polygon
from .conjunctiva_service import (
    ConjunctivaRoi,
    ConjunctivaRoiError,
    ConjunctivaRoiService,
    masked_crop,
    roi_color_features,
)
from .models import backbone, load_head, meta as model_meta, preprocess
from .peru_training import inputs as bundle_inputs
from .segmentation import binary_metrics


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _bbox_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
    area_a = max(0, a[2] - a[0]) * max(0, a[3] - a[1])
    area_b = max(0, b[2] - b[0]) * max(0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union else 0.0


def _roi_binary(roi: ConjunctivaRoi) -> np.ndarray:
    return np.asarray(roi.mask.convert("L")) > 127


def _color_from_mask(image: Image.Image, mask: np.ndarray) -> list[float] | None:
    """8-feature colour vector for a binary selection, via the models.preprocess contract."""
    if not isinstance(mask, np.ndarray) or mask.shape != (image.height, image.width):
        raise ValueError("mask geometry")
    if mask.dtype != bool and (
        mask.dtype != np.uint8
        or not (np.isin(mask, [0, 255]).all() or np.isin(mask, [0, 1]).all())
    ):
        raise ValueError("non-binary mask")
    bin_mask = mask > 0
    if int(bin_mask.sum()) < 64:
        return None
    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    target = Image.fromarray(np.where(bin_mask[:, :, None], rgb, 0).astype(np.uint8))
    bbox = target.getbbox()
    if bbox is None:
        return None
    crop = target.crop(bbox)
    try:
        _, color = preprocess(crop)
    except ValueError:
        return None
    return [float(v) for v in color.tolist()]


def _load_hb_heads(root: Path) -> dict[str, Any]:
    heads = {}
    for site in ("India", "Italy"):
        base = root / "phase2-v1" / "transfer1" / site
        info = json.loads((base / "color.json").read_text(encoding="utf-8"))
        spec = info["meta"]
        if (
            info["sha256"] != HEADS[site]
            or spec.get("fold") != site
            or any(
                spec.get(k) != v
                for k, v in model_meta("color", "hb", spec["freeze"]).items()
            )
        ):
            raise ValueError("incorrect Hb head identity")
        head = load_head(base / "color.pt", info["sha256"], info["meta"])
        heads[site] = head
    return heads


def _head_value(head: Any, color: list[float]) -> float:
    x = torch.tensor([color], dtype=torch.float32)
    with torch.no_grad():
        out = head(x)
    return _finite(out.item())


def _b4_embedding(roi: ConjunctivaRoi, b4_net: torch.nn.Module) -> np.ndarray | None:
    img = masked_crop(roi)
    tensor, _ = preprocess(img)
    with torch.no_grad():
        emb = b4_net(tensor.unsqueeze(0))
    return emb[0].detach().cpu().numpy()


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    if a.size == 0 or b.size == 0:
        return 0.0
    denom = float(np.linalg.norm(a)) * float(np.linalg.norm(b))
    if denom == 0.0:
        return 0.0
    return float(np.dot(a, b) / denom)


def _compare_entry(
    image: Image.Image,
    manual_roi: ConjunctivaRoi,
    pred_roi: ConjunctivaRoi,
    manual_mask: np.ndarray,
    pred_mask: np.ndarray,
    b4_net: torch.nn.Module,
) -> dict[str, Any]:
    manual_bin = np.asarray(manual_mask, dtype=bool)
    pred_bin = np.asarray(pred_mask, dtype=bool)
    # Mask metrics between manual and predicted ROI masks.
    pred_u8 = pred_bin.astype(np.uint8) * 255
    manual_u8 = manual_bin.astype(np.uint8) * 255
    metrics = binary_metrics(pred_u8, manual_u8)
    bbox_iou = _bbox_iou(manual_roi.bbox, pred_roi.bbox)
    manual_feats = roi_color_features(manual_roi)
    pred_feats = roi_color_features(pred_roi)
    color_abs = [
        float(v) for v in np.abs(np.asarray(manual_feats) - np.asarray(pred_feats))
    ]
    color_l2 = float(np.linalg.norm(np.asarray(manual_feats) - np.asarray(pred_feats)))
    manual_emb = _b4_embedding(manual_roi, b4_net)
    pred_emb = _b4_embedding(pred_roi, b4_net)
    if manual_emb is None or pred_emb is None:
        b4_l2 = 0.0
        b4_cosine = 0.0
    else:
        b4_l2 = float(np.linalg.norm(manual_emb - pred_emb))
        b4_cosine = _cosine(manual_emb, pred_emb)
    # Contamination relative to the manual (annotation) mask.
    p, t = pred_bin, manual_bin
    p_sum = int(p.sum())
    t_sum = int(t.sum())
    outside = float((p & ~t).sum() / p_sum) if p_sum else 0.0
    missed = float((t & ~p).sum() / t_sum) if t_sum else 0.0
    manual_color = _color_from_mask(image, manual_bin)
    selected_color = _color_from_mask(image, p)
    overlap_color = _color_from_mask(image, p & t)
    if manual_color is None or selected_color is None:
        raise ValueError("missing ROI features")
    diff = np.abs(np.asarray(manual_color[:3]) - np.asarray(selected_color[:3]))
    rgb_mae = float(diff.mean() * 255.0)
    red_fraction_mae = float(abs(manual_color[7] - selected_color[7]))
    feature_l2 = float(
        np.linalg.norm(np.asarray(manual_color) - np.asarray(selected_color))
    )
    excess_rgb_mae = None
    if overlap_color is not None:
        overlap_diff = np.abs(
            np.asarray(overlap_color[:3]) - np.asarray(selected_color[:3])
        )
        excess_rgb_mae = float(overlap_diff.mean() * 255.0)
    return {
        "bbox_iou": float(bbox_iou),
        "dice": float(metrics["dice"]),
        "iou": float(metrics["iou"]),
        "precision": float(metrics["precision"]),
        "recall": float(metrics["recall"]),
        "area_ratio": float(metrics["area_ratio"]),
        "color_feature_l2_diff": float(color_l2),
        "color_feature_abs_diff": color_abs,
        "b4_l2_diff": float(b4_l2),
        "b4_cosine_similarity": float(b4_cosine),
        "outside_fraction": float(outside),
        "missed_fraction": float(missed),
        "rgb_mae": float(rgb_mae),
        "excess_rgb_mae": excess_rgb_mae,
        "red_fraction_mae": float(red_fraction_mae),
        "feature_l2": float(feature_l2),
    }


HEADS = {
    "India": "8a0f303c96af05acae0a59f14da1885c5522f84fae0212cf2d5b4741e051ec1e",
    "Italy": "ced16c10451ac8110e3fdd96a00d191d8546873b9bafe489a41b7985c943732e",
}
MANIFEST = "8d2f24fd2414c81e5adbc72780c91a1869611a8b4c3ce6e98952df8aeadcddfd"
PRIVATE = "5082a06f1061dc2d04de7493eb00f69a7d9beaff3daccc188d8215f5f249e5ac"
MODEL = "8f2eca0af12acccb6836b795b90eeb10230f064fde98f1e1aa800e46b9e320c4"


def _finite(value):
    if type(value) not in (int, float) or not np.isfinite(value):
        raise ValueError("missing or invalid measurement")
    return float(value)


def _link(rows, records, metadata, clinical):
    """Check the anonymous mapping used by peru_bundle before selecting validation visits."""
    if not rows or len(rows) != len(records):
        raise ValueError("development alignment")
    names = {r["file_name"] for r in records}
    ids = {r["patient_id"] for r in records}
    if (
        not all(ids)
        or not all(names)
        or any(
            len({r[k] for r in records}) != len(rows)
            for k in ("file_name", "image_id", "sha256")
        )
    ):
        raise ValueError("missing or duplicate source identity")
    groups = {
        pid: i
        for i, pid in enumerate(
            sorted(ids, key=lambda x: _sha256_bytes(("unit:" + x).encode()))
        )
    }
    owners = {}
    for row, ref in zip(rows, records, strict=True):
        pid, split = ref["patient_id"], ref["split"]
        if (
            split not in {"train", "validation"}
            or row["split"] != split
            or row["group"] != groups[pid]
            or owners.setdefault(pid, split) != split
        ):
            raise ValueError("inconsistent group or split")
    by_name = {}
    for row in metadata:
        name = row["file_name"]
        if name in names:
            if name in by_name:
                raise ValueError("ambiguous source")
            by_name[name] = row

    def visit(r):
        key = tuple(r[k] for k in ("patient_id", "visit_number", "visit_date"))
        if not all(key):
            raise ValueError("missing visit identity")
        return key

    needed = {}
    for ref in records:
        name = ref["file_name"]
        row = by_name.get(name)
        if not row or any(
            row[k] != ref[k] for k in ("sha256", "image_id", "patient_id")
        ):
            raise ValueError("source identity mismatch")
        if ref["split"] == "validation":
            needed[name] = visit(row)
    keys = set(needed.values())
    values = {}
    for row in clinical:
        if row["patient_id"] not in ids:
            continue
        key = visit(row)
        if key in keys:
            if key in values:
                raise ValueError("ambiguous visit")
            values[key] = _finite(float(row["hemoglobina_gdl"]))
    linked = {}
    for name, key in needed.items():
        y = _finite(float(by_name[name]["hemoglobina_gdl"]))
        if y <= 0 or values.get(key) != y:
            raise ValueError("missing or conflicting Hb")
        linked[name] = y
    return linked


def _mean(values):
    return float(np.mean(values)) if values else None


def _errors(records):
    # Each tuple is patient, linked Hb, manual prediction, automatic prediction.
    groups = {}
    for pid, y, m, p in records:
        groups.setdefault(pid, []).append((abs(m - y), abs(p - y)))
    paired = [np.mean(group, axis=0) for group in groups.values()]
    return dict(
        comparisons=len(records),
        patients=len(groups),
        manual_mae=_mean([abs(m - y) for _, y, m, p in records]),
        automatic_mae=_mean([abs(p - y) for _, y, m, p in records]),
        patient_macro_manual_mae=_mean([x[0] for x in paired]),
        patient_macro_automatic_mae=_mean([x[1] for x in paired]),
        mean_abs_shift=_mean([abs(p - m) for _, _, m, p in records]),
        mean_signed_shift=_mean([p - m for _, _, m, p in records]),
        mae_change=_mean([abs(p - y) - abs(m - y) for _, y, m, p in records]),
    )


def aggregate(entries):
    if not entries:
        raise ValueError("empty validation cohort")
    seen = set()
    paired = {site: [] for site in HEADS}
    accepted = []
    for row in entries:
        name, pid = row["file_name"], row["patient_id"]
        if row["split"] != "validation" or not name or not pid or name in seen:
            raise ValueError("invalid or duplicate validation image")
        seen.add(name)
        y = _finite(row["linked_hb_g_dl"])
        if y <= 0:
            raise ValueError("invalid Hb")
        if row.get("predicted_roi_error"):
            if "hb_head_predictions" in row or "dice" in row:
                raise ValueError("prediction on failed ROI")
            continue
        values = row.get("hb_head_predictions")
        if not isinstance(values, dict) or set(values) != set(HEADS):
            raise ValueError("incomplete paired predictions")
        if not 0 <= _finite(row.get("dice")) <= 1:
            raise ValueError("invalid Dice")
        accepted.append(row)
        for site, pair in values.items():
            paired[site].append(
                (
                    pid,
                    y,
                    _finite(pair["manual_hb_g_dl"]),
                    _finite(pair["predicted_hb_g_dl"]),
                )
            )
    combined = _errors([item for group in paired.values() for item in group])
    by_head = {}
    for site, pairs in paired.items():
        # Descriptive bins only. A patient with multiple visits can span bins.
        by_head[site] = _errors(pairs) | {
            "by_reference_g_dl": {
                label: _errors([p for p in pairs if low <= p[1] < high])
                for label, low, high in [
                    ("<10", 0, 10),
                    ("[10,12)", 10, 12),
                    (">=12", 12, float("inf")),
                ]
            }
        }
    return dict(
        validation_images=len(seen),
        validation_patients=len({x["patient_id"] for x in entries}),
        roi_failures=len(entries) - len(accepted),
        n_roi_compared=len(accepted),
        accepted_patients=combined["patients"],
        n_hb_compared=combined["comparisons"],
        mean_dice=_mean([x["dice"] for x in accepted]),
        mean_abs_manual_error_g_dl=combined["manual_mae"],
        mean_abs_predicted_error_g_dl=combined["automatic_mae"],
        mean_predicted_minus_manual_hb_g_dl=combined["mean_signed_shift"],
        mean_abs_predicted_minus_manual_hb_g_dl=combined["mean_abs_shift"],
        change_in_mae_g_dl=combined["mae_change"],
        by_head_g_dl=by_head,
    )


def run(
    root: Path,
    phase_dir: Path,
    out_dir: Path,
    *,
    checkpoint: Path,
    expected_sha256: str,
    encoder_weights: Path,
    b4_weights: Path,
) -> dict[str, Any]:
    # 1. Load pinned Phase 3C development dataset.
    verification = json.loads(
        (phase_dir / "verification.json").read_text(encoding="utf-8")
    )
    pin = verification["files"]["development.json"]
    private_file = phase_dir / "prepared2/private.json"
    if (
        pin != MANIFEST
        or expected_sha256 != MODEL
        or verification["inputs"] != PRIVATE
        or sha(private_file) != PRIVATE
    ):
        raise ValueError("incorrect Phase 3C identity")
    rows, images, masks = bundle_inputs(phase_dir / "dataset", pin)
    val_idx = [i for i, r in enumerate(rows) if r["split"] == "validation"]
    priv_records = json.loads(private_file.read_bytes())["development"]
    directory = root / "phase2-v1/peru-metadata1"

    def table(filename, expected):
        raw = (directory / filename).read_bytes()
        if _sha256_bytes(raw) != expected:
            raise ValueError("provider table digest mismatch")
        return csv.DictReader(raw.decode("utf-8-sig").splitlines())

    hb_by_name = _link(
        rows,
        priv_records,
        table("images_metadata.csv", PINS[2]),
        table("patients_clinical_data.csv", PINS[3]),
    )
    service = ConjunctivaRoiService(
        checkpoint, expected_sha256=expected_sha256, encoder_weights=encoder_weights
    )
    meta = service.metadata
    if service.size != 384 or meta.get("manifest") != pin:
        raise ConjunctivaDataError("checkpoint and bundle mismatch")

    # 4. Frozen cross-cohort Hb colour heads and B4 backbone.
    heads = _load_hb_heads(root)
    b4_spec = model_meta("b4", "hb", None)
    b4_net = backbone(b4_spec, b4_weights)

    per_image: list[dict[str, Any]] = []

    for i in val_idx:
        name = priv_records[i]["file_name"]
        image = Image.fromarray(images[i])
        mask = masks[i]
        manual_roi = manual_roi_from_polygon(
            image, mask, image_sha256=_sha256_bytes(image.tobytes())
        )
        entry: dict[str, Any] = {
            "file_name": name,
            "patient_id": priv_records[i]["patient_id"],
            "split": rows[i]["split"],
            "linked_hb_g_dl": hb_by_name[name],
        }
        try:
            pred_roi = service.extract_roi(image)
        except ConjunctivaRoiError as exc:
            pred_roi = None
            entry["predicted_roi_error"] = str(exc)

        if pred_roi is not None:
            pred_mask = _roi_binary(pred_roi)
            manual_bin = mask > 127
            pred_bin = pred_mask
            # Compute manual vs predicted comparison.
            entry.update(
                _compare_entry(
                    image, manual_roi, pred_roi, manual_bin, pred_bin, b4_net
                )
            )
            # Hb predictions from the two cross-cohort colour heads.
            manual_feats = roi_color_features(manual_roi)
            pred_feats = roi_color_features(pred_roi)
            entry["hb_head_predictions"] = {}
            for site, head in heads.items():
                mh = _head_value(head, manual_feats)
                ph = _head_value(head, pred_feats)
                entry["hb_head_predictions"][site] = {
                    "manual_hb_g_dl": mh,
                    "predicted_hb_g_dl": ph,
                    "predicted_minus_manual": ph - mh,
                }
        per_image.append(entry)

    agg = aggregate(per_image)

    def mean_key(key):
        return _mean([_finite(e[key]) for e in per_image if e.get(key) is not None])

    summary: dict[str, Any] = {
        "cohort": "Phase 3C development validation (paired ROI analysis)",
        "split_manifest": str(phase_dir / "dataset" / "development.json"),
        "split_manifest_sha256": pin,
        "checkpoint": str(checkpoint),
        "checkpoint_sha256": expected_sha256,
        "architecture": meta["architecture"],
        "input_size": int(meta["size"]),
        "private_mapping_sha256": PRIVATE,
        "source_table_sha256": PINS[2:4],
        "head_sha256": HEADS,
        "pipeline_sha256": sha(Path(__file__)),
        "mean_bbox_iou": mean_key("bbox_iou"),
        "mean_iou": mean_key("iou"),
        "mean_precision": mean_key("precision"),
        "mean_recall": mean_key("recall"),
        "mean_area_ratio": mean_key("area_ratio"),
        "mean_color_feature_l2_diff": mean_key("color_feature_l2_diff"),
        "mean_b4_l2_diff": mean_key("b4_l2_diff"),
        "mean_b4_cosine_similarity": mean_key("b4_cosine_similarity"),
        "mean_outside_fraction": mean_key("outside_fraction"),
        "mean_missed_fraction": mean_key("missed_fraction"),
        "mean_rgb_mae": mean_key("rgb_mae"),
        "mean_excess_rgb_mae": mean_key("excess_rgb_mae"),
        "mean_red_fraction_mae": mean_key("red_fraction_mae"),
        "mean_feature_l2": mean_key("feature_l2"),
        **agg,
        "hb_head_sites": ["India", "Italy"],
        "hb_head_provenance": {
            "external_head_training_cohort": "Eyes-Defy-Anemia (India/Italy development splits)",
            "target_cohort": "Peruvian Valles et al. 2026 development validation",
            "target_cohort_used_to_fit_head": False,
            "cross_dataset_patient_identity_overlap_verified": False,
            "linked_hb_source": "published metadata (phase2-v1/peru-metadata1) verified image, patient and visit",
            "note": "Hb predictions are cross-cohort exploratory only; not validated Hb accuracy.",
        },
        "research_only": True,
        "clinical_approved": False,
    }

    out_dir.mkdir(parents=True, exist_ok=False)
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True, allow_nan=False), encoding="utf-8"
    )
    (out_dir / "per_image.json").write_text(
        json.dumps(per_image, indent=2, sort_keys=True, allow_nan=False),
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "validation_images": len(val_idx),
                "roi_compared": summary["n_roi_compared"],
                "roi_failures": summary["roi_failures"],
                "mean_bbox_iou": summary["mean_bbox_iou"],
                "mean_color_feature_l2_diff": summary["mean_color_feature_l2_diff"],
                "mean_b4_cosine_similarity": summary["mean_b4_cosine_similarity"],
                "n_hb_compared": agg["n_hb_compared"],
                "mean_abs_manual_error_g_dl": agg["mean_abs_manual_error_g_dl"],
                "mean_abs_predicted_error_g_dl": agg["mean_abs_predicted_error_g_dl"],
            },
            indent=2,
        )
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment_root", type=Path)
    parser.add_argument("phase_dir", type=Path)
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--checkpoint-sha256", required=True)
    parser.add_argument("--encoder-weights", type=Path, required=True)
    parser.add_argument("--b4-weights", type=Path, required=True)
    args = parser.parse_args(argv)
    run(
        args.experiment_root,
        args.phase_dir,
        args.out_dir,
        checkpoint=args.checkpoint,
        expected_sha256=args.checkpoint_sha256,
        encoder_weights=args.encoder_weights,
        b4_weights=args.b4_weights,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
