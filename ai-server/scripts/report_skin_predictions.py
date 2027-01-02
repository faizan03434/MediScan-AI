"""Version 1. Aggregate only. Never loads a checkpoint or image."""
import argparse
import csv
import json
from pathlib import Path

import numpy as np
from sklearn.metrics import average_precision_score, confusion_matrix, roc_auc_score

CLASSES = ("Eczema", "Melanoma", "BCC", "NV", "BKL")


def wilson(k, n):
    z = 1.959963984540054
    p = k / n
    center = p + z**2 / (2*n)
    half = z * np.sqrt(p*(1-p)/n + z**2/(4*n*n))
    return [(center + sign*half)/(1 + z**2/n) for sign in (-1, 1)]


def summarize(rows):
    y = np.array([int(r["true_index"]) for r in rows])
    pred = np.array([int(r["predicted_index"]) for r in rows])
    p = np.array([[float(r["prob_" + c]) for c in CLASSES] for r in rows])
    if (not np.isfinite(p).all() or (p < 0).any() or (p > 1).any()
            or not np.allclose(p.sum(1), 1, atol=1e-5)
            or not np.array_equal(p.argmax(1), pred)
            or not np.isin(y, np.arange(len(CLASSES))).all()):
        raise ValueError("Invalid probability or label contract")
    for i, r in enumerate(rows):
        if (CLASSES[y[i]] != r["true_label"] or CLASSES[pred[i]] != r["predicted_label"]
                or not np.isclose(p[i].max(), float(r["confidence"]))):
            raise ValueError("Inconsistent prediction record")
    onehot = np.eye(len(CLASSES))[y]
    matrix = confusion_matrix(y, pred, labels=range(len(CLASSES)))
    n = len(y)
    support = matrix.sum(1)
    if min(support) == 0:
        raise ValueError("All five classes required")
    confidence = p.max(1)
    bins = np.minimum((confidence * 10).astype(int), 9)
    correct = pred == y
    tp = matrix.diagonal()
    precision = tp / np.maximum(1, matrix.sum(0))
    recall = tp / support
    f1 = 2*tp / (support + matrix.sum(0))
    return {
        "n": n, "accuracy": correct.mean(), "accuracy_ci": wilson(int(correct.sum()), n),
        "balanced_accuracy": recall.mean(), "macro_precision": precision.mean(),
        "macro_recall": recall.mean(), "macro_f1": f1.mean(),
        "melanoma_missed": int(support[1]-tp[1]),
        "melanoma_recall_ci": wilson(int(tp[1]), int(support[1])),
        "support": support.tolist(), "precision": precision.tolist(),
        "recall": recall.tolist(), "f1": f1.tolist(), "matrix": matrix.tolist(),
        "auc": roc_auc_score(onehot, p, average=None).tolist(),
        "ap": average_precision_score(onehot, p, average=None).tolist(),
        "mean_confidence": confidence.mean(),
        "brier_sum": np.square(p - onehot).sum(1).mean(),
        "ece10": sum(abs((correct-confidence)[bins == i].sum()) for i in range(10))/n,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    args = parser.parse_args()
    with args.predictions.open(encoding="utf-8-sig", newline="") as stream:
        result = summarize(list(csv.DictReader(stream)))
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
