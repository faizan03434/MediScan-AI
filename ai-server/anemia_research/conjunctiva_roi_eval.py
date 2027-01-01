"""Phase 3B development-only ROI compatibility checks: manual polygon ROI vs predicted ROI.

Research-only. No patient-facing Hb estimates, binary anaemia labels or clinical advice.
"""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
import torch

from .conjunctiva import (
    ConjunctivaDataError,
    load_split_manifest,
    load_tables,
    rasterize_polygons,
    validate_mask,
    verify_record,
    sha256_file,
)
from .conjunctiva_phase3b import resolve_image_path
from .conjunctiva_service import (
    MAX_CROP_SIDE,
    ConjunctivaRoi,
    ConjunctivaRoiError,
    ConjunctivaRoiService,
    masked_crop,
    roi_color_features,
)
from .models import backbone, load_head, meta, preprocess
from .segmentation import binary_metrics, oversegmentation_metrics


def _quality(crop: Image.Image) -> dict[str, float]:
    gray = np.asarray(crop.convert("L"), dtype=np.float32)
    contrast = float(gray.std())
    gx = np.abs(np.diff(gray, axis=1)).mean() if gray.shape[1] > 1 else 0.0
    gy = np.abs(np.diff(gray, axis=0)).mean() if gray.shape[0] > 1 else 0.0
    return {"luminance_std": contrast, "edge_energy": float(gx + gy)}


def manual_roi_from_polygon(
    image: Image.Image,
    mask: np.ndarray,
    *,
    image_sha256: str,
    pad_fraction: float = 0.10,
) -> ConjunctivaRoi:
    """Construct the research ROI representation from the manual COCO mask, matching service padding."""
    if not isinstance(mask,np.ndarray) or mask.shape != (image.height, image.width):
        raise ConjunctivaDataError("manual mask/image size mismatch")
    if mask.dtype != bool and (mask.dtype != np.uint8 or not (
        np.isin(mask,[0,255]).all() or np.isin(mask,[0,1]).all())):
        raise ValueError("non-binary mask")
    binary = mask > 0
    if not binary.any():
        raise ConjunctivaDataError("empty manual mask")
    ys, xs = np.where(binary)
    h, w = binary.shape
    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    mx = int(round((x1 - x0) * pad_fraction))
    my = int(round((y1 - y0) * pad_fraction))
    x0, y0 = max(0, x0 - mx), max(0, y0 - my)
    x1, y1 = min(w, x1 + mx), min(h, y1 + my)
    crop = image.convert("RGB").crop((x0, y0, x1, y1))
    if max(crop.size) > MAX_CROP_SIDE:
        scale = MAX_CROP_SIDE / max(crop.size)
        crop = crop.resize(
            (max(1, int(crop.width * scale)), max(1, int(crop.height * scale))),
            Image.Resampling.BICUBIC,
        )
    full_mask = Image.fromarray((binary.astype(np.uint8) * 255), mode="L")
    return ConjunctivaRoi(
        crop=crop,
        mask=full_mask,
        bbox=(x0, y0, x1, y1),
        foreground_fraction=float(binary.mean()),
        largest_component_fraction=1.0,
        mean_probability=1.0,
        image_sha256=image_sha256,
        model_sha256="manual-coco-polygon",
        input_size=(w, h),
        crop_size=crop.size,
        quality=_quality(crop),
    )


def _bbox_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
    area_a = max(0, a[2] - a[0]) * max(0, a[3] - a[1])
    area_b = max(0, b[2] - b[0]) * max(0, b[3] - b[1])
    union = area_a + area_b - inter
    return inter / union if union else 0.0


def _overlay(image: Image.Image, gt: np.ndarray, pred: np.ndarray, path: Path) -> None:
    target_w = 512
    scale = target_w / image.width
    size = (target_w, max(1, int(round(image.height * scale))))
    base = np.asarray(image.convert("RGB").resize(size, Image.Resampling.BILINEAR), dtype=np.float32)
    g = np.asarray(Image.fromarray(gt.astype(np.uint8) * 255, "L").resize(size, Image.Resampling.NEAREST)) > 127
    p = np.asarray(Image.fromarray(pred.astype(np.uint8) * 255, "L").resize(size, Image.Resampling.NEAREST)) > 127
    out = base.copy()
    out[g] = out[g] * 0.55 + np.array([0, 255, 0], dtype=np.float32) * 0.45
    out[p] = out[p] * 0.55 + np.array([255, 60, 60], dtype=np.float32) * 0.45
    Image.fromarray(np.clip(out, 0, 255).astype(np.uint8), "RGB").save(path)


def _load_external_color_heads(root: Path) -> list[dict[str, Any]]:
    heads = []
    for site in ("India", "Italy"):
        base = root / "phase2-v1/transfer1" / site
        meta_path, head_path = base / "color.json", base / "color.pt"
        if not (meta_path.is_file() and head_path.is_file()):
            continue
        info = json.loads(meta_path.read_text(encoding="utf-8"))
        spec = info["meta"]
        if spec.get("target") != "hb" or spec.get("architecture") != "color":
            continue
        digest = sha256_file(head_path)
        if digest != info["sha256"]:
            raise ConjunctivaDataError(f"external head hash mismatch: {head_path}")
        head = load_head(head_path, digest, spec)
        heads.append({
            "site": site,
            "head": head,
            "meta": spec,
            "checkpoint_sha256": digest,
            "source": f"phase2-v1/transfer1/{site}/color.pt",
        })
    return heads


def evaluate_roi_compatibility(
    root: Path,
    phase_dir: Path,
    *,
    checkpoint: Path,
    checkpoint_sha256: str,
    encoder_weights: Path,
    size: int,
    out_dir: Path,
) -> dict[str, Any]:
    manifest = load_split_manifest(phase_dir / "splits/splits.json")
    tables = load_tables(root / "phase2-v1/peru-metadata1")
    records = manifest["splits"]["validation"]
    out_dir.mkdir(parents=True, exist_ok=False)
    overlay_dir = out_dir / "overlays"
    overlay_dir.mkdir()
    service = ConjunctivaRoiService(
        checkpoint,
        expected_sha256=checkpoint_sha256,
        encoder_weights=encoder_weights,
        size=size,
    )
    b4_path = root / "b4.pth"
    if not b4_path.is_file():
        raise ConjunctivaDataError("pinned EfficientNet-B4 weights missing")
    b4_spec = meta("b4", "hb", "phase3b-roi-compatibility-check")
    b4_net = backbone(b4_spec, b4_path)
    heads = _load_external_color_heads(root)
    if not heads:
        raise ConjunctivaDataError("no pinned Phase 2 colour heads available for exploratory check")

    per_image: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    heads_accum = {
        h["site"]: {"manual_hb": [], "predicted_hb": [], "hb_true": []} for h in heads
    }
    rep_shapes: dict[str, Any] = {}
    for rec in records:
        name = rec["file_name"]
        path = resolve_image_path(root, phase_dir, name)
        raw = path.read_bytes()
        info = verify_record(rec, raw, tables)
        with Image.open(io.BytesIO(raw)) as probe:
            probe.load()
            image = probe.convert("RGB")
        gt_mask = rasterize_polygons(image.size, tables.annotations[info["image_id"]]["segmentation"])
        validate_mask(gt_mask)
        gt_bool = gt_mask > 127
        manual = manual_roi_from_polygon(image, gt_mask, image_sha256=sha256_file(path))
        try:
            predicted = service.extract_roi(raw)
        except ConjunctivaRoiError as exc:
            failures.append({"file_name": name, "patient_id": rec["patient_id"], "reason": str(exc)})
            continue
        pred_bool = np.asarray(predicted.mask.convert("L")) > 127
        crop_area = (predicted.bbox[2] - predicted.bbox[0]) * (predicted.bbox[3] - predicted.bbox[1])
        if crop_area <= 0:
            failures.append({"file_name": name, "patient_id": rec["patient_id"], "reason": "empty bbox"})
            continue
        mask_metrics = binary_metrics((pred_bool.astype(np.uint8) * 255), gt_mask)
        mask_metrics.update(oversegmentation_metrics(
            (pred_bool.astype(np.uint8) * 255), gt_mask,
            boundary_radius=max(2, round(max(gt_mask.shape) * 0.04)),
        ))
        mask_metrics["bbox_iou"] = _bbox_iou(manual.bbox, predicted.bbox)
        manual_masked = masked_crop(manual)
        pred_masked = masked_crop(predicted)
        m_tensor, m_color = preprocess(manual_masked)
        p_tensor, p_color = preprocess(pred_masked)
        manual_features = [float(v) for v in roi_color_features(manual)]
        pred_features = [float(v) for v in roi_color_features(predicted)]
        if not np.allclose(manual_features, m_color.tolist(), atol=1e-6):
            raise ConjunctivaDataError("manual ROI colour preprocessing mismatch")
        rep_shapes = {
            "colour_feature_shape": list(m_color.shape),
            "colour_feature_count": int(m_color.numel()),
            "b4_input_shape": list(m_tensor.shape),
            "recipe": "rgb-foreground-black-pad380-bicubic-imagenet-v1",
        }
        color_l2 = float(np.linalg.norm(np.asarray(manual_features) - np.asarray(pred_features)))
        color_abs = (np.abs(np.asarray(manual_features) - np.asarray(pred_features))).tolist()
        with torch.no_grad():
            batch = torch.stack([m_tensor, p_tensor], dim=0)
            embeddings = b4_net(batch)
            if embeddings.shape != (2, 1792):
                raise ConjunctivaDataError(f"unexpected B4 feature shape: {tuple(embeddings.shape)}")
            b4_l2 = float(torch.linalg.norm(embeddings[0] - embeddings[1]))
            b4_cosine = float(torch.nn.functional.cosine_similarity(
                embeddings[0].unsqueeze(0), embeddings[1].unsqueeze(0)
            ))
        fp = pred_bool & ~gt_bool
        image_arr = np.asarray(image, dtype=np.float32)
        gt_mean_rgb = image_arr[gt_bool].mean(axis=0) if gt_bool.any() else np.zeros(3)
        fp_mean_rgb = image_arr[fp].mean(axis=0) if fp.any() else np.zeros(3)
        fp_color_shift = float(np.linalg.norm(fp_mean_rgb - gt_mean_rgb)) if fp.any() else 0.0
        head_deltas = {}
        hb_true = float(rec["hemoglobina_gdl"])
        with torch.no_grad():
            for h in heads:
                site = h["site"]
                m_hb = float(h["head"](m_color.unsqueeze(0))[0])
                p_hb = float(h["head"](p_color.unsqueeze(0))[0])
                heads_accum[site]["manual_hb"].append(m_hb)
                heads_accum[site]["predicted_hb"].append(p_hb)
                heads_accum[site]["hb_true"].append(hb_true)
                head_deltas[site] = {"predicted_minus_manual_hb": p_hb - m_hb}
        entry = {
            "file_name": name,
            "patient_id": rec["patient_id"],
            "gt_area_fraction": float(gt_bool.mean()),
            "predicted_mask": mask_metrics,
            "color_feature_manual": manual_features,
            "color_feature_predicted": pred_features,
            "color_feature_abs_diff": [float(v) for v in color_abs],
            "color_feature_l2_diff": color_l2,
            "b4_l2_diff": b4_l2,
            "b4_cosine_similarity": b4_cosine,
            "predicted_only_rgb_mean": [float(v) for v in fp_mean_rgb],
            "gt_rgb_mean": [float(v) for v in gt_mean_rgb],
            "predicted_only_rgb_shift_l2": fp_color_shift,
            "exploratory_heads": head_deltas,
            "roi_service_provenance": predicted.provenance(),
        }
        per_image.append(entry)
        _overlay(image, gt_bool, pred_bool, overlay_dir / (Path(name).stem + ".png"))

    if not per_image:
        raise ConjunctivaDataError("no successful ROI compatibility examples")

    def mean(key_path: str) -> float:
        total = 0.0
        for row in per_image:
            current: Any = row
            for part in key_path.split("."):
                current = current[part]
            total += float(current)
        return total / len(per_image)

    def mean_list(key: str) -> list[float]:
        arr = np.asarray([row[key] for row in per_image], dtype=np.float64)
        return [float(v) for v in arr.mean(axis=0)]

    color_abs_counts = {str(i): mean_list("color_feature_abs_diff")[i] for i in range(8)}
    summary = {
        "cohort": "Peruvian Valles et al. 2026 annotated development validation records",
        "split": {
            "manifest_sha256": sha256_file(phase_dir / "splits/splits.json"),
            "partition": "validation",
            "patient_count": manifest["patient_counts"]["validation"],
            "image_count": manifest["image_counts"]["validation"],
            "reserved_test_used": False,
        },
        "model": {
            "checkpoint_sha256": checkpoint_sha256,
            "size": size,
            "architecture": service.metadata["architecture"],
            "encoder_sha256": service.metadata["encoder_sha256"],
        },
        "representation_check": {
            **rep_shapes,
            "b4_feature_shape": [1792],
            "preprocess_contract_verified": True,
            "note": "manual and predicted ROIs both pass models.preprocess after masking outside the polygon/mask to black",
        },
        "count": len(per_image),
        "failures": failures,
        "failure_count": len(failures),
        "mean_dice": mean("predicted_mask.dice"),
        "mean_iou": mean("predicted_mask.iou"),
        "mean_precision": mean("predicted_mask.precision"),
        "mean_recall": mean("predicted_mask.recall"),
        "mean_area_ratio": mean("predicted_mask.area_ratio"),
        "mean_far_fp_fraction_of_prediction": mean("predicted_mask.far_fp_fraction_of_prediction"),
        "mean_far_fp_ratio_to_gt": mean("predicted_mask.far_fp_ratio_to_gt"),
        "mean_bbox_iou": mean("predicted_mask.bbox_iou"),
        "mean_color_feature_abs_diff": mean_list("color_feature_abs_diff"),
        "mean_color_feature_abs_diff_by_index": color_abs_counts,
        "mean_color_feature_l2_diff": mean("color_feature_l2_diff"),
        "mean_predicted_only_rgb_shift_l2": mean("predicted_only_rgb_shift_l2"),
        "mean_b4_l2_diff": mean("b4_l2_diff"),
        "mean_b4_cosine_similarity": mean("b4_cosine_similarity"),
        "failure_cases": failures,
        "worst_cases": {
            "lowest_dice": sorted(per_image, key=lambda r: r["predicted_mask"]["dice"])[:5],
            "highest_far_fp_fraction": sorted(
                per_image, key=lambda r: r["predicted_mask"]["far_fp_fraction_of_prediction"],
                reverse=True,
            )[:5],
            "highest_color_l2": sorted(per_image, key=lambda r: r["color_feature_l2_diff"], reverse=True)[:5],
            "lowest_b4_cosine": sorted(per_image, key=lambda r: r["b4_cosine_similarity"])[:5],
        },
        "exploratory_external_hb_heads": [],
        "research_only": True,
        "clinical_approved": False,
        "not_end_to_end_anaemia_accuracy": True,
    }
    for h in heads:
        site = h["site"]
        acc = heads_accum[site]
        if not acc["hb_true"]:
            continue
        manual = np.asarray(acc["manual_hb"], dtype=np.float64)
        pred = np.asarray(acc["predicted_hb"], dtype=np.float64)
        y = np.asarray(acc["hb_true"], dtype=np.float64)
        summary["exploratory_external_hb_heads"].append({
            "head_site": site,
            "source": h["source"],
            "head_meta": h["meta"],
            "checkpoint_sha256": h["checkpoint_sha256"],
            "n_paired": int(len(y)),
            "mean_predicted_minus_manual_hb_g_dl": float((pred - manual).mean()),
            "mean_abs_predicted_minus_manual_hb_g_dl": float(np.abs(pred - manual).mean()),
            "max_abs_predicted_minus_manual_hb_g_dl": float(np.abs(pred - manual).max()),
            "exploratory_mae_manual_roi_g_dl": float(np.abs(manual - y).mean()),
            "exploratory_mae_predicted_roi_g_dl": float(np.abs(pred - y).mean()),
            "exploratory_delta_mae_predicted_minus_manual_g_dl": float(
                (np.abs(pred - y) - np.abs(manual - y)).mean()
            ),
            "provenance": {
                "external_head_training_cohort": "Eyes-Defy-Anemia (India or Italy development split per site)",
                "target_cohort": "Peruvian Valles et al. 2026 development validation",
                "patient_grouped_target_split": True,
                "target_cohort_used_to_fit_head": False,
                "reserved_test_used": False,
                "cross_dataset_patient_identity_overlap_verified": False,
                "warning": "Cross-cohort exploratory prediction difference only; not validated Hb accuracy, "
                           "not end-to-end anaemia accuracy and not clinical evidence.",
            },
        })
    per_image_payload = {
        "summary": summary,
        "per_image": [
            {k: v for k, v in row.items() if k not in ("roi_service_provenance",)}
            for row in per_image
        ],
    }
    (out_dir / "roi_metrics.json").write_text(
        json.dumps(per_image_payload, indent=2, sort_keys=True), encoding="utf-8"
    )
    probe_summary = json.dumps({
        k: summary[k] for k in (
            "count", "failure_count", "mean_dice", "mean_iou", "mean_precision", "mean_recall",
            "mean_area_ratio", "mean_far_fp_fraction_of_prediction", "mean_bbox_iou",
            "mean_color_feature_l2_diff", "mean_b4_l2_diff", "mean_b4_cosine_similarity",
        )
    }, indent=2)
    print(probe_summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("experiment_root", type=Path)
    parser.add_argument("phase_dir", type=Path)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--checkpoint-sha256", required=True)
    parser.add_argument("--encoder-weights", type=Path, required=True)
    parser.add_argument("--size", type=int, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    evaluate_roi_compatibility(
        args.experiment_root,
        args.phase_dir,
        checkpoint=args.checkpoint,
        checkpoint_sha256=args.checkpoint_sha256,
        encoder_weights=args.encoder_weights,
        size=args.size,
        out_dir=args.out_dir,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
