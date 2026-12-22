"""
Hybrid Frozen ConvNeXt + Conjunctival Color Classifier for CP-AnemiC (Colab T4 / CPU).
Avoids 28M-parameter overfitting on 243 training images by combining PCA-compressed frozen
ConvNeXt embeddings with explicit full-image and center-50%-crop RGB/CIELAB/HSV/erythema
color descriptors in a leak-free CV-tuned LogisticRegression pipeline with validation threshold tuning.
Keeps clinical_approved=False until external clinical validation passes.
"""
import argparse
import hashlib
import json
import random
from pathlib import Path

import cv2
import joblib
import numpy as np
import timm
import timm.data
import torch
from PIL import Image, ImageOps
from sklearn.compose import ColumnTransformer
from sklearn.decomposition import PCA
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
    roc_auc_score,
)
from sklearn.model_selection import GridSearchCV, StratifiedKFold, train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from torchvision import transforms

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_ARCHS = ("convnext_tiny", "efficientnet_b2", "tf_efficientnetv2_s")


def seed_everything(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def checked_path(raw_root: Path, relative: str, expected_sha256: str) -> Path:
    resolved_root = raw_root.resolve()
    target = (resolved_root / relative).resolve()
    if not target.is_relative_to(resolved_root) or not target.is_file() or not expected_sha256:
        raise ValueError(f"Unsafe or missing source image path: {relative}")
    if hashlib.sha256(target.read_bytes()).hexdigest() != expected_sha256:
        raise ValueError(f"Source image SHA-256 mismatch: {relative}")
    return target


def exploratory_split(rows: list[dict], seed: int = 42) -> dict[str, list[dict]]:
    """Matches train_medical_pilots.py 70/15/15 stratified split on cleaned unique pixels."""
    if len({r["pixel_sha256"] for r in rows}) != len(rows):
        raise ValueError("Exact pixel duplicates must be resolved before splitting")
    ids = list(range(len(rows)))
    train_ids, rest_ids = train_test_split(
        ids, test_size=0.3, stratify=[r["label"] for r in rows], random_state=seed
    )
    val_ids, test_ids = train_test_split(
        rest_ids, test_size=0.5, stratify=[rows[i]["label"] for i in rest_ids], random_state=seed
    )
    splits = {
        "train": [rows[i] for i in train_ids],
        "val": [rows[i] for i in val_ids],
        "test": [rows[i] for i in test_ids],
    }
    pixel_sets = [set(r["pixel_sha256"] for r in splits[s]) for s in ("train", "val", "test")]
    if any(pixel_sets[i] & pixel_sets[j] for i in range(3) for j in range(i + 1, 3)):
        raise ValueError("Pixel leakage across splits")
    return splits


def _channel_stats(arr: np.ndarray) -> list[float]:
    flat = arr.reshape(-1, arr.shape[-1])
    stats: list[float] = []
    stats.extend(flat.mean(axis=0).tolist())
    stats.extend(flat.std(axis=0).tolist())
    stats.extend(np.percentile(flat, [25, 50, 75], axis=0).reshape(-1).tolist())
    return stats


def _region_color_features(rgb_u8: np.ndarray) -> list[float]:
    rgb_f = rgb_u8.astype(np.float32) / 255.0
    lab_f = cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2LAB).astype(np.float32) / 255.0
    hsv_f = cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2HSV).astype(np.float32) / 255.0
    # Red-Green erythema ratio: log((R + eps) / (G + eps))
    eps = 1e-4
    erythema = np.log((rgb_f[..., 0] + eps) / (rgb_f[..., 1] + eps))[..., np.newaxis]

    feats: list[float] = []
    feats.extend(_channel_stats(rgb_f))
    feats.extend(_channel_stats(lab_f))
    feats.extend(_channel_stats(hsv_f))
    feats.extend(_channel_stats(erythema))
    return feats


def extract_conjunctival_color_features(pil_rgb: Image.Image) -> np.ndarray:
    """Extracts 100 color descriptors from full image + center 50% crop."""
    rgb_u8 = np.asarray(pil_rgb.resize((224, 224), Image.Resampling.BILINEAR), dtype=np.uint8)
    h, w, _ = rgb_u8.shape
    y0, y1 = h // 4, (3 * h) // 4
    x0, x1 = w // 4, (3 * w) // 4
    center_crop = rgb_u8[y0:y1, x0:x1]
    feats = _region_color_features(rgb_u8) + _region_color_features(center_crop)
    return np.asarray(feats, dtype=np.float32)


def make_autocast(device: torch.device):
    use_amp = device.type == "cuda"
    if hasattr(torch, "amp") and hasattr(torch.amp, "autocast"):
        return lambda: torch.amp.autocast("cuda", enabled=use_amp)  # noqa: E731
    return lambda: torch.cuda.amp.autocast(enabled=use_amp)  # noqa: E731


@torch.inference_mode()
def extract_split_features(
    rows: list[dict],
    raw_root: Path,
    classes: list[str],
    backbone: torch.nn.Module,
    eval_tf,
    device: torch.device,
    batch_size: int = 32,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    autocast_fn = make_autocast(device)
    visual_chunks, color_rows, labels = [], [], []

    for offset in range(0, len(rows), batch_size):
        batch_tensors = []
        for row in rows[offset : offset + batch_size]:
            with Image.open(raw_root / row["path"]) as img:
                rgb = ImageOps.exif_transpose(img).convert("RGB")
                batch_tensors.append(eval_tf(rgb))
                color_rows.append(extract_conjunctival_color_features(rgb))
            labels.append(classes.index(row["label"]))
        batch = torch.stack(batch_tensors).to(device, non_blocking=True)
        with autocast_fn():
            emb = backbone(batch).float().cpu().numpy()
        visual_chunks.append(emb)

    visual_mat = np.concatenate(visual_chunks, axis=0).astype(np.float32)
    color_mat = np.stack(color_rows, axis=0).astype(np.float32)
    y = np.asarray(labels, dtype=np.int64)
    return visual_mat, color_mat, y


def tune_threshold_on_validation(
    val_truth: np.ndarray,
    val_probs_anemic: np.ndarray,
    anemic_index: int = 0,
) -> tuple[float, float, list[dict]]:
    non_anemic_index = 1 - anemic_index
    best_threshold = 0.5
    best_bal_acc = -1.0
    sweep = []
    for threshold in np.linspace(0.15, 0.85, 71):
        t = float(round(threshold, 4))
        preds = np.where(val_probs_anemic >= t, anemic_index, non_anemic_index)
        bal = float(balanced_accuracy_score(val_truth, preds))
        sweep.append({"threshold": t, "val_balanced_accuracy": bal})
        if bal > best_bal_acc or (abs(bal - best_bal_acc) < 1e-12 and abs(t - 0.5) < abs(best_threshold - 0.5)):
            best_bal_acc = bal
            best_threshold = t
    return best_threshold, best_bal_acc, sweep


def compute_binary_metrics(
    truth: np.ndarray,
    probs_anemic: np.ndarray,
    threshold: float,
    classes: list[str],
) -> dict:
    preds = np.where(probs_anemic >= threshold, 0, 1)  # 0 = Anemic, 1 = Non-anemic
    cm = confusion_matrix(truth, preds, labels=[0, 1]).tolist()
    tp, fn = cm[0][0], cm[0][1]
    fp, tn = cm[1][0], cm[1][1]
    sensitivity = tp / max(tp + fn, 1)
    specificity = tn / max(tn + fp, 1)
    bal_acc = float(balanced_accuracy_score(truth, preds))
    ord_acc = float(accuracy_score(truth, preds))
    anemic_f1 = float(f1_score(truth, preds, pos_label=0, zero_division=0))
    macro_f1 = float(f1_score(truth, preds, average="macro", zero_division=0))
    binary_truth = (truth == 0).astype(np.int64)
    roc_auc = float(roc_auc_score(binary_truth, probs_anemic))
    report = classification_report(
        truth, preds, labels=[0, 1], target_names=classes, output_dict=True, zero_division=0
    )
    per_class = {
        cls: {
            "precision": float(report[cls]["precision"]),
            "recall": float(report[cls]["recall"]),
            "f1_score": float(report[cls]["f1-score"]),
            "support": int(report[cls]["support"]),
        }
        for cls in classes
    }
    return {
        "threshold": threshold,
        "balanced_accuracy": bal_acc,
        "ordinary_accuracy": ord_acc,
        "sensitivity_anemic_recall": float(sensitivity),
        "specificity": float(specificity),
        "anemic_f1": anemic_f1,
        "macro_f1": macro_f1,
        "roc_auc": roc_auc,
        "confusion_matrix": cm,
        "per_class": per_class,
        "classification_report": report,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Hybrid frozen ConvNeXt + conjunctival color classifier for CP-AnemiC")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=ROOT / "datasets/kaggle/cp_anemic_v1/cleaned/manifest.json",
    )
    parser.add_argument("--arch", choices=SUPPORTED_ARCHS, default="convnext_tiny")
    parser.add_argument("--img-size", type=int, default=288)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--pca-components", type=int, default=32)
    parser.add_argument("--cv-folds", type=int, default=5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=ROOT / "models/research/anemia-hybrid-v1")
    args = parser.parse_args()

    if (args.output / "model.joblib").exists():
        raise ValueError(f"Output directory {args.output} already contains model.joblib; choose a new --output path")

    seed_everything(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    gpu_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "CPU"
    print(f"Device: {device} ({gpu_name}) | Backbone: {args.arch} (frozen) | PCA: {args.pca_components}", flush=True)

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if manifest.get("clinical_ready") is not False:
        raise ValueError("Explicit research-only cleaned manifest required")

    rows = manifest["records"]
    raw_root = args.manifest.parents[1] / "raw"
    for row in rows:
        checked_path(raw_root, row["path"], row["sha256"])

    classes = sorted({r["label"] for r in rows})
    if classes != ["Anemic", "Non-anemic"]:
        raise ValueError(f"Expected binary classes ['Anemic', 'Non-anemic'], got {classes}")

    splits = exploratory_split(rows, seed=args.seed)
    print(
        f"Verified deduplicated splits: train={len(splits['train'])}, "
        f"val={len(splits['val'])}, test={len(splits['test'])}",
        flush=True,
    )

    backbone = timm.create_model(args.arch, pretrained=True, num_classes=0)
    data_cfg = timm.data.resolve_model_data_config(backbone)
    mean, std = tuple(data_cfg["mean"]), tuple(data_cfg["std"])
    backbone = backbone.to(device).eval()

    eval_resize = int(round(args.img_size / 0.875))
    eval_tf = transforms.Compose([
        transforms.Resize(eval_resize),
        transforms.CenterCrop(args.img_size),
        transforms.ToTensor(),
        transforms.Normalize(mean=mean, std=std),
    ])

    print("Extracting frozen visual embeddings + conjunctival color descriptors (full + center 50%)...", flush=True)
    vis_train, col_train, y_train = extract_split_features(
        splits["train"], raw_root, classes, backbone, eval_tf, device, args.batch_size
    )
    vis_val, col_val, y_val = extract_split_features(
        splits["val"], raw_root, classes, backbone, eval_tf, device, args.batch_size
    )
    vis_test, col_test, y_test = extract_split_features(
        splits["test"], raw_root, classes, backbone, eval_tf, device, args.batch_size
    )

    visual_dim = int(vis_train.shape[1])
    color_dim = int(col_train.shape[1])
    X_train = np.concatenate([vis_train, col_train], axis=1)
    X_val = np.concatenate([vis_val, col_val], axis=1)
    X_test = np.concatenate([vis_test, col_test], axis=1)

    # Cap PCA components safely for stratified 5-fold CV training fold size
    min_fold_train = int(len(y_train) * (args.cv_folds - 1) / args.cv_folds)
    n_pca = max(2, min(args.pca_components, min_fold_train - 1, visual_dim))
    print(f"Feature dims: visual={visual_dim} -> PCA({n_pca}) + color={color_dim} (total={n_pca + color_dim})", flush=True)

    visual_slice = slice(0, visual_dim)
    color_slice = slice(visual_dim, visual_dim + color_dim)

    preprocessor = ColumnTransformer(
        transformers=[
            (
                "visual",
                Pipeline([
                    ("scaler", StandardScaler()),
                    ("pca", PCA(n_components=n_pca, random_state=args.seed)),
                ]),
                visual_slice,
            ),
            ("color", StandardScaler(), color_slice),
        ]
    )
    pipeline = Pipeline([
        ("prep", preprocessor),
        ("clf", LogisticRegression(class_weight="balanced", max_iter=2000, random_state=args.seed)),
    ])

    cv = StratifiedKFold(n_splits=args.cv_folds, shuffle=True, random_state=args.seed)
    c_grid = [0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0, 5.0, 10.0]
    search = GridSearchCV(
        estimator=pipeline,
        param_grid={"clf__C": c_grid},
        scoring="balanced_accuracy",
        cv=cv,
        refit=True,
        n_jobs=-1,
    )
    search.fit(X_train, y_train)
    best_pipeline = search.best_estimator_
    best_c = float(search.best_params_["clf__C"])
    cv_best_score = float(search.best_score_)
    print(f"5-fold CV selected C={best_c} | CV balanced acc={cv_best_score * 100:.2f}%", flush=True)

    # Sweep probability threshold strictly on the validation split
    val_probs_anemic = best_pipeline.predict_proba(X_val)[:, 0]
    best_threshold, val_bal_tuned, _ = tune_threshold_on_validation(y_val, val_probs_anemic, anemic_index=0)
    val_metrics_default = compute_binary_metrics(y_val, val_probs_anemic, 0.5, classes)
    val_metrics_tuned = compute_binary_metrics(y_val, val_probs_anemic, best_threshold, classes)
    print(
        f"Validation threshold tuning: default(0.50)={val_metrics_default['balanced_accuracy'] * 100:.2f}% -> "
        f"tuned({best_threshold:.2f})={val_bal_tuned * 100:.2f}%",
        flush=True,
    )

    # Evaluate on held-out 53-image test split
    test_probs_anemic = best_pipeline.predict_proba(X_test)[:, 0]
    test_default = compute_binary_metrics(y_test, test_probs_anemic, 0.5, classes)
    test_tuned = compute_binary_metrics(y_test, test_probs_anemic, best_threshold, classes)

    cm = test_tuned["confusion_matrix"]
    print("\n" + "=" * 76)
    print(
        f"HELD-OUT ANEMIA HYBRID TEST (threshold={best_threshold:.2f}) | "
        f"Balanced Acc: {test_tuned['balanced_accuracy'] * 100:.2f}% | "
        f"Sensitivity: {test_tuned['sensitivity_anemic_recall'] * 100:.2f}% | "
        f"Specificity: {test_tuned['specificity'] * 100:.2f}%"
    )
    print("=" * 76)
    print(
        f"  Default (0.50) Balanced Acc: {test_default['balanced_accuracy'] * 100:.2f}% | "
        f"Anemic F1: {test_tuned['anemic_f1'] * 100:.2f}% | "
        f"Macro F1: {test_tuned['macro_f1'] * 100:.2f}% | "
        f"ROC-AUC: {test_tuned['roc_auc']:.4f}"
    )
    print("  2x2 Confusion Matrix (rows = actual, cols = predicted [Anemic, Non-anemic]):")
    print(f"    Actual Anemic     (n={cm[0][0] + cm[0][1]:2d}) -> [TP={cm[0][0]:2d}, FN={cm[0][1]:2d}]")
    print(f"    Actual Non-anemic (n={cm[1][0] + cm[1][1]:2d}) -> [FP={cm[1][0]:2d}, TN={cm[1][1]:2d}]")
    print("=" * 76 + "\n", flush=True)

    args.output.mkdir(parents=True, exist_ok=True)
    model_path = args.output / "model.joblib"
    bundle = {
        "pipeline": best_pipeline,
        "threshold": best_threshold,
        "classes": classes,
        "arch": args.arch,
        "img_size": args.img_size,
        "visual_dim": visual_dim,
        "color_dim": color_dim,
        "pca_components": n_pca,
        "normalization": {"mean": list(mean), "std": list(std)},
    }
    joblib.dump(bundle, model_path)

    cv_results = [
        {"C": float(c_val), "cv_balanced_accuracy": float(score)}
        for c_val, score in zip(search.cv_results_["param_clf__C"], search.cv_results_["mean_test_score"])
    ]

    card = {
        "model": args.output.name,
        "task": "anemia_conjunctiva",
        "architecture": f"Frozen-{args.arch}+PCA({n_pca})+ConjunctivalColor100+LogReg",
        "visual_backbone": args.arch,
        "visual_dim": visual_dim,
        "pca_components": n_pca,
        "color_dim": color_dim,
        "img_size": args.img_size,
        "classes": classes,
        "seed": args.seed,
        "device_extracted_on": gpu_name,
        "split_identity": "image_level_not_patient",
        "split_counts": {s: len(v) for s, v in splits.items()},
        "cv_folds": args.cv_folds,
        "selected_C": best_c,
        "cv_best_balanced_accuracy": cv_best_score,
        "cv_grid_results": cv_results,
        "selected_threshold": best_threshold,
        "validation_default_balanced_accuracy": val_metrics_default["balanced_accuracy"],
        "validation_balanced_accuracy": val_metrics_tuned["balanced_accuracy"],
        "validation_confusion_matrix": val_metrics_tuned["confusion_matrix"],
        "test_evaluated": True,
        "external_test": False,
        "patient_identity_verified": False,
        "clinical_ground_truth_reviewed": False,
        "clinical_approved": False,
        "commercial_release_allowed": False,
        "release_status": "exploratory_research_only",
        "test_balanced_accuracy": test_tuned["balanced_accuracy"],
        "test_ordinary_accuracy": test_tuned["ordinary_accuracy"],
        "test_sensitivity_anemic_recall": test_tuned["sensitivity_anemic_recall"],
        "test_specificity": test_tuned["specificity"],
        "test_anemic_f1": test_tuned["anemic_f1"],
        "test_macro_f1": test_tuned["macro_f1"],
        "test_roc_auc": test_tuned["roc_auc"],
        "test_per_class": test_tuned["per_class"],
        "test_confusion_matrix": test_tuned["confusion_matrix"],
        "test_report": test_tuned["classification_report"],
        "test_default_threshold_metrics": {
            "threshold": 0.5,
            "balanced_accuracy": test_default["balanced_accuracy"],
            "sensitivity_anemic_recall": test_default["sensitivity_anemic_recall"],
            "specificity": test_default["specificity"],
            "anemic_f1": test_default["anemic_f1"],
            "confusion_matrix": test_default["confusion_matrix"],
        },
        "color_features_spec": (
            "Mean, std, p25, p50, p75 of RGB, CIELAB (L*, a*, b*), HSV, and Red-Green erythema ratio "
            "log((R+1e-4)/(G+1e-4)) computed on both full 224x224 frame and center 50% crop (100 features)."
        ),
        "checkpoint_sha256": hashlib.sha256(model_path.read_bytes()).hexdigest(),
        "manifest_sha256": hashlib.sha256(args.manifest.read_bytes()).hexdigest(),
        "limitations": [
            "Patient identifiers are unavailable in CP-AnemiC; split is deduplicated image-level, not patient-disjoint.",
            "Pediatric Ghana source cohort and academic-use terms do not validate adult/Pakistan or commercial deployment.",
            "Conjunctival color features remain sensitive to ambient lighting and camera white balance.",
            "Not approved for clinical patient diagnosis; clinical_approved remains False.",
        ],
    }

    card_path = args.output / "model_card.json"
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    print(f"Saved model bundle: {model_path}")
    print(f"Saved model card  : {card_path}", flush=True)


if __name__ == "__main__":
    main()
