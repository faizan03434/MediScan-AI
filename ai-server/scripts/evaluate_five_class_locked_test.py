"""One-shot locked-test evaluation for completed five-class skin models.

Research-only, evaluation-only script. It never trains, fine-tunes, selects a
checkpoint, tunes a threshold, or touches training/validation splits. The
locked-test CSV path and its expected SHA-256 must be supplied explicitly;
there is no test-file auto-discovery. All inference is CPU float32 in
eval/no-grad mode with deterministic settings and the frozen 300x300
ImageNet-normalized validation preprocessing (no augmentation).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
AI_SERVER_DIR = SCRIPT_DIR.parent
if str(AI_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(AI_SERVER_DIR))

import numpy as np  # noqa: E402
import torch  # noqa: E402
from torch.utils.data import DataLoader  # noqa: E402

from proposal_five_class.config import (  # noqa: E402
    CAVEATS,
    CLASS_NAMES,
    CLASS_TO_INDEX,
    DEFAULT_SEED,
    IMAGE_SIZE,
    IMAGENET_MEAN,
    IMAGENET_STD,
    NUM_CLASSES,
    RESIZE_SHORT_SIDE,
    SUPPORTED_ARCHITECTURES,
    VALIDATION_TRANSFORM_SPEC,
    get_architecture_spec,
)
from proposal_five_class.data import (  # noqa: E402
    REQUIRED_SPLIT_COLUMNS,
    SHA256_RE,
    FiveClassImageDataset,
    SplitData,
    SplitRecord,
    build_validation_transform,
    resolve_image_path,
)
from proposal_five_class.errors import (  # noqa: E402
    DatasetError,
    ProposalFiveClassError,
)
from proposal_five_class.metrics import compute_classification_metrics  # noqa: E402
from proposal_five_class.runtime import (  # noqa: E402
    collect_environment,
    seed_everything,
    seed_worker,
    sha256_file,
    utc_now,
    write_json_atomic,
)
from proposal_five_class.safe_checkpoint import (  # noqa: E402
    SAFE_LOAD_DESCRIPTION,
    load_five_class_model_from_checkpoint,
    safe_load_checkpoint_payload,
    validate_five_class_checkpoint_metadata,
    validate_five_class_checkpoint_state_dict,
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
PROBABILITY_FIELDS = [
    "sample_index",
    "row_number",
    "relative_path",
    "true_label",
    "predicted_label",
    "predicted_index",
    "confidence",
    *PROB_FIELDS,
]
PER_CLASS_FIELDS = ["class_name", "class_index", "precision", "recall", "f1", "support"]
AGGREGATE_FIELDS = [
    "accuracy",
    "balanced_accuracy",
    "macro_precision",
    "macro_recall",
    "macro_f1",
]
FORBIDDEN_SPLIT_FILENAMES = frozenset(
    {"train.csv", "validation.csv", "valid.csv", "val.csv"}
)
EXPECTED_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ARTIFACT_NAMES = (
    "predictions.csv",
    "probabilities.csv",
    "per_class_metrics.csv",
    "confusion_matrix.csv",
    "metrics.json",
    "environment.json",
)
PUBLICATION_FILES = (*ARTIFACT_NAMES, "manifest.json", "SHA256SUMS.txt")


class LockedTestEvaluationError(ProposalFiveClassError):
    """Locked-test evaluation input, safety, or integrity failure."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python scripts/evaluate_five_class_locked_test.py",
        description=(
            "Locked-test evaluation only. Requires explicit test CSV and expected "
            "SHA-256 values; never discovers test.csv and never evaluates "
            "training/validation splits. No training, threshold tuning, or "
            "checkpoint selection is performed."
        ),
    )
    parser.add_argument(
        "--architecture",
        required=True,
        choices=SUPPORTED_ARCHITECTURES,
        help="Frozen five-class architecture of the supplied checkpoint.",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        required=True,
        help="Explicit path to the completed frozen checkpoint.",
    )
    parser.add_argument(
        "--expected-checkpoint-sha256",
        "--checkpoint-sha256",
        dest="expected_checkpoint_sha256",
        required=True,
        help="Required expected SHA-256 of the checkpoint file.",
    )
    parser.add_argument(
        "--test-csv",
        type=Path,
        required=True,
        help="Explicit locked-test CSV path. Must contain only partition='test' rows.",
    )
    parser.add_argument(
        "--expected-test-csv-sha256",
        "--test-csv-sha256",
        "--expected-test-sha256",
        dest="expected_test_csv_sha256",
        required=True,
        help="Required expected SHA-256 of the locked-test CSV file.",
    )
    parser.add_argument(
        "--data-root",
        type=Path,
        required=True,
        help="Image root containing the relative paths referenced by the test CSV.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="New output directory; existing paths are refused, never overwritten.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=32,
        help="Inference batch size (default: 32).",
    )
    parser.add_argument(
        "--num-workers",
        type=int,
        default=0,
        help="DataLoader workers for deterministic CPU inference (default: 0).",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def normalize_sha256(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise LockedTestEvaluationError(f"{label} must be a 64-character SHA-256 hex string.")
    normalized = value.strip().lower()
    if not EXPECTED_SHA256_RE.fullmatch(normalized):
        raise LockedTestEvaluationError(
            f"{label} must be exactly 64 hexadecimal characters; got {value!r}."
        )
    return normalized


def _ensure_not_train_validation_path(path: Path) -> None:
    if path.name.casefold() in FORBIDDEN_SPLIT_FILENAMES:
        raise LockedTestEvaluationError(
            f"Refusing {path}: locked-test evaluation requires an explicit test CSV, "
            "not a train/validation CSV."
        )


def _hash_file(path: Path, *, label: str) -> str:
    try:
        return sha256_file(path)
    except OSError as exc:
        raise LockedTestEvaluationError(f"Cannot read {label} {path}: {exc}") from exc


def read_locked_test_split(csv_path: Path, data_root: Path) -> SplitData:
    """Strictly validate an explicit locked-test CSV with test-only partitioning.

    This intentionally does not call ``load_split_csv`` (the training split
    loader rejects the test partition by design).
    """
    path = Path(csv_path)
    _ensure_not_train_validation_path(path)
    if not path.is_file():
        raise LockedTestEvaluationError(f"Locked-test CSV not found: {path}")
    data_root = Path(data_root)
    if not data_root.is_dir():
        raise LockedTestEvaluationError(f"Data root is not an existing directory: {data_root}")

    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            header = list(reader.fieldnames or [])
            if not header:
                raise LockedTestEvaluationError(f"Locked-test CSV has no header: {path}")
            if len(set(header)) != len(header):
                raise LockedTestEvaluationError(
                    f"Locked-test CSV has duplicate column names: {path}"
                )
            missing_columns = [
                column for column in REQUIRED_SPLIT_COLUMNS if column not in header
            ]
            if missing_columns:
                raise LockedTestEvaluationError(
                    f"Locked-test CSV {path} is missing required column(s): {missing_columns}"
                )
            raw_rows: list[tuple[int, dict[str, str]]] = []
            for line_number, row in enumerate(reader, start=2):
                if None in row:
                    raise LockedTestEvaluationError(
                        f"Locked-test CSV {path} row {line_number} has extra unnamed field(s)."
                    )
                if any(value is None for value in row.values()):
                    raise LockedTestEvaluationError(
                        f"Locked-test CSV {path} row {line_number} has too few fields."
                    )
                raw_rows.append((line_number, dict(row)))
    except LockedTestEvaluationError:
        raise
    except UnicodeDecodeError as exc:
        raise LockedTestEvaluationError(
            f"Locked-test CSV is not valid UTF-8: {path}: {exc}"
        ) from exc
    except OSError as exc:
        raise LockedTestEvaluationError(f"Cannot read locked-test CSV {path}: {exc}") from exc
    if not raw_rows:
        raise LockedTestEvaluationError(f"Locked-test CSV has no data rows: {path}")

    records: list[SplitRecord] = []
    seen_relative: dict[str, int] = {}
    seen_hashes: dict[str, int] = {}
    label_statuses: set[str] = set()
    class_counter: Counter[str] = Counter()

    for line_number, row in raw_rows:
        raw_partition = row["partition"]
        partition = raw_partition.strip()
        if partition in {"train", "validation"}:
            raise LockedTestEvaluationError(
                f"Refusing {partition!r} partition row in locked-test CSV {path} at "
                f"line {line_number}; only partition='test' is accepted."
            )
        if partition != "test":
            raise LockedTestEvaluationError(
                f"Locked-test CSV {path} line {line_number}: expected partition "
                f"'test', found {raw_partition!r}."
            )
        label = row["proposed_class"]
        if label not in CLASS_TO_INDEX:
            raise LockedTestEvaluationError(
                f"Locked-test CSV {path} line {line_number}: invalid proposed_class "
                f"{label!r}; expected one of {list(CLASS_NAMES)}."
            )
        relative_path = row["relative_path"]
        if relative_path in seen_relative:
            raise LockedTestEvaluationError(
                f"Locked-test CSV {path} line {line_number}: duplicate relative_path "
                f"{relative_path!r} (previously line {seen_relative[relative_path]})."
            )
        seen_relative[relative_path] = line_number
        sha256 = row["sha256"].strip()
        if not SHA256_RE.fullmatch(sha256):
            raise LockedTestEvaluationError(
                f"Locked-test CSV {path} line {line_number}: sha256 must be 64 "
                f"lowercase hex characters, got {row['sha256']!r}."
            )
        if sha256 in seen_hashes:
            raise LockedTestEvaluationError(
                f"Locked-test CSV {path} line {line_number}: duplicate sha256 {sha256} "
                f"(previously line {seen_hashes[sha256]})."
            )
        seen_hashes[sha256] = line_number
        label_status = row["label_status"].strip()
        if not label_status:
            raise LockedTestEvaluationError(
                f"Locked-test CSV {path} line {line_number}: blank label_status."
            )
        label_statuses.add(label_status)
        try:
            image_path = resolve_image_path(relative_path, data_root, must_exist=True)
        except DatasetError as exc:
            raise LockedTestEvaluationError(
                f"Locked-test CSV {path} line {line_number}: invalid image path: {exc}"
            ) from exc
        records.append(
            SplitRecord(
                row_number=line_number,
                relative_path=relative_path,
                label=label,
                label_index=CLASS_TO_INDEX[label],
                image_path=image_path,
                partition=partition,
                sha256=sha256,
                label_status=label_status,
            )
        )
        class_counter[label] += 1

    if len(label_statuses) != 1:
        raise LockedTestEvaluationError(
            f"Locked-test CSV {path} must have one consistent label_status; "
            f"got {sorted(label_statuses)}"
        )
    class_counts = {name: int(class_counter.get(name, 0)) for name in CLASS_NAMES}
    missing_classes = [name for name in CLASS_NAMES if class_counts[name] == 0]
    if missing_classes:
        raise LockedTestEvaluationError(
            f"Locked-test CSV {path} is missing class(es): {missing_classes}"
        )
    return SplitData(
        csv_path=path,
        partition="test",
        header=tuple(header),
        records=tuple(records),
        class_counts=class_counts,
        label_status=next(iter(label_statuses)),
    )


def load_locked_test_split(
    csv_path: Path,
    data_root: Path,
    *,
    expected_sha256: str,
) -> SplitData:
    """Validate expected SHA-256 before parsing an explicit locked-test CSV."""
    path = Path(csv_path)
    _ensure_not_train_validation_path(path)
    if not path.is_file():
        raise LockedTestEvaluationError(f"Locked-test CSV not found: {path}")
    expected = normalize_sha256(
        expected_sha256, label="expected locked-test CSV SHA-256"
    )
    actual = _hash_file(path, label="locked-test CSV")
    if actual != expected:
        raise LockedTestEvaluationError(
            f"Locked-test CSV SHA-256 mismatch: expected {expected}, got {actual}."
        )
    return read_locked_test_split(path, data_root)


def verify_locked_test_image_hashes(test_data: SplitData) -> None:
    """Recompute every locked-test image SHA-256 before inference."""
    for record in test_data.records:
        try:
            actual = sha256_file(record.image_path)
        except OSError as exc:
            raise LockedTestEvaluationError(
                f"Cannot read locked-test image {record.relative_path}: {exc}"
            ) from exc
        if actual != record.sha256:
            raise LockedTestEvaluationError(
                "Locked-test image SHA-256 mismatch for "
                f"{record.relative_path}: expected {record.sha256}, got {actual}."
            )


def _validate_checkpoint_for_evaluation(
    checkpoint: Any, *, architecture: str
) -> Any:
    try:
        spec = validate_five_class_checkpoint_metadata(
            checkpoint,
            architecture=architecture,
            require_complete_metadata=True,
        )
        validate_five_class_checkpoint_state_dict(checkpoint, spec)
        return spec
    except ProposalFiveClassError:
        raise
    except Exception as exc:
        raise LockedTestEvaluationError(
            "Malformed checkpoint metadata or state: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _validate_probability_matrix(probs: np.ndarray, *, expected_rows: int) -> np.ndarray:
    array = np.asarray(probs, dtype=np.float64)
    if array.shape != (expected_rows, NUM_CLASSES):
        raise LockedTestEvaluationError(
            f"Unexpected probability matrix shape {array.shape}; expected "
            f"({expected_rows}, {NUM_CLASSES})."
        )
    if not np.all(np.isfinite(array)):
        raise LockedTestEvaluationError("Probability matrix contains non-finite values.")
    if np.any(array < 0.0) or np.any(array > 1.0):
        raise LockedTestEvaluationError("Probability matrix contains values outside [0, 1].")
    if not np.allclose(array.sum(axis=1), 1.0, rtol=1e-5, atol=1e-5):
        raise LockedTestEvaluationError(
            "Probability matrix rows do not sum to 1 within tolerance."
        )
    return array


def _validate_metrics_consistency(
    metrics: dict[str, Any],
    *,
    y_true: list[int],
    y_pred: list[int],
    probs: np.ndarray,
) -> None:
    y_true_np = np.asarray(y_true, dtype=np.int64)
    y_pred_np = np.asarray(y_pred, dtype=np.int64)
    if probs.shape != (int(y_true_np.size), NUM_CLASSES):
        raise LockedTestEvaluationError("Probability row count does not match labels.")
    if int(y_true_np.size) != int(y_pred_np.size) or int(y_true_np.size) == 0:
        raise LockedTestEvaluationError("Prediction/label arrays are empty or mismatched.")
    if np.any((y_true_np < 0) | (y_true_np >= NUM_CLASSES)) or np.any(
        (y_pred_np < 0) | (y_pred_np >= NUM_CLASSES)
    ):
        raise LockedTestEvaluationError("Label or prediction index outside five-class range.")
    if int(metrics.get("support", -1)) != int(y_true_np.size):
        raise LockedTestEvaluationError("Metrics support does not match prediction count.")

    per_class = metrics.get("per_class")
    if not isinstance(per_class, dict) or set(per_class) != set(CLASS_NAMES):
        raise LockedTestEvaluationError("Metrics per_class does not match the five classes.")
    cm = metrics.get("confusion_matrix")
    if (
        not isinstance(cm, list)
        or len(cm) != NUM_CLASSES
        or any(not isinstance(row, list) or len(row) != NUM_CLASSES for row in cm)
    ):
        raise LockedTestEvaluationError("Confusion matrix is not 5x5.")
    cm_array = np.asarray(cm, dtype=np.int64)
    expected_cm = np.zeros((NUM_CLASSES, NUM_CLASSES), dtype=np.int64)
    for true_index, predicted_index in zip(y_true_np.tolist(), y_pred_np.tolist()):
        expected_cm[int(true_index), int(predicted_index)] += 1
    if not np.array_equal(cm_array, expected_cm):
        raise LockedTestEvaluationError("Confusion matrix is inconsistent with predictions.")
    if int(cm_array.sum()) != int(y_true_np.size):
        raise LockedTestEvaluationError("Confusion matrix total does not match support.")
    if int(np.trace(cm_array)) != int(np.sum(y_true_np == y_pred_np)):
        raise LockedTestEvaluationError("Confusion matrix diagonal does not match correct count.")
    for class_index, name in enumerate(CLASS_NAMES):
        class_support = int(np.sum(y_true_np == class_index))
        if int(per_class[name]["support"]) != class_support:
            raise LockedTestEvaluationError(
                f"Per-class support mismatch for {name}: expected {class_support}."
            )
        if int(cm_array[class_index].sum()) != class_support:
            raise LockedTestEvaluationError(
                f"Confusion-matrix row total mismatch for {name}."
            )
        for field in ("precision", "recall", "f1"):
            value = per_class[name][field]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise LockedTestEvaluationError(
                    f"Non-finite per-class metric {name}.{field}."
                )
    for field in AGGREGATE_FIELDS:
        value = metrics.get(field)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
        ):
            raise LockedTestEvaluationError(f"Non-finite aggregate metric {field}.")

    recomputed = compute_classification_metrics(
        y_true_np.tolist(), y_pred_np.tolist(), CLASS_NAMES
    )
    for field in AGGREGATE_FIELDS:
        if not math.isclose(
            float(metrics[field]), float(recomputed[field]), rel_tol=1e-12, abs_tol=1e-12
        ):
            raise LockedTestEvaluationError(
                f"Aggregate metric {field} is inconsistent with recomputation."
            )
    for name in CLASS_NAMES:
        for field in ("precision", "recall", "f1"):
            if not math.isclose(
                float(per_class[name][field]),
                float(recomputed["per_class"][name][field]),
                rel_tol=1e-12,
                abs_tol=1e-12,
            ):
                raise LockedTestEvaluationError(
                    f"Per-class metric {name}.{field} is inconsistent with recomputation."
                )


def build_prediction_rows(
    records: Sequence[SplitRecord],
    y_true: Sequence[int],
    y_pred: Sequence[int],
    probs: np.ndarray,
) -> list[dict[str, Any]]:
    expected_rows = len(records)
    if not (len(y_true) == len(y_pred) == expected_rows):
        raise LockedTestEvaluationError("Prediction/label/record counts do not match.")
    probability_matrix = _validate_probability_matrix(probs, expected_rows=expected_rows)
    rows: list[dict[str, Any]] = []
    for index, (record, true_value, predicted_value) in enumerate(
        zip(records, y_true, y_pred)
    ):
        true_index = int(record.label_index)
        predicted_index = int(predicted_value)
        if int(true_value) != true_index:
            raise LockedTestEvaluationError(
                f"Sample {index}: true label index differs from locked-test record."
            )
        if record.label != CLASS_NAMES[true_index]:
            raise LockedTestEvaluationError(
                f"Sample {index}: true label name differs from locked-test record."
            )
        probability_row = probability_matrix[index]
        if int(np.argmax(probability_row)) != predicted_index:
            raise LockedTestEvaluationError(
                f"Sample {index}: predicted index is not the probability argmax."
            )
        row: dict[str, Any] = {
            "sample_index": index,
            "row_number": int(record.row_number),
            "relative_path": record.relative_path,
            "true_label": CLASS_NAMES[true_index],
            "true_index": true_index,
            "predicted_label": CLASS_NAMES[predicted_index],
            "predicted_index": predicted_index,
            "confidence": float(probability_row[predicted_index]),
            "correct": bool(predicted_index == true_index),
        }
        for class_index, name in enumerate(CLASS_NAMES):
            row[f"prob_{name}"] = float(probability_row[class_index])
        rows.append(row)
    return rows


def _write_csv(path: Path, fieldnames: list[str], rows: Sequence[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="raise")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        handle.flush()
        os.fsync(handle.fileno())


def _verify_staged_output(directory: Path) -> None:
    """Verify all staged artifacts and manifests before publishing."""
    entries = {path.name: path for path in directory.iterdir()}
    if set(entries) != set(PUBLICATION_FILES):
        raise LockedTestEvaluationError(
            "Staged output files do not match expected artifacts: "
            f"got {sorted(entries)}, expected {sorted(PUBLICATION_FILES)}."
        )
    for name, path in entries.items():
        if path.is_symlink() or not path.is_file():
            raise LockedTestEvaluationError(
                f"Staged output entry {name!r} is not a regular file."
            )
    manifest_path = directory / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LockedTestEvaluationError(
            f"Staged manifest.json is not readable valid JSON: {exc}"
        ) from exc
    if not isinstance(manifest, dict):
        raise LockedTestEvaluationError("Staged manifest.json is not an object.")
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != set(ARTIFACT_NAMES):
        raise LockedTestEvaluationError(
            "Staged manifest.json does not list exactly the expected artifacts."
        )
    artifact_digests: dict[str, str] = {}
    for name in ARTIFACT_NAMES:
        entry = files[name]
        if not isinstance(entry, dict) or set(entry) != {"bytes", "sha256"}:
            raise LockedTestEvaluationError(
                f"Staged manifest entry for {name!r} is malformed."
            )
        artifact_path = directory / name
        actual_bytes = artifact_path.stat().st_size
        actual_sha256 = sha256_file(artifact_path)
        if (
            isinstance(entry["bytes"], bool)
            or not isinstance(entry["bytes"], int)
            or entry["bytes"] != actual_bytes
        ):
            raise LockedTestEvaluationError(
                f"Staged manifest byte size mismatch for {name!r}."
            )
        if entry["sha256"] != actual_sha256:
            raise LockedTestEvaluationError(
                f"Staged manifest SHA-256 mismatch for {name!r}."
            )
        artifact_digests[name] = actual_sha256
    try:
        sums_text = (directory / "SHA256SUMS.txt").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise LockedTestEvaluationError(
            f"Staged SHA256SUMS.txt is not readable UTF-8: {exc}"
        ) from exc
    sums: dict[str, str] = {}
    for line in sums_text.splitlines():
        if "  " not in line:
            raise LockedTestEvaluationError(
                f"Staged SHA256SUMS.txt has malformed line: {line!r}"
            )
        digest, name = line.split("  ", 1)
        if not EXPECTED_SHA256_RE.fullmatch(digest):
            raise LockedTestEvaluationError(
                f"Staged SHA256SUMS.txt has invalid digest for {name!r}."
            )
        if name in sums:
            raise LockedTestEvaluationError(
                f"Staged SHA256SUMS.txt has duplicate entry for {name!r}."
            )
        sums[name] = digest
    expected_sum_names = set(ARTIFACT_NAMES) | {"manifest.json"}
    if set(sums) != expected_sum_names:
        raise LockedTestEvaluationError(
            "Staged SHA256SUMS.txt entries do not match expected files."
        )
    for name in ARTIFACT_NAMES:
        if sums[name] != artifact_digests[name]:
            raise LockedTestEvaluationError(
                f"Staged SHA256SUMS.txt digest mismatch for {name!r}."
            )
    manifest_sha256 = sha256_file(manifest_path)
    if sums["manifest.json"] != manifest_sha256:
        raise LockedTestEvaluationError(
            "Staged SHA256SUMS.txt digest mismatch for manifest.json."
        )


def _build_metric_definitions() -> dict[str, str]:
    return {
        "accuracy": "Fraction of samples whose predicted label equals the true label.",
        "balanced_accuracy": "Unweighted mean of the five per-class recalls (sklearn).",
        "macro_precision": "Unweighted mean of five per-class precisions; zero_division=0.",
        "macro_recall": "Unweighted mean of five per-class recalls; zero_division=0.",
        "macro_f1": "Unweighted mean of five per-class F1 scores; zero_division=0.",
        "per_class": "Per-class precision, recall, F1, and support from proposal_five_class.metrics.",
        "confusion_matrix": (
            "5x5 integer matrix with rows=true class and columns=predicted class, "
            f"ordered by class_order={list(CLASS_NAMES)}."
        ),
        "prediction_rule": (
            "Fixed argmax of float32 softmax probabilities; no threshold tuning, "
            "checkpoint selection, or other test-set optimization is performed."
        ),
    }


def run_evaluation(
    args: argparse.Namespace,
    *,
    raw_argv: Sequence[str] | None = None,
) -> dict[str, Any]:
    started_utc = utc_now()
    started_perf = time.perf_counter()

    try:
        spec = get_architecture_spec(args.architecture)
    except Exception as exc:
        raise LockedTestEvaluationError(str(exc)) from exc
    batch_size = args.batch_size
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise LockedTestEvaluationError(
            f"batch_size must be a positive integer, got {batch_size!r}."
        )
    num_workers = args.num_workers
    if (
        isinstance(num_workers, bool)
        or not isinstance(num_workers, int)
        or num_workers < 0
    ):
        raise LockedTestEvaluationError(
            f"num_workers must be a non-negative integer, got {num_workers!r}."
        )

    output_dir = Path(args.output_dir).expanduser().resolve()
    if output_dir.exists():
        raise LockedTestEvaluationError(
            f"Refusing to overwrite existing output directory: {output_dir}"
        )
    checkpoint_path = Path(args.checkpoint).expanduser().resolve()
    test_csv_path = Path(args.test_csv).expanduser().resolve()
    data_root = Path(args.data_root).expanduser().resolve()
    expected_checkpoint_sha256 = normalize_sha256(
        args.expected_checkpoint_sha256, label="expected checkpoint SHA-256"
    )
    expected_test_sha256 = normalize_sha256(
        args.expected_test_csv_sha256, label="expected locked-test CSV SHA-256"
    )

    _ensure_not_train_validation_path(test_csv_path)
    if not checkpoint_path.is_file():
        raise LockedTestEvaluationError(f"Checkpoint not found: {checkpoint_path}")
    if not test_csv_path.is_file():
        raise LockedTestEvaluationError(f"Locked-test CSV not found: {test_csv_path}")
    if not data_root.is_dir():
        raise LockedTestEvaluationError(f"Data root is not an existing directory: {data_root}")

    checkpoint_sha256 = _hash_file(checkpoint_path, label="checkpoint")
    if checkpoint_sha256 != expected_checkpoint_sha256:
        raise LockedTestEvaluationError(
            "Checkpoint SHA-256 mismatch: expected "
            f"{expected_checkpoint_sha256}, got {checkpoint_sha256}."
        )
    test_csv_sha256 = _hash_file(test_csv_path, label="locked-test CSV")
    if test_csv_sha256 != expected_test_sha256:
        raise LockedTestEvaluationError(
            "Locked-test CSV SHA-256 mismatch: expected "
            f"{expected_test_sha256}, got {test_csv_sha256}."
        )

    # Safe load: weights_only=True only, temporary NumPy safe globals cleared.
    checkpoint = safe_load_checkpoint_payload(checkpoint_path, map_location="cpu")
    _validate_checkpoint_for_evaluation(
        checkpoint, architecture=args.architecture
    )
    checkpoint_label_status = checkpoint["label_status"]
    checkpoint_epoch = checkpoint["epoch"]
    checkpoint_best_epoch = checkpoint["best_epoch"]
    checkpoint_best_val_macro_f1 = checkpoint.get("best_val_macro_f1")
    checkpoint_format_version = checkpoint["format_version"]
    state_dict_tensor_count = len(checkpoint["model_state_dict"])

    test_data = read_locked_test_split(test_csv_path, data_root)
    if test_data.label_status != checkpoint_label_status:
        raise LockedTestEvaluationError(
            "Locked-test CSV label_status does not match checkpoint label_status: "
            f"{test_data.label_status!r} vs {checkpoint_label_status!r}."
        )
    verify_locked_test_image_hashes(test_data)

    seed_settings = seed_everything(DEFAULT_SEED)
    device = torch.device("cpu")
    try:
        model, spec = load_five_class_model_from_checkpoint(
            checkpoint,
            architecture=args.architecture,
            require_complete_metadata=True,
        )
    except ProposalFiveClassError:
        raise
    except Exception as exc:
        raise LockedTestEvaluationError(
            f"Malformed checkpoint model state: {type(exc).__name__}: {exc}"
        ) from exc
    model.to(device)
    model.eval()
    if model.training:
        raise LockedTestEvaluationError("Model is not in eval() mode.")
    parameter_count = int(sum(parameter.numel() for parameter in model.parameters()))
    buffer_element_count = int(sum(buffer.numel() for buffer in model.buffers()))
    del checkpoint

    environment = collect_environment(device, seed_settings)
    environment["runtime_threads"] = {
        "torch_num_threads": int(torch.get_num_threads()),
        "torch_num_interop_threads": int(torch.get_num_interop_threads()),
        "cpu_count": os.cpu_count(),
    }
    environment["device_used"] = "cpu"
    environment["cuda_available"] = bool(torch.cuda.is_available())

    transform = build_validation_transform()
    dataset = FiveClassImageDataset(test_data.records, transform)
    loader = DataLoader(
        dataset,
        batch_size=batch_size,
        shuffle=False,
        num_workers=num_workers,
        pin_memory=False,
        drop_last=False,
        worker_init_fn=seed_worker if num_workers > 0 else None,
    )

    y_true: list[int] = []
    y_pred: list[int] = []
    prob_chunks: list[np.ndarray] = []
    batch_sizes: list[int] = []
    inference_started_utc = utc_now()
    inference_started = time.perf_counter()
    with torch.no_grad():
        for batch_index, (images, labels) in enumerate(loader, start=1):
            images = images.to(device=device, dtype=torch.float32)
            labels = labels.to(device=device)
            if images.ndim != 4 or int(images.shape[0]) != int(labels.numel()):
                raise LockedTestEvaluationError(
                    f"Inference batch {batch_index}: image/label batch shape mismatch."
                )
            with torch.amp.autocast(device_type="cpu", enabled=False):
                logits = model(images)
            if logits.dtype != torch.float32:
                raise LockedTestEvaluationError(
                    f"Inference batch {batch_index}: expected float32 logits, got {logits.dtype}."
                )
            if tuple(logits.shape) != (int(images.shape[0]), NUM_CLASSES):
                raise LockedTestEvaluationError(
                    f"Inference batch {batch_index}: unexpected logits shape {tuple(logits.shape)}."
                )
            if not bool(torch.isfinite(logits.detach()).all().item()):
                raise LockedTestEvaluationError(
                    f"Inference batch {batch_index}: non-finite logits encountered."
                )
            probs_tensor = torch.softmax(logits.detach().float(), dim=1)
            if not bool(torch.isfinite(probs_tensor).all().item()):
                raise LockedTestEvaluationError(
                    f"Inference batch {batch_index}: non-finite probabilities encountered."
                )
            if not bool((probs_tensor >= 0.0).all().item()) or not bool(
                (probs_tensor <= 1.0).all().item()
            ):
                raise LockedTestEvaluationError(
                    f"Inference batch {batch_index}: probabilities outside [0, 1]."
                )
            if not torch.allclose(
                probs_tensor.sum(dim=1),
                torch.ones(int(images.shape[0]), dtype=torch.float32, device=device),
                rtol=1e-5,
                atol=1e-5,
            ):
                raise LockedTestEvaluationError(
                    f"Inference batch {batch_index}: probability rows do not sum to 1."
                )
            predictions = probs_tensor.argmax(dim=1)
            if not torch.equal(predictions, logits.detach().argmax(dim=1)):
                raise LockedTestEvaluationError(
                    f"Inference batch {batch_index}: softmax argmax differs from logits argmax."
                )
            label_values = [int(value) for value in labels.detach().cpu().tolist()]
            if any(value < 0 or value >= NUM_CLASSES for value in label_values):
                raise LockedTestEvaluationError(
                    f"Inference batch {batch_index}: label outside five-class range."
                )
            y_true.extend(label_values)
            y_pred.extend(
                int(value) for value in predictions.detach().cpu().tolist()
            )
            prob_chunks.append(
                probs_tensor.detach().cpu().numpy().astype(np.float64)
            )
            batch_sizes.append(int(labels.numel()))

    inference_seconds = time.perf_counter() - inference_started
    inference_completed_utc = utc_now()
    if model.training:
        raise LockedTestEvaluationError("Model left eval() mode during inference.")
    if len(y_true) != len(test_data.records) or len(y_pred) != len(test_data.records):
        raise LockedTestEvaluationError(
            f"Inference processed {len(y_true)} samples; expected {len(test_data.records)}."
        )
    if sum(batch_sizes) != len(test_data.records):
        raise LockedTestEvaluationError("Batch sizes do not sum to locked-test sample count.")
    if not prob_chunks:
        raise LockedTestEvaluationError("Inference produced zero probability chunks.")
    probabilities = _validate_probability_matrix(
        np.vstack(prob_chunks), expected_rows=len(test_data.records)
    )

    core_metrics = compute_classification_metrics(y_true, y_pred, CLASS_NAMES)
    _validate_metrics_consistency(
        core_metrics, y_true=y_true, y_pred=y_pred, probs=probabilities
    )
    prediction_rows = build_prediction_rows(
        test_data.records, y_true, y_pred, probabilities
    )
    probability_rows = [
        {field: row[field] for field in PROBABILITY_FIELDS}
        for row in prediction_rows
    ]
    per_class_rows = [
        {
            "class_name": name,
            "class_index": index,
            "precision": core_metrics["per_class"][name]["precision"],
            "recall": core_metrics["per_class"][name]["recall"],
            "f1": core_metrics["per_class"][name]["f1"],
            "support": core_metrics["per_class"][name]["support"],
        }
        for index, name in enumerate(CLASS_NAMES)
    ]
    confusion_rows = [
        {
            "true_label": CLASS_NAMES[true_index],
            **{
                CLASS_NAMES[predicted_index]: core_metrics["confusion_matrix"][true_index][
                    predicted_index
                ]
                for predicted_index in range(NUM_CLASSES)
            },
        }
        for true_index in range(NUM_CLASSES)
    ]
    aggregate = {field: core_metrics[field] for field in AGGREGATE_FIELDS}
    completed_utc = utc_now()
    total_seconds = time.perf_counter() - started_perf
    command = subprocess_list2cmdline(raw_argv)

    metrics_document: dict[str, Any] = {
        "schema_version": "1.0",
        "status": "completed",
        "scope": "locked_test_single_frozen_checkpoint_evaluation_only",
        "created_utc": completed_utc,
        "class_order": list(CLASS_NAMES),
        "support": core_metrics["support"],
        "aggregate": aggregate,
        **aggregate,
        "per_class": core_metrics["per_class"],
        "confusion_matrix": core_metrics["confusion_matrix"],
        "confusion_matrix_definition": (
            "Rows=true class, columns=predicted class; order=" + str(list(CLASS_NAMES))
        ),
        "metrics_source": "proposal_five_class.metrics.compute_classification_metrics",
        "metric_definitions": _build_metric_definitions(),
        "selection_policy": {
            "single_frozen_checkpoint": True,
            "checkpoint_selection_performed": False,
            "threshold_tuning_performed": False,
            "test_metrics_used_for_model_selection": False,
            "prediction_rule": "argmax_softmax_no_threshold",
        },
    }

    environment_document: dict[str, Any] = {
        **environment,
        "evaluation": {
            "script_path": str(Path(__file__).resolve()),
            "command": command,
            "working_directory": os.getcwd(),
            "started_utc": started_utc,
            "completed_utc": completed_utc,
            "inference_started_utc": inference_started_utc,
            "inference_completed_utc": inference_completed_utc,
            "total_seconds": total_seconds,
            "inference_seconds": inference_seconds,
            "device_used": "cpu",
            "cpu_only": True,
            "cuda_available": bool(torch.cuda.is_available()),
            "runtime_threads": environment["runtime_threads"],
            "inference_settings": {
                "device": "cpu",
                "eval_mode": True,
                "torch_no_grad": True,
                "autocast_disabled": True,
                "float32": True,
                "deterministic_seed": DEFAULT_SEED,
                "shuffle": False,
                "batch_size": batch_size,
                "num_workers": num_workers,
                "batches": len(batch_sizes),
                "batch_sizes": batch_sizes,
                "samples": len(test_data.records),
                "all_logits_finite": True,
                "all_probabilities_finite": True,
                "probability_rows_sum_to_one": True,
            },
        },
        "inputs": {
            "checkpoint": {
                "path": str(checkpoint_path),
                "bytes": checkpoint_path.stat().st_size,
                "sha256": checkpoint_sha256,
                "expected_sha256": expected_checkpoint_sha256,
                "sha256_matched": True,
            },
            "test_csv": {
                "path": str(test_csv_path),
                "sha256": test_csv_sha256,
                "expected_sha256": expected_test_sha256,
                "sha256_matched": True,
                "rows": len(test_data.records),
                "partition": test_data.partition,
                "class_counts": test_data.class_counts,
                "label_status": test_data.label_status,
                "image_sha256_verified": True,
                "verified_images": len(test_data.records),
                "explicit_path_supplied": True,
                "auto_discovery_used": False,
                "train_or_validation_loaded": False,
            },
            "data_root": str(data_root),
        },
        "checkpoint_validation": {
            "architecture": spec.architecture_name,
            "architecture_key": spec.key,
            "num_classes": NUM_CLASSES,
            "class_names": list(CLASS_NAMES),
            "format_version": checkpoint_format_version,
            "required_metadata_complete": True,
            "checkpoint_epoch": checkpoint_epoch,
            "checkpoint_best_epoch": checkpoint_best_epoch,
            "checkpoint_best_val_macro_f1": checkpoint_best_val_macro_f1,
            "checkpoint_label_status": checkpoint_label_status,
            "model_factory": "proposal_five_class.model.build_model",
            "strict_state_dict_load": True,
            "missing_keys": [],
            "unexpected_keys": [],
            "state_dict_tensor_count": state_dict_tensor_count,
            "parameter_count": parameter_count,
            "buffer_element_count": buffer_element_count,
            "finite_tensors_checked": True,
            "float32_checked": True,
            "loaded_weights_bitwise_equal_to_checkpoint": True,
            "safe_load": {
                "weights_only": True,
                "safe_globals": SAFE_LOAD_DESCRIPTION,
                "safe_globals_cleared_after_load": True,
            },
        },
        "preprocessing": {
            "source": (
                "proposal_five_class.data.build_validation_transform + "
                "FiveClassImageDataset (load_rgb_image)"
            ),
            "color_mode": "RGB",
            "exif_transpose": True,
            "resize_short_side": RESIZE_SHORT_SIDE,
            "resize_interpolation": "bicubic",
            "resize_antialias": True,
            "center_crop": [IMAGE_SIZE, IMAGE_SIZE],
            "tensor_layout": "NCHW",
            "imagenet_mean": list(IMAGENET_MEAN),
            "imagenet_std": list(IMAGENET_STD),
            "validation_transform_spec": list(VALIDATION_TRANSFORM_SPEC),
            "stochastic_augmentation": False,
        },
        "selection_policy": metrics_document["selection_policy"],
        "label_status": test_data.label_status,
        "caveats": list(CAVEATS),
        "provisional": True,
    }

    if output_dir.exists():
        raise LockedTestEvaluationError(
            f"Refusing to overwrite existing output directory: {output_dir}"
        )
    staging_dir: Path | None = None
    try:
        output_dir.parent.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(
            tempfile.mkdtemp(
                prefix=f".{output_dir.name}.tmp-",
                dir=str(output_dir.parent),
            )
        )
        _write_csv(
            staging_dir / "predictions.csv", PREDICTION_FIELDS, prediction_rows
        )
        _write_csv(
            staging_dir / "probabilities.csv", PROBABILITY_FIELDS, probability_rows
        )
        _write_csv(
            staging_dir / "per_class_metrics.csv", PER_CLASS_FIELDS, per_class_rows
        )
        _write_csv(
            staging_dir / "confusion_matrix.csv",
            ["true_label", *CLASS_NAMES],
            confusion_rows,
        )
        write_json_atomic(staging_dir / "metrics.json", metrics_document)
        write_json_atomic(staging_dir / "environment.json", environment_document)

        artifact_manifest: dict[str, dict[str, Any]] = {}
        for name in sorted(ARTIFACT_NAMES):
            artifact_path = staging_dir / name
            artifact_manifest[name] = {
                "bytes": artifact_path.stat().st_size,
                "sha256": sha256_file(artifact_path),
            }
        manifest_document: dict[str, Any] = {
            "schema_version": "1.0",
            "created_utc": completed_utc,
            "scope": "locked_test_single_frozen_checkpoint_evaluation_only",
            "files": artifact_manifest,
            "inputs": {
                "checkpoint": {
                    "path": str(checkpoint_path),
                    "sha256": checkpoint_sha256,
                    "expected_sha256": expected_checkpoint_sha256,
                },
                "test_csv": {
                    "path": str(test_csv_path),
                    "sha256": test_csv_sha256,
                    "expected_sha256": expected_test_sha256,
                    "rows": len(test_data.records),
                },
            },
            "note": (
                "SHA-256 hashes of all evaluation artifacts except manifest.json and "
                "SHA256SUMS.txt. SHA256SUMS.txt additionally lists manifest.json."
            ),
        }
        write_json_atomic(staging_dir / "manifest.json", manifest_document)
        sums_entries = dict(artifact_manifest)
        manifest_path = staging_dir / "manifest.json"
        sums_entries["manifest.json"] = {
            "bytes": manifest_path.stat().st_size,
            "sha256": sha256_file(manifest_path),
        }
        with (staging_dir / "SHA256SUMS.txt").open(
            "w", encoding="utf-8", newline="\n"
        ) as handle:
            for name in sorted(sums_entries):
                handle.write(f"{sums_entries[name]['sha256']}  {name}\n")
            handle.flush()
            os.fsync(handle.fileno())

        _verify_staged_output(staging_dir)

        if output_dir.exists():
            raise LockedTestEvaluationError(
                f"Refusing to overwrite existing output directory: {output_dir}"
            )
        try:
            os.rename(staging_dir, output_dir)
        except OSError as exc:
            if output_dir.exists():
                raise LockedTestEvaluationError(
                    f"Refusing to overwrite existing output directory: {output_dir}"
                ) from exc
            raise LockedTestEvaluationError(
                f"Failed to publish evaluation output directory {output_dir}: {exc}"
            ) from exc
        staging_dir = None
    finally:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)

    return {
        "status": "completed",
        "scope": "locked_test_single_frozen_checkpoint_evaluation_only",
        "architecture": spec.architecture_name,
        "architecture_key": spec.key,
        "checkpoint_sha256": checkpoint_sha256,
        "test_csv_sha256": test_csv_sha256,
        "test_samples": len(test_data.records),
        "macro_f1": aggregate["macro_f1"],
        "accuracy": aggregate["accuracy"],
        "output_dir": str(output_dir),
        "artifacts": sorted(PUBLICATION_FILES),
        "test_csv_accessed": True,
        "evaluation_performed": True,
        "test_csv_path": str(test_csv_path),
    }


def subprocess_list2cmdline(argv: Sequence[str] | None = None) -> str:
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    return subprocess.list2cmdline(
        [sys.executable, str(Path(__file__).resolve()), *effective_argv]
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    effective_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(effective_argv)
    try:
        summary = run_evaluation(args, raw_argv=effective_argv)
    except ProposalFiveClassError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
