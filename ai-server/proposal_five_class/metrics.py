"""Validation metrics including macro-F1, balanced accuracy and per-class scores."""
from __future__ import annotations

from typing import Any, Sequence

import numpy as np
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    confusion_matrix,
    precision_recall_fscore_support,
)

from .config import CLASS_NAMES


def compute_classification_metrics(
    y_true: Sequence[int],
    y_pred: Sequence[int],
    class_names: Sequence[str] = CLASS_NAMES,
) -> dict[str, Any]:
    true_array = np.asarray(y_true, dtype=np.int64)
    pred_array = np.asarray(y_pred, dtype=np.int64)
    if true_array.size == 0 or pred_array.size == 0:
        raise ValueError("Cannot compute classification metrics for empty predictions.")
    if true_array.shape != pred_array.shape:
        raise ValueError("y_true and y_pred must have the same shape.")
    labels = list(range(len(class_names)))
    if np.any((true_array < 0) | (true_array >= len(class_names))):
        raise ValueError("y_true contains label index outside the five-class range.")
    if np.any((pred_array < 0) | (pred_array >= len(class_names))):
        raise ValueError("y_pred contains label index outside the five-class range.")

    accuracy = float(accuracy_score(true_array, pred_array))
    balanced_accuracy = float(balanced_accuracy_score(true_array, pred_array))
    macro_p, macro_r, macro_f1, _ = precision_recall_fscore_support(
        true_array,
        pred_array,
        labels=labels,
        average="macro",
        zero_division=0,
    )
    per_p, per_r, per_f1, support = precision_recall_fscore_support(
        true_array,
        pred_array,
        labels=labels,
        average=None,
        zero_division=0,
    )
    per_class: dict[str, dict[str, Any]] = {}
    for index, name in enumerate(class_names):
        per_class[name] = {
            "precision": float(per_p[index]),
            "recall": float(per_r[index]),
            "f1": float(per_f1[index]),
            "support": int(support[index]),
        }
    matrix = confusion_matrix(true_array, pred_array, labels=labels)
    return {
        "accuracy": accuracy,
        "balanced_accuracy": balanced_accuracy,
        "macro_precision": float(macro_p),
        "macro_recall": float(macro_r),
        "macro_f1": float(macro_f1),
        "per_class": per_class,
        "confusion_matrix": matrix.astype(int).tolist(),
        "support": int(true_array.size),
    }
