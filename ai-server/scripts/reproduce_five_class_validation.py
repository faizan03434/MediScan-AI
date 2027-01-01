"""Independent validation-only reproduction of the verified five-class checkpoint.

Never trains, fine-tunes, modifies weights, or accesses test.csv. All inference
runs on CPU in eval/no-grad/float32 mode using the existing proposal_five_class
model factory, split loader, validation preprocessing, and core metrics.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shlex
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
AI_SERVER_DIR = SCRIPT_DIR.parent
if str(AI_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(AI_SERVER_DIR))

import numpy as np  # noqa: E402
import torch  # noqa: E402
from PIL import Image, ImageDraw, ImageFont, ImageOps  # noqa: E402
from sklearn.metrics import average_precision_score, roc_auc_score  # noqa: E402
from torch import nn  # noqa: E402
from torch.utils.data import DataLoader  # noqa: E402

from proposal_five_class.config import (  # noqa: E402
    ARCHITECTURE_NAME,
    CLASS_NAMES,
    DEFAULT_SEED,
    DROPOUT,
    IMAGENET_MEAN,
    IMAGENET_STD,
    IMAGE_SIZE,
    LABEL_SMOOTHING,
    NUM_CLASSES,
    RESIZE_SHORT_SIDE,
    VALIDATION_TRANSFORM_SPEC,
)
from proposal_five_class.data import (  # noqa: E402
    FiveClassImageDataset,
    build_validation_transform,
    load_rgb_image,
    load_split_csv,
)
from proposal_five_class.metrics import compute_classification_metrics  # noqa: E402
from proposal_five_class.model import (  # noqa: E402
    PretrainedWeightsSpec,
    build_efficientnet_b3,
)
from proposal_five_class.safe_checkpoint import (  # noqa: E402
    SAFE_LOAD_DESCRIPTION,
    safe_torch_load,
)
from proposal_five_class.runtime import (  # noqa: E402
    collect_environment,
    seed_everything,
    seed_worker,
    sha256_file,
    utc_now,
    write_json_atomic,
)

EXPECTED_RECORDED_EPOCH = 39
EXPECTED_ROWS = 2668
EXPECTED_PARAMETER_COUNT = 10_703_917
EXPECTED_BUFFER_ELEMENT_COUNT = 87_374
EXPECTED_STATE_DICT_TOTAL_NUMEL = 10_791_291
EXPECTED_VALIDATION_CSV_SHA256 = (
    "217e4d00b3530a1101784ace38829081109f9268d808c2dafd513d519733eec9"
)
PROB_FIELDS = [f"prob_{name}" for name in CLASS_NAMES]
PREDICTION_FIELDS = [
    "sample_index",
    "row_number",
    "relative_path",
    "true_label",
    "true_index",
    "predicted_label",
    "predicted_index",
    "confidence",
    "correct",
    *PROB_FIELDS,
]
AGGREGATE_FIELDS = [
    "val_loss",
    "accuracy",
    "balanced_accuracy",
    "macro_precision",
    "macro_recall",
    "macro_f1",
]
THRESHOLD_AGGREGATE_FIELDS = [
    "accuracy",
    "balanced_accuracy",
    "macro_precision",
    "macro_recall",
    "macro_f1",
]
PER_CLASS_FIELDS = ["precision", "recall", "f1"]


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--checkpoint", type=Path, required=True)
    p.add_argument("--validation-csv", type=Path, required=True)
    p.add_argument("--data-root", type=Path, required=True)
    p.add_argument("--output-dir", type=Path, required=True)
    p.add_argument("--recorded-dir", type=Path, required=True)
    p.add_argument("--batch-size", type=int, default=32)
    p.add_argument("--num-workers", type=int, default=0)
    return p.parse_args()


def safe_load_checkpoint(path: Path) -> dict[str, Any]:
    """Load only via the shared weights_only safe loader and NumPy allowlist."""
    checkpoint = safe_torch_load(path, map_location="cpu")
    if not isinstance(checkpoint, dict):
        raise TypeError(f"Expected checkpoint dict, got {type(checkpoint).__name__}")
    return checkpoint


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="raise")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def compare_number(recorded: Any, reproduced: float) -> dict[str, Any]:
    rec = float(recorded)
    rep = float(reproduced)
    diff = rep - rec
    abs_diff = abs(diff)
    return {
        "recorded": rec,
        "reproduced": rep,
        "difference_reproduced_minus_recorded": diff,
        "absolute_difference": abs_diff,
        "difference_percentage_points": diff * 100.0,
        "absolute_difference_percentage_points": abs_diff * 100.0,
        "exceeds_0.5_percentage_points": abs_diff > 0.005,
    }


def compare_support(recorded: Any, reproduced: Any) -> dict[str, Any]:
    rec = int(recorded)
    rep = int(reproduced)
    return {
        "recorded": rec,
        "reproduced": rep,
        "difference_reproduced_minus_recorded": rep - rec,
        "exact_match": rec == rep,
    }


def compare_confusion_matrix(recorded: Any, reproduced: Any) -> dict[str, Any]:
    rec = [[int(v) for v in row] for row in recorded]
    rep = [[int(v) for v in row] for row in reproduced]
    cells = []
    for i, name_i in enumerate(CLASS_NAMES):
        for j, name_j in enumerate(CLASS_NAMES):
            if rec[i][j] != rep[i][j]:
                cells.append(
                    {
                        "true_class": name_i,
                        "predicted_class": name_j,
                        "recorded": rec[i][j],
                        "reproduced": rep[i][j],
                        "difference": rep[i][j] - rec[i][j],
                    }
                )
    return {
        "recorded": rec,
        "reproduced": rep,
        "identical": rec == rep,
        "differing_cell_count": len(cells),
        "total_absolute_cell_difference": sum(abs(c["difference"]) for c in cells),
        "differing_cells": cells,
    }


def compare_aggregate(
    recorded: dict[str, Any], reproduced_metrics: dict[str, Any]
) -> dict[str, Any]:
    return {
        field: compare_number(recorded[field], reproduced_metrics[field])
        for field in AGGREGATE_FIELDS
    }


def compare_per_class(
    recorded: dict[str, Any], reproduced_metrics: dict[str, Any]
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name in CLASS_NAMES:
        rec = recorded[name]
        rep = reproduced_metrics["per_class"][name]
        result[name] = {
            **{
                field: compare_number(rec[field], rep[field])
                for field in PER_CLASS_FIELDS
            },
            "support": compare_support(rec["support"], rep["support"]),
        }
    return result


def compute_extra_metrics(
    y_true: np.ndarray, probs: np.ndarray
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compute ROC-AUC, AP, multiclass Brier, and 15-bin ECE."""
    num_bins = 15
    one_hot = np.eye(NUM_CLASSES, dtype=np.float64)[y_true]
    squared_error = (probs - one_hot) ** 2
    per_sample_brier = squared_error.sum(axis=1)
    brier_score = float(per_sample_brier.mean())

    confidences = probs.max(axis=1)
    predicted_from_probs = probs.argmax(axis=1)
    correct = (predicted_from_probs == y_true).astype(np.float64)
    edges = np.linspace(0.0, 1.0, num_bins + 1)
    # Bins cover [e_b, e_{b+1}) except the last bin, which includes 1.0.
    bin_indices = np.digitize(confidences, edges[1:-1], right=False)
    bin_indices = np.clip(bin_indices, 0, num_bins - 1)
    bin_rows: list[dict[str, Any]] = []
    ece = 0.0
    n = int(y_true.size)
    for b in range(num_bins):
        mask = bin_indices == b
        count = int(mask.sum())
        fraction = count / n
        if count:
            mean_conf = float(confidences[mask].mean())
            accuracy = float(correct[mask].mean())
            gap = abs(accuracy - mean_conf)
            weighted_gap = fraction * gap
            ece += weighted_gap
        else:
            mean_conf = None
            accuracy = None
            gap = None
            weighted_gap = 0.0
        bin_rows.append(
            {
                "bin_index": b,
                "lower_edge_inclusive": float(edges[b]),
                "upper_edge": float(edges[b + 1]),
                "upper_edge_inclusive": b == num_bins - 1,
                "count": count,
                "fraction_of_samples": fraction,
                "mean_confidence": mean_conf,
                "empirical_accuracy": accuracy,
                "absolute_gap": gap,
                "weighted_gap": weighted_gap,
            }
        )

    per_class_roc_auc: dict[str, float] = {}
    per_class_ap: dict[str, float] = {}
    for index, name in enumerate(CLASS_NAMES):
        binary = (y_true == index).astype(np.int64)
        per_class_roc_auc[name] = float(
            roc_auc_score(binary, probs[:, index])
        )
        per_class_ap[name] = float(
            average_precision_score(binary, probs[:, index])
        )
    extra = {
        "per_class_roc_auc_one_vs_rest": per_class_roc_auc,
        "per_class_average_precision_one_vs_rest": per_class_ap,
        "macro_roc_auc_one_vs_rest": float(np.mean(list(per_class_roc_auc.values()))),
        "macro_average_precision_one_vs_rest": float(
            np.mean(list(per_class_ap.values()))
        ),
        "multiclass_brier_score": brier_score,
        "expected_calibration_error": float(ece),
        "ece_num_bins": num_bins,
        "ece_bin_edges": [float(v) for v in edges],
        "ece_bin_assignment": (
            "equal-width 15 bins over [0,1]; bins 0..13 are [e_b,e_{b+1}), "
            "final bin 14 is [e_14,1.0] (includes confidence 1.0); "
            "confidence = max_k p_k; correctness = 1[argmax_k p_k == y_true]; "
            "ECE = sum_b (n_b/N) * |accuracy_b - confidence_b|; empty bins contribute 0"
        ),
        "multiclass_brier_definition": (
            "(1/N) * sum_{i=1..N} sum_{k=1..5} (p_{i,k} - 1[y_i=k])^2; "
            "squared errors summed over all five classes per sample, then "
            "averaged over the N=2668 samples (lower is better)"
        ),
    }
    return extra, bin_rows


def build_prediction_rows(
    records: Any,
    y_true: list[int],
    y_pred: list[int],
    probs: np.ndarray,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for i, record in enumerate(records):
        true_index = int(y_true[i])
        pred_index = int(y_pred[i])
        prob_row = probs[i]
        if int(prob_row.argmax()) != pred_index:
            raise AssertionError("Probability argmax differs from logits argmax.")
        confidence = float(prob_row[pred_index])
        row: dict[str, Any] = {
            "sample_index": i,
            "row_number": record.row_number,
            "relative_path": record.relative_path,
            "true_label": CLASS_NAMES[true_index],
            "true_index": true_index,
            "predicted_label": CLASS_NAMES[pred_index],
            "predicted_index": pred_index,
            "confidence": confidence,
            "correct": true_index == pred_index,
        }
        for k, field in enumerate(PROB_FIELDS):
            row[field] = float(prob_row[k])
        rows.append(row)
    return rows


def write_contact_sheet(
    path: Path,
    top20: list[dict[str, Any]],
    records: Any,
) -> None:
    cols, rows_count = 4, 5
    tile_w, tile_h = 300, 372
    img_h = 300
    gap, margin, header_h = 12, 20, 62
    sheet_w = margin * 2 + cols * tile_w + (cols - 1) * gap
    sheet_h = (
        margin * 2
        + header_h
        + rows_count * tile_h
        + (rows_count - 1) * gap
    )
    sheet = Image.new("RGB", (sheet_w, sheet_h), "#111827")
    draw = ImageDraw.Draw(sheet)

    def load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        candidates = [
            Path(r"C:\Windows\Fonts\arialbd.ttf" if bold else r"C:\Windows\Fonts\arial.ttf"),
            Path(r"C:\Windows\Fonts\segoeuib.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
            Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
            Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold else "/System/Library/Fonts/Supplemental/Arial.ttf"),
        ]
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return ImageFont.truetype(str(candidate), size=size)
            except OSError:
                pass
        return ImageFont.load_default()

    title_font = load_font(24, bold=True)
    sub_font = load_font(14)
    label_font = load_font(13, bold=True)
    detail_font = load_font(12)
    draw.text(
        (margin, margin - 4),
        "Validation-only reproduction - Top 20 most confident misclassifications",
        fill="#f9fafb",
        font=title_font,
    )
    draw.text(
        (margin, margin + 29),
        "Sorted by softmax confidence descending; labels are dataset-provided folder labels.",
        fill="#9ca3af",
        font=sub_font,
    )
    for idx, item in enumerate(top20):
        row_i, col_i = divmod(idx, cols)
        x0 = margin + col_i * (tile_w + gap)
        y0 = margin + header_h + row_i * (tile_h + gap)
        draw.rectangle(
            (x0, y0, x0 + tile_w - 1, y0 + tile_h - 1),
            fill="#1f2937",
            outline="#374151",
        )
        record = records[int(item["sample_index"])]
        image = load_rgb_image(record.image_path)
        fitted = ImageOps.contain(image, (img_h, img_h), Image.Resampling.LANCZOS)
        img_x = x0 + (tile_w - fitted.width) // 2
        img_y = y0 + (img_h - fitted.height) // 2
        sheet.paste(fitted, (img_x, img_y))
        true_label = item["true_label"]
        pred_label = item["predicted_label"]
        confidence = float(item["confidence"])
        true_prob_index = CLASS_NAMES.index(true_label)
        true_prob = float(item[PROB_FIELDS[true_prob_index]])
        text1 = (
            f"idx {item['sample_index']} | {true_label} -> {pred_label} | "
            f"conf {confidence:.4f}"
        )
        text2 = f"P(true class)={true_prob:.4f} | row {item['row_number']}"
        draw.text((x0 + 6, y0 + img_h + 6), text1, fill="#f9fafb", font=label_font)
        draw.text((x0 + 6, y0 + img_h + 25), text2, fill="#9ca3af", font=detail_font)
        draw.text(
            (x0 + 6, y0 + img_h + 44),
            f"most likely: {pred_label} ({confidence:.4f})",
            fill="#fbbf24",
            font=detail_font,
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(path, format="PNG")


def organize_comparisons(
    summary: dict[str, Any],
    epoch_metrics_row: dict[str, str],
    epoch_per_class_rows: list[dict[str, str]],
    reproduced: dict[str, Any],
    best_epoch: int,
) -> dict[str, Any]:
    summary_agg = summary["best_validation_metrics"]
    summary_pc = summary_agg["per_class"]
    summary_cm = summary_agg["confusion_matrix"]

    csv_recorded = {
        field: float(epoch_metrics_row[field]) for field in AGGREGATE_FIELDS
    }
    pc_csv_recorded: dict[str, Any] = {}
    for name in CLASS_NAMES:
        matches = [r for r in epoch_per_class_rows if r["class_name"] == name]
        if len(matches) != 1:
            raise AssertionError(
                f"Expected one epoch-{best_epoch} row for class {name}, got {len(matches)}"
            )
        row = matches[0]
        if int(row["class_index"]) != CLASS_NAMES.index(name):
            raise AssertionError(f"Class index mismatch for {name}: {row}")
        pc_csv_recorded[name] = {
            "precision": float(row["precision"]),
            "recall": float(row["recall"]),
            "f1": float(row["f1"]),
            "support": int(row["support"]),
        }

    comparisons: dict[str, Any] = {
        "run_summary_json": {
            "best_epoch_recorded": int(summary["best_epoch"]),
            "aggregate": compare_aggregate(summary_agg, reproduced),
            "per_class": compare_per_class(summary_pc, reproduced),
            "confusion_matrix": compare_confusion_matrix(
                summary_cm, reproduced["confusion_matrix"]
            ),
            "best_val_macro_f1": compare_number(
                summary["best_val_macro_f1"], reproduced["macro_f1"]
            ),
        },
        "validation_metrics_csv_epoch_39": {
            "aggregate": compare_aggregate(csv_recorded, reproduced),
        },
        "validation_per_class_metrics_csv_epoch_39": {
            "per_class": compare_per_class(pc_csv_recorded, reproduced),
        },
    }

    consistency: dict[str, Any] = {
        "aggregate_summary_minus_csv": {
            field: float(summary_agg[field]) - csv_recorded[field]
            for field in AGGREGATE_FIELDS
        },
        "per_class_summary_minus_csv": {
            name: {
                **{
                    field: float(summary_pc[name][field])
                    - pc_csv_recorded[name][field]
                    for field in PER_CLASS_FIELDS
                },
                "support": int(summary_pc[name]["support"])
                - pc_csv_recorded[name]["support"],
            }
            for name in CLASS_NAMES
        },
        "all_zero": True,
    }
    consistency["all_zero"] = all(
        v == 0.0 for v in consistency["aggregate_summary_minus_csv"].values()
    ) and all(
        v == 0
        for cls_values in consistency["per_class_summary_minus_csv"].values()
        for v in cls_values.values()
    )
    comparisons["recorded_sources_internal_consistency"] = consistency

    threshold_violations: list[dict[str, Any]] = []
    for source_name in ("run_summary_json", "validation_metrics_csv_epoch_39"):
        for field in THRESHOLD_AGGREGATE_FIELDS:
            result = comparisons[source_name]["aggregate"][field]
            if result["exceeds_0.5_percentage_points"]:
                threshold_violations.append(
                    {
                        "source": source_name,
                        "metric": field,
                        "difference_percentage_points": result[
                            "difference_percentage_points"
                        ],
                        "absolute_difference_percentage_points": result[
                            "absolute_difference_percentage_points"
                        ],
                    }
                )
    per_class_over_threshold: list[dict[str, Any]] = []
    for source_name in (
        "run_summary_json",
        "validation_per_class_metrics_csv_epoch_39",
    ):
        for name in CLASS_NAMES:
            for field in PER_CLASS_FIELDS:
                result = comparisons[source_name]["per_class"][name][field]
                if result["exceeds_0.5_percentage_points"]:
                    per_class_over_threshold.append(
                        {
                            "source": source_name,
                            "class": name,
                            "metric": field,
                            "difference_percentage_points": result[
                                "difference_percentage_points"
                            ],
                        }
                    )
    comparisons["threshold_check"] = {
        "threshold_percentage_points": 0.5,
        "aggregate_metrics_checked": THRESHOLD_AGGREGATE_FIELDS,
        "aggregate_differences_over_threshold": threshold_violations,
        "requires_investigation": bool(threshold_violations),
        "per_class_differences_over_threshold_informational": per_class_over_threshold,
    }
    return comparisons


def main() -> None:
    import subprocess

    args = parse_args()
    checkpoint_path = args.checkpoint.expanduser().resolve()
    validation_csv_path = args.validation_csv.expanduser().resolve()
    data_root = args.data_root.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()
    recorded_dir = args.recorded_dir.expanduser().resolve()
    if validation_csv_path.name.casefold() == "test.csv":
        raise ValueError("Refusing to use test.csv; only validation.csv is permitted.")
    if not checkpoint_path.is_file():
        raise FileNotFoundError(f"Checkpoint not found: {checkpoint_path}")
    if not validation_csv_path.is_file():
        raise FileNotFoundError(f"Validation CSV not found: {validation_csv_path}")
    if not data_root.is_dir():
        raise FileNotFoundError(f"Data root not found: {data_root}")
    for name in (
        "run_summary.json",
        "validation_metrics.csv",
        "validation_per_class_metrics.csv",
    ):
        if not (recorded_dir / name).is_file():
            raise FileNotFoundError(f"Recorded artifact not found: {recorded_dir / name}")
    output_dir.mkdir(parents=True, exist_ok=False)
    started_utc = utc_now()
    started_perf = time.perf_counter()
    command_args = [sys.executable, str(Path(__file__).resolve()), *sys.argv[1:]]
    if os.name == "nt":
        command = subprocess.list2cmdline(command_args)
    else:
        command = shlex.join(command_args)

    summary_path = recorded_dir / "run_summary.json"
    metrics_csv_path = recorded_dir / "validation_metrics.csv"
    per_class_csv_path = recorded_dir / "validation_per_class_metrics.csv"
    with summary_path.open("r", encoding="utf-8") as handle:
        run_summary = json.load(handle)
    best_epoch = int(run_summary["best_epoch"])
    if best_epoch != EXPECTED_RECORDED_EPOCH:
        raise AssertionError(
            f"Expected recorded best epoch {EXPECTED_RECORDED_EPOCH}, got {best_epoch}"
        )

    checkpoint_sha256 = sha256_file(checkpoint_path)
    validation_csv_sha256 = sha256_file(validation_csv_path)
    expected_ckpt_sha = run_summary["artifacts"]["best_model.pth"]["sha256"]
    if checkpoint_sha256 != "092aa91ff401d634e14547298f93d268f5bd8c0e2cd316de1e0ce34a0dfe9d15":
        raise ValueError("Unexpected EfficientNet-B3 validation checkpoint")
    if checkpoint_sha256 != expected_ckpt_sha:
        raise AssertionError(
            f"Checkpoint SHA-256 mismatch: {checkpoint_sha256} vs recorded {expected_ckpt_sha}"
        )
    sha_sums = checkpoint_path.parent / "SHA256SUMS.txt"
    if sha_sums.is_file():
        for line in sha_sums.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == "best_model.pth":
                if parts[0] != checkpoint_sha256:
                    raise AssertionError("Checkpoint SHA-256 differs from SHA256SUMS.txt.")
    recorded_val_sha = run_summary["split_provenance"]["validation_csv"]["sha256"]
    if validation_csv_sha256 != EXPECTED_VALIDATION_CSV_SHA256:
        raise AssertionError(
            "Validation CSV SHA-256 does not match the authoritative split hash."
        )
    if validation_csv_sha256 != recorded_val_sha:
        raise AssertionError(
            "Validation CSV SHA-256 does not match run_summary split provenance."
        )

    checkpoint = safe_load_checkpoint(checkpoint_path)
    if checkpoint.get("architecture") != ARCHITECTURE_NAME:
        raise AssertionError(f"Unexpected checkpoint architecture: {checkpoint.get('architecture')}")
    if int(checkpoint.get("num_classes", -1)) != NUM_CLASSES:
        raise AssertionError(f"Unexpected checkpoint num_classes: {checkpoint.get('num_classes')}")
    if list(checkpoint.get("class_names", [])) != list(CLASS_NAMES):
        raise AssertionError(f"Unexpected checkpoint class_names: {checkpoint.get('class_names')}")
    if int(checkpoint.get("epoch", -1)) != EXPECTED_RECORDED_EPOCH:
        raise AssertionError(f"Unexpected checkpoint epoch: {checkpoint.get('epoch')}")
    if int(checkpoint.get("best_epoch", -1)) != EXPECTED_RECORDED_EPOCH:
        raise AssertionError(f"Unexpected checkpoint best_epoch: {checkpoint.get('best_epoch')}")
    if list(run_summary.get("class_order", [])) != list(CLASS_NAMES):
        raise AssertionError("Recorded class order does not match proposal class order.")
    if run_summary.get("model", {}).get("architecture") != ARCHITECTURE_NAME:
        raise AssertionError("Recorded model architecture does not match.")
    ckpt_best_f1 = float(checkpoint["best_val_macro_f1"])
    if abs(ckpt_best_f1 - float(run_summary["best_val_macro_f1"])) > 1e-12:
        raise AssertionError("Checkpoint best_val_macro_f1 differs from run_summary.")

    state_dict = checkpoint.get("model_state_dict")
    if not isinstance(state_dict, dict):
        raise TypeError("checkpoint['model_state_dict'] is not a dict.")
    for key, value in state_dict.items():
        if not isinstance(key, str) or not isinstance(value, torch.Tensor):
            raise TypeError(f"Invalid state_dict entry: {key!r}")
        if value.is_floating_point() and value.dtype != torch.float32:
            raise AssertionError(f"Checkpoint tensor {key} is {value.dtype}, not float32.")
        if value.is_floating_point() and not bool(torch.isfinite(value.detach()).all().item()):
            raise AssertionError(f"Checkpoint tensor {key} contains non-finite values.")
    for key in ("classifier.1.weight", "classifier.1.bias"):
        if key not in state_dict:
            raise KeyError(f"Missing checkpoint tensor {key}")
    if tuple(state_dict["classifier.1.weight"].shape) != (NUM_CLASSES, 1536):
        raise AssertionError("Checkpoint classifier weight shape mismatch.")
    if tuple(state_dict["classifier.1.bias"].shape) != (NUM_CLASSES,):
        raise AssertionError("Checkpoint classifier bias shape mismatch.")
    state_dict_total_numel = int(sum(v.numel() for v in state_dict.values()))
    if state_dict_total_numel != EXPECTED_STATE_DICT_TOTAL_NUMEL:
        raise AssertionError(
            f"State-dict total elements {state_dict_total_numel} != expected "
            f"{EXPECTED_STATE_DICT_TOTAL_NUMEL}"
        )

    seed_settings = seed_everything(DEFAULT_SEED)
    device = torch.device("cpu")
    environment = collect_environment(device, seed_settings)
    environment["runtime_threads"] = {
        "torch_num_threads": int(torch.get_num_threads()),
        "torch_num_interop_threads": int(torch.get_num_interop_threads()),
        "cpu_count": os.cpu_count(),
    }
    environment["device_used"] = "cpu"
    environment["cuda_available"] = bool(torch.cuda.is_available())

    weights_spec = PretrainedWeightsSpec(
        selection="none",
        identifier="UNTRAINED_INITIALIZATION_ONLY_REPLACED_BY_STRICT_CHECKPOINT_LOAD",
    )
    model = build_efficientnet_b3(
        weights_spec,
        num_classes=NUM_CLASSES,
        dropout=DROPOUT,
        allow_untrained=True,
    )
    if not isinstance(model.classifier, nn.Sequential) or len(model.classifier) != 2:
        raise AssertionError("Model classifier is not a two-layer Sequential.")
    if not isinstance(model.classifier[0], nn.Dropout) or abs(model.classifier[0].p - DROPOUT) > 0:
        raise AssertionError("Model classifier dropout layer does not match p=0.3.")
    linear = model.classifier[1]
    if (
        not isinstance(linear, nn.Linear)
        or linear.in_features != 1536
        or linear.out_features != NUM_CLASSES
        or linear.bias is None
    ):
        raise AssertionError("Model classifier linear layer shape/bias mismatch.")
    parameter_count = int(sum(p.numel() for p in model.parameters()))
    if parameter_count != EXPECTED_PARAMETER_COUNT:
        raise AssertionError(
            f"Parameter count {parameter_count} != expected {EXPECTED_PARAMETER_COUNT}"
        )
    buffer_element_count = int(sum(b.numel() for b in model.buffers()))
    if buffer_element_count != EXPECTED_BUFFER_ELEMENT_COUNT:
        raise AssertionError(
            f"Buffer element count {buffer_element_count} != expected "
            f"{EXPECTED_BUFFER_ELEMENT_COUNT}"
        )
    if parameter_count + buffer_element_count != state_dict_total_numel:
        raise AssertionError(
            "Model parameter+buffer element count does not equal checkpoint state-dict total."
        )
    load_result = model.load_state_dict(state_dict, strict=True)
    if load_result.missing_keys or load_result.unexpected_keys:
        raise AssertionError(f"Strict load mismatch: {load_result}")
    model_state = model.state_dict()
    if set(model_state) != set(state_dict):
        raise AssertionError("Loaded model state_dict keys differ from checkpoint.")
    for key, loaded_tensor in model_state.items():
        if not torch.equal(loaded_tensor.detach().cpu(), state_dict[key].detach().cpu()):
            raise AssertionError(f"Loaded weight {key} is not bitwise equal to checkpoint.")
    for name, tensor in list(model.named_parameters()) + list(model.named_buffers()):
        if tensor.is_floating_point() and tensor.dtype != torch.float32:
            raise AssertionError(f"Model tensor {name} is {tensor.dtype}, not float32.")
    model.to(device)
    model.eval()
    if model.training:
        raise AssertionError("Model is not in eval mode.")

    validation_data = load_split_csv(
        validation_csv_path,
        data_root,
        expected_partition="validation",
        require_all_classes=True,
    )
    if len(validation_data.records) != EXPECTED_ROWS:
        raise AssertionError(
            f"Expected {EXPECTED_ROWS} validation rows, got {len(validation_data.records)}"
        )
    if validation_data.partition != "validation" or validation_data.label_status != run_summary["label_status"]:
        raise AssertionError("Validation split partition or label_status mismatch.")
    transform = build_validation_transform()
    dataset = FiveClassImageDataset(validation_data.records, transform)
    loader = DataLoader(
        dataset,
        batch_size=args.batch_size,
        shuffle=False,
        num_workers=args.num_workers,
        pin_memory=False,
        worker_init_fn=seed_worker if args.num_workers > 0 else None,
    )

    criterion = nn.CrossEntropyLoss(label_smoothing=LABEL_SMOOTHING)
    y_true: list[int] = []
    y_pred: list[int] = []
    prob_chunks: list[np.ndarray] = []
    batch_sizes: list[int] = []
    total_loss = 0.0
    total = 0
    inference_started_utc = utc_now()
    inference_started = time.perf_counter()
    print(
        f"[progress] starting validation inference: samples={len(dataset)} "
        f"batches={len(loader)} batch_size={args.batch_size} "
        f"num_workers={args.num_workers} device=cpu",
        flush=True,
    )
    with torch.no_grad():
        for batch_index, (images, labels) in enumerate(loader, start=1):
            images = images.to(device=device, dtype=torch.float32)
            labels = labels.to(device=device)
            with torch.amp.autocast(device_type="cpu", enabled=False):
                logits = model(images)
                if logits.dtype != torch.float32:
                    raise AssertionError(f"Batch {batch_index}: logits dtype {logits.dtype}")
                if not bool(torch.isfinite(logits).all().item()):
                    raise AssertionError(f"Batch {batch_index}: non-finite logits")
                loss = criterion(logits, labels)
                if loss.dtype != torch.float32:
                    raise AssertionError(f"Batch {batch_index}: loss dtype {loss.dtype}")
            loss_value = float(loss.detach().item())
            if not math.isfinite(loss_value):
                raise AssertionError(f"Batch {batch_index}: non-finite loss {loss_value}")
            probs_tensor = torch.softmax(logits.detach().float(), dim=1)
            if not bool(torch.isfinite(probs_tensor).all().item()):
                raise AssertionError(f"Batch {batch_index}: non-finite probabilities")
            predictions = probs_tensor.argmax(dim=1)
            if not torch.equal(predictions, logits.detach().argmax(dim=1)):
                raise AssertionError("Softmax argmax differs from logits argmax.")
            batch_size = int(labels.numel())
            batch_sizes.append(batch_size)
            total_loss += loss_value * batch_size
            total += batch_size
            y_true.extend(int(v) for v in labels.detach().cpu().tolist())
            y_pred.extend(int(v) for v in predictions.detach().cpu().tolist())
            prob_chunks.append(probs_tensor.detach().cpu().numpy().astype(np.float64))
            if batch_index == 1 or batch_index % 8 == 0 or batch_index == len(loader):
                elapsed = time.perf_counter() - inference_started
                print(
                    f"[progress] batch {batch_index}/{len(loader)} "
                    f"samples={total}/{EXPECTED_ROWS} elapsed={elapsed:.2f}s "
                    f"last_loss={loss_value:.8f}",
                    flush=True,
                )
    inference_seconds = time.perf_counter() - inference_started
    inference_completed_utc = utc_now()
    if total != EXPECTED_ROWS or len(y_true) != EXPECTED_ROWS:
        raise AssertionError(f"Inference processed {total} samples, expected {EXPECTED_ROWS}")
    if model.training:
        raise AssertionError("Model left eval mode during inference.")
    probs = np.vstack(prob_chunks)
    if probs.shape != (EXPECTED_ROWS, NUM_CLASSES):
        raise AssertionError(f"Unexpected probability matrix shape: {probs.shape}")
    if not np.all(np.isfinite(probs)):
        raise AssertionError("Non-finite probabilities in matrix.")
    if not np.allclose(probs.sum(axis=1), 1.0, rtol=1e-5, atol=1e-5):
        raise AssertionError("Probability rows do not sum to 1 within tolerance.")
    val_loss = float(total_loss / total)

    core_metrics = compute_classification_metrics(y_true, y_pred, CLASS_NAMES)
    y_true_np = np.asarray(y_true, dtype=np.int64)
    extra_metrics, bin_rows = compute_extra_metrics(y_true_np, probs)
    reproduced: dict[str, Any] = {
        **core_metrics,
        "val_loss": val_loss,
        **extra_metrics,
    }
    for name in CLASS_NAMES:
        reproduced["per_class"][name]["roc_auc"] = extra_metrics[
            "per_class_roc_auc_one_vs_rest"
        ][name]
        reproduced["per_class"][name]["average_precision"] = extra_metrics[
            "per_class_average_precision_one_vs_rest"
        ][name]

    epoch_metrics_rows = read_csv_rows(metrics_csv_path)
    epoch_metrics_matches = [
        r for r in epoch_metrics_rows if int(r["epoch"]) == best_epoch
    ]
    if len(epoch_metrics_matches) != 1:
        raise AssertionError(
            f"Expected one epoch-{best_epoch} row in validation_metrics.csv"
        )
    epoch_metrics_row = epoch_metrics_matches[0]
    epoch_pc_rows = read_csv_rows(per_class_csv_path)
    epoch_pc_matches = [
        r for r in epoch_pc_rows if int(r["epoch"]) == best_epoch
    ]
    if len(epoch_pc_matches) != 5:
        raise AssertionError(
            f"Expected five epoch-{best_epoch} rows in per-class CSV"
        )
    recorded_supports = {
        r["class_name"]: int(r["support"]) for r in epoch_pc_matches
    }
    if validation_data.class_counts != {
        name: recorded_supports[name] for name in CLASS_NAMES
    }:
        raise AssertionError("Validation class counts mismatch recorded supports.")

    comparisons = organize_comparisons(
        run_summary,
        epoch_metrics_row,
        epoch_pc_matches,
        reproduced,
        best_epoch,
    )
    comparisons["run_summary_json"]["path"] = str(summary_path)
    comparisons["validation_metrics_csv_epoch_39"]["path"] = str(metrics_csv_path)
    comparisons["validation_metrics_csv_epoch_39"]["sha256"] = sha256_file(
        metrics_csv_path
    )
    comparisons["validation_per_class_metrics_csv_epoch_39"]["path"] = str(
        per_class_csv_path
    )
    comparisons["validation_per_class_metrics_csv_epoch_39"]["sha256"] = sha256_file(
        per_class_csv_path
    )
    comparisons["run_summary_json"]["sha256"] = sha256_file(summary_path)

    predictions = build_prediction_rows(
        validation_data.records, y_true, y_pred, probs
    )
    misclassifications = [r for r in predictions if not r["correct"]]
    top20 = sorted(
        misclassifications,
        key=lambda r: (-float(r["confidence"]), int(r["sample_index"])),
    )[:20]
    pred_path = output_dir / "validation_predictions.csv"
    mis_path = output_dir / "misclassifications.csv"
    top20_path = output_dir / "top20_confident_misclassifications.csv"
    sheet_path = output_dir / "top20_confident_misclassifications.png"
    bins_path = output_dir / "calibration_bins.csv"
    cm_path = output_dir / "confusion_matrix.csv"
    write_csv(pred_path, PREDICTION_FIELDS, predictions)
    write_csv(mis_path, PREDICTION_FIELDS, misclassifications)
    write_csv(top20_path, PREDICTION_FIELDS, top20)
    write_csv(bins_path, list(bin_rows[0].keys()), bin_rows)
    cm_rows = [
        {"true_label": CLASS_NAMES[i], **{CLASS_NAMES[j]: reproduced["confusion_matrix"][i][j] for j in range(NUM_CLASSES)}}
        for i in range(NUM_CLASSES)
    ]
    write_csv(cm_path, ["true_label", *CLASS_NAMES], cm_rows)
    write_contact_sheet(sheet_path, top20, validation_data.records)

    comp_rows = []
    for field in AGGREGATE_FIELDS:
        s = comparisons["run_summary_json"]["aggregate"][field]
        c = comparisons["validation_metrics_csv_epoch_39"]["aggregate"][field]
        comp_rows.append(
            {
                "metric": field,
                "recorded_run_summary": s["recorded"],
                "recorded_validation_metrics_csv": c["recorded"],
                "reproduced": s["reproduced"],
                "diff_vs_run_summary": s["difference_reproduced_minus_recorded"],
                "diff_pp_vs_run_summary": s["difference_percentage_points"],
                "diff_vs_validation_metrics_csv": c["difference_reproduced_minus_recorded"],
                "diff_pp_vs_validation_metrics_csv": c["difference_percentage_points"],
                "exceeds_0.5pp_vs_run_summary": s["exceeds_0.5_percentage_points"],
                "exceeds_0.5pp_vs_validation_metrics_csv": c["exceeds_0.5_percentage_points"],
            }
        )
    write_csv(
        output_dir / "metric_comparison.csv",
        list(comp_rows[0].keys()),
        comp_rows,
    )
    pc_comp_rows = []
    for name in CLASS_NAMES:
        for field in PER_CLASS_FIELDS:
            s = comparisons["run_summary_json"]["per_class"][name][field]
            c = comparisons["validation_per_class_metrics_csv_epoch_39"]["per_class"][name][field]
            pc_comp_rows.append(
                {
                    "class_name": name,
                    "class_index": CLASS_NAMES.index(name),
                    "metric": field,
                    "recorded_run_summary": s["recorded"],
                    "recorded_validation_per_class_metrics_csv": c["recorded"],
                    "reproduced": s["reproduced"],
                    "diff_vs_run_summary": s["difference_reproduced_minus_recorded"],
                    "diff_pp_vs_run_summary": s["difference_percentage_points"],
                    "diff_vs_validation_per_class_metrics_csv": c["difference_reproduced_minus_recorded"],
                    "diff_pp_vs_validation_per_class_metrics_csv": c["difference_percentage_points"],
                    "exceeds_0.5pp_vs_run_summary": s["exceeds_0.5_percentage_points"],
                    "exceeds_0.5pp_vs_validation_per_class_metrics_csv": c["exceeds_0.5_percentage_points"],
                }
            )
    write_csv(
        output_dir / "per_class_metric_comparison.csv",
        list(pc_comp_rows[0].keys()),
        pc_comp_rows,
    )

    metric_definitions = {
        "validation_loss": (
            "CrossEntropyLoss(label_smoothing=0.1) in float32 on CPU; each batch's "
            "mean loss weighted by batch size and summed, divided by 2668."
        ),
        "accuracy": "Fraction of samples whose predicted label equals true label.",
        "balanced_accuracy": "Unweighted mean of the five per-class recalls (sklearn).",
        "macro_precision": "Unweighted mean of the five per-class precisions; zero_division=0.",
        "macro_recall": "Unweighted mean of the five per-class recalls; zero_division=0.",
        "macro_f1": "Unweighted mean of the five per-class F1 scores; zero_division=0.",
        "per_class_metrics": (
            "Per-class precision, recall, F1, support from proposal_five_class.metrics."
        ),
        "roc_auc": (
            "Per-class one-vs-rest ROC-AUC via sklearn.metrics.roc_auc_score on "
            "softmax probabilities; macro value is unweighted mean over classes."
        ),
        "average_precision": (
            "Per-class one-vs-rest average precision via "
            "sklearn.metrics.average_precision_score on softmax probabilities; "
            "macro value is unweighted mean over classes."
        ),
        "multiclass_brier_score": extra_metrics["multiclass_brier_definition"],
        "expected_calibration_error": extra_metrics["ece_bin_assignment"],
    }

    completed_utc = utc_now()
    total_seconds = time.perf_counter() - started_perf
    threshold_check = comparisons["threshold_check"]
    max_abs_diff_pp = max(
        comparisons[src]["aggregate"][field][
            "absolute_difference_percentage_points"
        ]
        for src in ("run_summary_json", "validation_metrics_csv_epoch_39")
        for field in THRESHOLD_AGGREGATE_FIELDS
    )
    model_metadata = {
        "checkpoint_architecture": checkpoint["architecture"],
        "checkpoint_num_classes": int(checkpoint["num_classes"]),
        "checkpoint_class_names": list(checkpoint["class_names"]),
        "checkpoint_epoch": int(checkpoint["epoch"]),
        "checkpoint_best_epoch": int(checkpoint["best_epoch"]),
        "checkpoint_best_val_macro_f1": ckpt_best_f1,
        "checkpoint_format_version": checkpoint.get("format_version"),
        "checkpoint_label_status": checkpoint.get("label_status"),
        "model_factory": "proposal_five_class.model.build_efficientnet_b3",
        "model_factory_weights_spec": weights_spec.to_dict(),
        "model_classifier_structure": "Sequential(Dropout(p=0.3, inplace=True), Linear(in_features=1536, out_features=5, bias=True))",
        "classifier_weight_shape": list(state_dict["classifier.1.weight"].shape),
        "classifier_bias_shape": list(state_dict["classifier.1.bias"].shape),
        "parameter_count": parameter_count,
        "expected_parameter_count": EXPECTED_PARAMETER_COUNT,
        "buffer_element_count": buffer_element_count,
        "expected_buffer_element_count": EXPECTED_BUFFER_ELEMENT_COUNT,
        "state_dict_total_numel": state_dict_total_numel,
        "expected_state_dict_total_numel": EXPECTED_STATE_DICT_TOTAL_NUMEL,
        "parameter_count_note": (
            "10,791,291 is the total element count across all 574 state-dict tensors "
            "(parameters plus BatchNorm running statistics/counters and other buffers). "
            "The nn.Parameter count is 10,703,917 and buffers contribute 87,374 elements."
        ),
        "strict_load": True,
        "missing_keys": [],
        "unexpected_keys": [],
        "loaded_weights_bitwise_equal_to_checkpoint": True,
        "checkpoint_state_dict_tensor_count": len(state_dict),
        "safe_load": {
            "weights_only": True,
            "safe_globals": SAFE_LOAD_DESCRIPTION,
            "safe_globals_cleared_after_load": True,
        },
    }
    output_files = {
        "reproduction_report": str(output_dir / "reproduction_report.md"),
        "reproduction_summary": str(output_dir / "reproduction_summary.json"),
        "validation_predictions_csv": str(pred_path),
        "misclassifications_csv": str(mis_path),
        "top20_confident_misclassifications_csv": str(top20_path),
        "top20_confident_misclassifications_png": str(sheet_path),
        "calibration_bins_csv": str(bins_path),
        "confusion_matrix_csv": str(cm_path),
        "metric_comparison_csv": str(output_dir / "metric_comparison.csv"),
        "per_class_metric_comparison_csv": str(
            output_dir / "per_class_metric_comparison.csv"
        ),
    }
    final_summary: dict[str, Any] = {
        "schema_version": "1.0",
        "status": "completed",
        "scope": "independent_validation_only_checkpoint_reproduction",
        "created_utc": started_utc,
        "completed_utc": completed_utc,
        "total_seconds": total_seconds,
        "inference_started_utc": inference_started_utc,
        "inference_completed_utc": inference_completed_utc,
        "inference_seconds": inference_seconds,
        "command": command,
        "working_directory": os.getcwd(),
        "script_path": str(Path(__file__).resolve()),
        "output_dir": str(output_dir),
        "environment": environment,
        "recorded_training_environment": {
            "source": str(recorded_dir / "environment.json"),
            "python": run_summary.get("runtime", {}).get("device"),
        },
        "checkpoint": {
            "path": str(checkpoint_path),
            "bytes": checkpoint_path.stat().st_size,
            "sha256": checkpoint_sha256,
            "sha256_matches_run_summary": True,
            "metadata": model_metadata,
        },
        "validation_input": {
            "path": str(validation_csv_path),
            "sha256": validation_csv_sha256,
            "sha256_matches_authoritative_split": True,
            "rows": len(validation_data.records),
            "partition": validation_data.partition,
            "label_status": validation_data.label_status,
            "class_counts": validation_data.class_counts,
            "used_only_validation_partition": True,
            "test_csv_accessed": False,
        },
        "data_root": str(data_root),
        "preprocessing": {
            "color_mode": "RGB",
            "exif_transpose": True,
            "resize_short_side": RESIZE_SHORT_SIDE,
            "resize_interpolation": "bicubic",
            "resize_antialias": True,
            "center_crop": [IMAGE_SIZE, IMAGE_SIZE],
            "imagenet_mean": list(IMAGENET_MEAN),
            "imagenet_std": list(IMAGENET_STD),
            "validation_transform_spec": list(VALIDATION_TRANSFORM_SPEC),
            "stochastic_augmentation": False,
            "source": "proposal_five_class.data.build_validation_transform + FiveClassImageDataset",
        },
        "inference_settings": {
            "device": "cpu",
            "eval_mode": True,
            "torch_no_grad": True,
            "autocast_disabled": True,
            "float32": True,
            "cross_entropy_label_smoothing": LABEL_SMOOTHING,
            "batch_size": args.batch_size,
            "num_workers": args.num_workers,
            "shuffle": False,
            "batches": len(batch_sizes),
            "batch_sizes": batch_sizes,
            "samples": total,
            "all_logits_finite": True,
            "all_probabilities_finite": True,
        },
        "metric_definitions": metric_definitions,
        "metrics": reproduced,
        "comparisons": comparisons,
        "comparison_status": {
            "threshold_percentage_points": 0.5,
            "max_absolute_difference_pp_across_threshold_metrics": max_abs_diff_pp,
            "requires_investigation": threshold_check["requires_investigation"],
            "within_0.5pp_tolerance": not threshold_check["requires_investigation"],
            "confusion_matrix_matches_run_summary": comparisons[
                "run_summary_json"
            ]["confusion_matrix"]["identical"],
            "recorded_sources_internally_consistent": comparisons[
                "recorded_sources_internal_consistency"
            ]["all_zero"],
        },
        "counts": {
            "validation_samples": len(predictions),
            "correct_predictions": sum(1 for r in predictions if r["correct"]),
            "misclassifications": len(misclassifications),
            "top_confident_misclassifications_listed": len(top20),
        },
        "top20_confident_misclassifications": [
            {
                "sample_index": r["sample_index"],
                "row_number": r["row_number"],
                "relative_path": r["relative_path"],
                "true_label": r["true_label"],
                "predicted_label": r["predicted_label"],
                "confidence": r["confidence"],
            }
            for r in top20
        ],
        "outputs": output_files,
        "label_status": validation_data.label_status,
        "caveats": run_summary.get("caveats", []),
    }
    write_json_atomic(output_dir / "reproduction_summary.json", final_summary)
    report_text = format_markdown_report(
        final_summary,
        reproduced,
        comparisons,
        bin_rows,
        predictions,
        misclassifications,
        top20,
        output_files,
    )
    (output_dir / "reproduction_report.md").write_text(
        report_text, encoding="utf-8", newline="\n"
    )
    print(json.dumps(
        {
            "status": final_summary["status"],
            "completion_note": "All requested validation-only reproduction outputs were generated.",
            "validation_samples": len(predictions),
            "misclassifications": len(misclassifications),
            "macro_f1": reproduced["macro_f1"],
            "accuracy": reproduced["accuracy"],
            "max_abs_diff_pp": max_abs_diff_pp,
            "requires_investigation": threshold_check["requires_investigation"],
            "output_dir": str(output_dir),
            "report": output_files["reproduction_report"],
        },
        indent=2,
    ), flush=True)


def format_markdown_report(
    final_summary: dict[str, Any],
    reproduced: dict[str, Any],
    comparisons: dict[str, Any],
    bin_rows: list[dict[str, Any]],
    predictions: list[dict[str, Any]],
    misclassifications: list[dict[str, Any]],
    top20: list[dict[str, Any]],
    output_files: dict[str, str],
) -> str:
    def f12(value: Any) -> str:
        return f"{float(value):.12f}"

    def fpp(value: Any) -> str:
        return f"{float(value):+.8f}"

    def pct_str(value: Any) -> str:
        return f"{float(value) * 100.0:.12f}%"

    env = final_summary["environment"]
    ckpt = final_summary["checkpoint"]
    meta = ckpt["metadata"]
    val = final_summary["validation_input"]
    settings = final_summary["inference_settings"]
    status = final_summary["comparison_status"]
    lines: list[str] = []
    lines.append("# Validation-Only Reproduction Report - Proposal Five-Class EfficientNet-B3")
    lines.append("")
    lines.append(f"- **Status:** `{final_summary['status']}`")
    lines.append(
        "- **Scope:** independent validation-only reproduction of the verified epoch-39 checkpoint "
        "on the 2,668-row authoritative validation split."
    )
    lines.append(
        "- **Result vs 0.5 percentage-point tolerance:** "
        + (
            "**PASS - no aggregate accuracy/balanced-accuracy/macro precision/recall/F1 "
            f"difference exceeded 0.5 pp (max observed difference: {status['max_absolute_difference_pp_across_threshold_metrics']:.8f} pp).**"
            if status["within_0.5pp_tolerance"]
            else "**REQUIRES INVESTIGATION - at least one aggregate metric exceeded 0.5 pp.**"
        )
    )
    lines.append(f"- **Started (UTC):** {final_summary['created_utc']}")
    lines.append(f"- **Completed (UTC):** {final_summary['completed_utc']}")
    lines.append(
        f"- **Runtime:** {final_summary['total_seconds']:.3f} s total; "
        f"{final_summary['inference_seconds']:.3f} s inference ({settings['batches']} batches, "
        f"batch size {settings['batch_size']}, device `{settings['device']}`)."
    )
    lines.append("- **No training, fine-tuning, weight updates, or parameter tuning were performed.**")
    lines.append("- **`validation.csv` was the only split loaded.** `test.csv` was never loaded, inspected, or evaluated.")
    lines.append("")

    lines.append("## Command")
    lines.append("")
    lines.append("```text")
    lines.append(final_summary["command"])
    lines.append("```")
    lines.append("")
    lines.append(f"Working directory: `{final_summary['working_directory']}`")
    lines.append("")

    lines.append("## Environment (actual execution)")
    lines.append("")
    lines.append("| Field | Value |")
    lines.append("|---|---|")
    lines.append(f"| Device used | `{env['hardware']['device']}` (CUDA available: `{env['cuda_available']}`) |")
    lines.append(f"| Python | `{env['python']['version']}` ({env['python']['implementation']}) |")
    lines.append(f"| Torch | `{env['packages']['torch']}` |")
    lines.append(f"| Torchvision | `{env['packages']['torchvision']}` |")
    lines.append(f"| NumPy | `{env['packages']['numpy']}` |")
    lines.append(f"| Pillow | `{env['packages']['pillow']}` |")
    lines.append(f"| scikit-learn | `{env['packages']['scikit_learn']}` |")
    lines.append(f"| Platform | `{env['hardware']['platform']}` ({env['hardware']['machine']}) |")
    lines.append(
        f"| CPU / threads | {env['runtime_threads']['cpu_count']} logical CPUs; "
        f"torch threads={env['runtime_threads']['torch_num_threads']}, "
        f"interop={env['runtime_threads']['torch_num_interop_threads']} |"
    )
    lines.append("")

    lines.append("## Inputs and Provenance")
    lines.append("")
    lines.append("| Item | Path | SHA-256 | Size / rows |")
    lines.append("|---|---|---|---|")
    lines.append(
        f"| Checkpoint | `{ckpt['path']}` | `{ckpt['sha256']}` | {ckpt['bytes']} bytes |"
    )
    lines.append(
        f"| Validation CSV | `{val['path']}` | `{val['sha256']}` | {val['rows']} rows, partition=`{val['partition']}` |"
    )
    lines.append(f"| Image root | `{final_summary['data_root']}` | n/a | validation images only |")
    lines.append(
        f"| Recorded run_summary.json | `{comparisons['run_summary_json']['path']}` | "
        f"`{comparisons['run_summary_json']['sha256']}` | epoch {comparisons['run_summary_json']['best_epoch_recorded']} |"
    )
    lines.append(
        f"| Recorded validation_metrics.csv | `{comparisons['validation_metrics_csv_epoch_39']['path']}` | "
        f"`{comparisons['validation_metrics_csv_epoch_39']['sha256']}` | epoch {EXPECTED_RECORDED_EPOCH} row |"
    )
    lines.append(
        f"| Recorded validation_per_class_metrics.csv | "
        f"`{comparisons['validation_per_class_metrics_csv_epoch_39']['path']}` | "
        f"`{comparisons['validation_per_class_metrics_csv_epoch_39']['sha256']}` | "
        f"epoch {EXPECTED_RECORDED_EPOCH} rows |"
    )
    lines.append("")
    lines.append(
        f"Recorded label status: `{val['label_status']}`. Validation class counts: "
        + ", ".join(f"{name}={val['class_counts'][name]}" for name in CLASS_NAMES)
        + "."
    )
    lines.append("")

    lines.append("## Checkpoint and Architecture Verification (before inference)")
    lines.append("")
    lines.append(
        "- Checkpoint SHA-256 matched both `run_summary.json` and `SHA256SUMS.txt`; "
        "validation CSV SHA-256 matched the authoritative split hash and recorded provenance."
    )
    lines.append(
        "- Loaded with `torch.load(..., map_location='cpu', weights_only=True)` plus explicit "
        "NumPy safe-global registration (actual NumPy `_reconstruct` plus compatibility aliases); "
        "the unsafe full-pickle loading mode was never used. Safe globals were cleared after load."
    )
    lines.append(
        f"- Architecture: `{meta['checkpoint_architecture']}`; num_classes: `{meta['checkpoint_num_classes']}`; "
        f"class_names: `{meta['checkpoint_class_names']}`; checkpoint epoch: `{meta['checkpoint_epoch']}`; "
        f"best_epoch: `{meta['checkpoint_best_epoch']}`."
    )
    lines.append(
        f"- Model constructed via `{meta['model_factory']}` using `torchvision.models.efficientnet_b3(weights=None)`-based "
        f"untrained initialization (`selection=none`, allowed only for replay) and exact classifier "
        f"`{meta['model_classifier_structure']}`."
    )
    lines.append(
        f"- Classifier tensor shapes in checkpoint: weight `{meta['classifier_weight_shape']}`, "
        f"bias `{meta['classifier_bias_shape']}`."
    )
    lines.append(
        f"- Model parameters (`sum(p.numel() for p in model.parameters())`): "
        f"**{meta['parameter_count']:,}** (expected {meta['expected_parameter_count']:,}). "
        f"Buffers add {meta['buffer_element_count']:,} elements, giving "
        f"**{meta['state_dict_total_numel']:,}** total state-dict elements, which matches the "
        f"previously recorded metadata figure of {meta['expected_state_dict_total_numel']:,}."
    )
    lines.append(
        f"- `load_state_dict(checkpoint['model_state_dict'], strict=True)` succeeded with no missing/unexpected "
        f"keys across all {meta['checkpoint_state_dict_tensor_count']} state-dict tensors; loaded weights were "
        f"verified bitwise equal to checkpoint tensors. All floating parameters/buffers are float32."
    )
    lines.append("")

    lines.append("## Preprocessing and Evaluation Settings")
    lines.append("")
    lines.append(
        "- Reused `proposal_five_class.data.build_validation_transform`, `FiveClassImageDataset`, and `load_split_csv`."
    )
    lines.append(
        "- RGB conversion with EXIF transpose; resize short side to 320 with bicubic interpolation and antialias; "
        "center crop to 300x300; ToTensor; ImageNet normalization mean=(0.485,0.456,0.406), "
        "std=(0.229,0.224,0.225). No stochastic validation augmentation."
    )
    lines.append(
        "- Model in `eval()` mode; `torch.no_grad()`; CPU float32; autocast explicitly disabled; "
        "inputs cast to float32; logits/loss/probabilities checked finite for every batch."
    )
    lines.append(
        f"- Loss: `CrossEntropyLoss(label_smoothing=0.1)`; batch size {settings['batch_size']}; "
        f"shuffle=False; num_workers={settings['num_workers']}; {settings['samples']} samples."
    )
    lines.append("")

    lines.append("## Metric Definitions")
    lines.append("")
    for key, value in final_summary["metric_definitions"].items():
        lines.append(f"- **{key}:** {value}")
    lines.append("")
    lines.append(
        f"**Multiclass Brier score** = {reproduced['multiclass_brier_definition']}. "
        f"Reproduced value: **{f12(reproduced['multiclass_brier_score'])}**."
    )
    lines.append("")
    lines.append(
        f"**Expected Calibration Error (ECE)**: {reproduced['ece_bin_assignment']}. "
        f"Reproduced value: **{f12(reproduced['expected_calibration_error'])}** with "
        f"{reproduced['ece_num_bins']} bins. Full bin counts/confidences/accuracies are saved in "
        f"`calibration_bins.csv`."
    )
    lines.append("")

    lines.append("## Reproduced Validation Results")
    lines.append("")
    lines.append("| Metric | Reproduced |")
    lines.append("|---|---:|")
    for field in AGGREGATE_FIELDS:
        lines.append(f"| {field} | {f12(reproduced[field])} |")
    lines.append(f"| macro_one_vs_rest_roc_auc | {f12(reproduced['macro_roc_auc_one_vs_rest'])} |")
    lines.append(
        f"| macro_one_vs_rest_average_precision | {f12(reproduced['macro_average_precision_one_vs_rest'])} |"
    )
    lines.append(f"| multiclass_brier_score | {f12(reproduced['multiclass_brier_score'])} |")
    lines.append(f"| expected_calibration_error | {f12(reproduced['expected_calibration_error'])} |")
    lines.append(f"| support | {reproduced['support']} |")
    lines.append("")
    lines.append("| Class | Support | Precision | Recall | F1 | ROC-AUC (OvR) | Average Precision (OvR) |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for name in CLASS_NAMES:
        pc = reproduced["per_class"][name]
        lines.append(
            f"| {name} | {pc['support']} | {f12(pc['precision'])} | {f12(pc['recall'])} | "
            f"{f12(pc['f1'])} | {f12(pc['roc_auc'])} | {f12(pc['average_precision'])} |"
        )
    lines.append("")
    lines.append("### Confusion Matrix (rows=true, columns=predicted)")
    lines.append("")
    lines.append("| True \\ Predicted | " + " | ".join(CLASS_NAMES) + " |")
    lines.append("|---|" + "---:|" * NUM_CLASSES)
    for i, name in enumerate(CLASS_NAMES):
        row_vals = " | ".join(str(reproduced["confusion_matrix"][i][j]) for j in range(NUM_CLASSES))
        lines.append(f"| {name} | {row_vals} |")
    lines.append("")

    lines.append("## Comparison Against Recorded Epoch-39 Artifacts")
    lines.append("")
    lines.append(
        "Threshold rule: investigate any accuracy, balanced accuracy, macro precision, macro recall, "
        "or macro F1 difference over 0.5 percentage points (absolute difference > 0.005)."
    )
    lines.append("")
    lines.append("### Aggregate Metrics")
    lines.append("")
    lines.append(
        "| Metric | Recorded (run_summary) | Recorded (validation_metrics.csv) | Reproduced | "
        "Diff vs summary | Diff pp vs summary | Diff vs CSV | Diff pp vs CSV | Exceeds 0.5 pp? |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for field in AGGREGATE_FIELDS:
        s = comparisons["run_summary_json"]["aggregate"][field]
        c = comparisons["validation_metrics_csv_epoch_39"]["aggregate"][field]
        flags = []
        if s["exceeds_0.5_percentage_points"]:
            flags.append("summary")
        if c["exceeds_0.5_percentage_points"]:
            flags.append("csv")
        flag_text = ", ".join(flags) if flags else "no"
        lines.append(
            f"| {field} | {f12(s['recorded'])} | {f12(c['recorded'])} | {f12(s['reproduced'])} | "
            f"{f12(s['difference_reproduced_minus_recorded'])} | {fpp(s['difference_percentage_points'])} | "
            f"{f12(c['difference_reproduced_minus_recorded'])} | {fpp(c['difference_percentage_points'])} | {flag_text} |"
        )
    bvf = comparisons["run_summary_json"]["best_val_macro_f1"]
    lines.append("")
    lines.append(
        f"Top-level `run_summary.json` `best_val_macro_f1 = {f12(bvf['recorded'])}` vs reproduced "
        f"`macro_f1 = {f12(bvf['reproduced'])}`; difference = "
        f"{f12(bvf['difference_reproduced_minus_recorded'])} ({fpp(bvf['difference_percentage_points'])} pp)."
    )
    lines.append("")
    lines.append("### Per-Class Metrics")
    lines.append("")
    lines.append(
        "| Class | Metric | Recorded (run_summary) | Recorded (CSV) | Reproduced | Diff vs summary | "
        "Diff pp vs summary | Diff vs CSV | Diff pp vs CSV | Exceeds 0.5 pp? |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for name in CLASS_NAMES:
        for field in PER_CLASS_FIELDS:
            s = comparisons["run_summary_json"]["per_class"][name][field]
            c = comparisons["validation_per_class_metrics_csv_epoch_39"]["per_class"][name][field]
            flags = []
            if s["exceeds_0.5_percentage_points"]:
                flags.append("summary")
            if c["exceeds_0.5_percentage_points"]:
                flags.append("csv")
            flag_text = ", ".join(flags) if flags else "no"
            lines.append(
                f"| {name} | {field} | {f12(s['recorded'])} | {f12(c['recorded'])} | {f12(s['reproduced'])} | "
                f"{f12(s['difference_reproduced_minus_recorded'])} | {fpp(s['difference_percentage_points'])} | "
                f"{f12(c['difference_reproduced_minus_recorded'])} | {fpp(c['difference_percentage_points'])} | {flag_text} |"
            )
    lines.append("")
    lines.append("| Class | Recorded support (summary) | Recorded support (CSV) | Reproduced support | Diff vs summary | Diff vs CSV |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for name in CLASS_NAMES:
        s = comparisons["run_summary_json"]["per_class"][name]["support"]
        c = comparisons["validation_per_class_metrics_csv_epoch_39"]["per_class"][name]["support"]
        lines.append(
            f"| {name} | {s['recorded']} | {c['recorded']} | {s['reproduced']} | "
            f"{s['difference_reproduced_minus_recorded']} | {c['difference_reproduced_minus_recorded']} |"
        )
    lines.append("")
    consistency = comparisons["recorded_sources_internal_consistency"]
    if consistency["all_zero"]:
        lines.append(
            "Recorded sources were internally consistent: all aggregate and per-class values in "
            "`run_summary.json` matched the corresponding epoch-39 CSV rows with zero difference."
        )
    else:
        lines.append(
            "WARNING: recorded sources were not internally identical; see `comparisons.recorded_sources_internal_consistency` "
            "in `reproduction_summary.json` for every difference."
        )
    lines.append("")
    cm_comp = comparisons["run_summary_json"]["confusion_matrix"]
    if cm_comp["identical"]:
        lines.append(
            "Confusion matrix comparison: reproduced matrix is **identical** to the recorded "
            "`run_summary.json` epoch-39 confusion matrix (0 differing cells, total absolute cell difference 0)."
        )
    else:
        lines.append(
            f"Confusion matrix comparison: **{cm_comp['differing_cell_count']} cells differ**, total absolute "
            f"cell difference {cm_comp['total_absolute_cell_difference']}. Differing cells:"
        )
        lines.append("")
        lines.append("| True | Predicted | Recorded | Reproduced | Diff |")
        lines.append("|---|---|---:|---:|---:|")
        for cell in cm_comp["differing_cells"]:
            lines.append(
                f"| {cell['true_class']} | {cell['predicted_class']} | {cell['recorded']} | "
                f"{cell['reproduced']} | {cell['difference']} |"
            )
    lines.append("")
    threshold_check = comparisons["threshold_check"]
    if threshold_check["requires_investigation"]:
        lines.append("### Threshold Investigation Required")
        lines.append("")
        lines.append(
            "The following aggregate differences exceeded 0.5 percentage points and require investigation:"
        )
        for item in threshold_check["aggregate_differences_over_threshold"]:
            lines.append(
                f"- `{item['source']}` `{item['metric']}`: {item['difference_percentage_points']:+.8f} pp "
                f"(absolute {item['absolute_difference_percentage_points']:.8f} pp)."
            )
    else:
        lines.append(
            "**Threshold outcome:** No aggregate accuracy, balanced accuracy, macro precision, macro recall, "
            "or macro F1 difference exceeded 0.5 percentage points against either recorded source; "
            f"the maximum absolute difference among these metrics was "
            f"{status['max_absolute_difference_pp_across_threshold_metrics']:.8f} percentage points. "
            "No >0.5 pp discrepancy investigation was triggered."
        )
    per_class_flags = threshold_check["per_class_differences_over_threshold_informational"]
    if per_class_flags:
        lines.append("")
        lines.append(
            "Informational per-class differences over 0.5 pp: "
            + "; ".join(
                f"{x['source']} {x['class']} {x['metric']} ({x['difference_percentage_points']:+.8f} pp)"
                for x in per_class_flags
            )
            + "."
        )
    lines.append("")

    lines.append("## Prediction Outputs")
    lines.append("")
    lines.append(
        f"- `validation_predictions.csv`: all **{len(predictions)}** validation samples with true label, "
        "predicted label, confidence, correctness, and all five class probabilities."
    )
    lines.append(
        f"- `misclassifications.csv`: **{len(misclassifications)}** misclassified samples "
        f"(accuracy {reproduced['accuracy']:.12f})."
    )
    lines.append(
        "- `top20_confident_misclassifications.png`: contact sheet of the 20 most confident incorrect "
        "predictions; matching metadata saved in `top20_confident_misclassifications.csv`."
    )
    lines.append("")
    lines.append("| Sample index | Validation row | True | Predicted | Confidence |")
    lines.append("|---:|---:|---|---|---:|")
    for item in top20:
        lines.append(
            f"| {item['sample_index']} | {item['row_number']} | {item['true_label']} | "
            f"{item['predicted_label']} | {float(item['confidence']):.8f} |"
        )
    lines.append("")
    lines.append("### Output Files")
    lines.append("")
    for key, value in output_files.items():
        lines.append(f"- **{key}:** `{value}`")
    lines.append("")
    lines.append("## Caveats")
    lines.append("")
    for caveat in final_summary.get("caveats", []):
        lines.append(f"- {caveat}")
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    main()
