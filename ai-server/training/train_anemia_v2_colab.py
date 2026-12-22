import argparse
import csv
import hashlib
import json
import math
import random
from pathlib import Path

import cv2
import joblib
import numpy as np
import openpyxl
import timm
import timm.data
import torch
from PIL import Image, ImageOps
from sklearn.compose import ColumnTransformer
from sklearn.decomposition import PCA
from sklearn.ensemble import HistGradientBoostingClassifier, VotingClassifier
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
from sklearn.neural_network import MLPClassifier
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from torchvision import transforms

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ARCH = "vit_base_patch14_dinov2.lvd142m"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def seed_everything(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def decoded_pixel_sha256(path: Path) -> str:
    with Image.open(path) as img:
        rgb = ImageOps.exif_transpose(img).convert("RGB")
        return hashlib.sha256(rgb.tobytes()).hexdigest()


def checked_path(raw_root: Path, relative: str, expected_sha256: str) -> Path:
    resolved_root = raw_root.resolve()
    target = (resolved_root / relative).resolve()
    if not target.is_relative_to(resolved_root) or not target.is_file() or not expected_sha256:
        raise ValueError(f"Unsafe or missing source image path: {relative}")
    if file_sha256(target) != expected_sha256:
        raise ValueError(f"Source image SHA-256 mismatch: {relative}")
    return target


def exploratory_split(rows: list[dict], seed: int = 42) -> dict[str, list[dict]]:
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


def parse_float_cell(raw_val) -> float:
    if raw_val is None:
        return float("nan")
    text = str(raw_val).strip().replace(",", ".")
    if not text:
        return float("nan")
    try:
        val = float(text)
        return val if math.isfinite(val) else float("nan")
    except ValueError:
        return float("nan")


def hgb_to_label(hgb: float, sex_raw, age_raw) -> str:
    sex = str(sex_raw or "").strip().lower()
    age = parse_float_cell(age_raw)
    if math.isfinite(age) and age < 12.0:
        threshold = 11.5
    elif sex in {"m", "male", "man", "boy"}:
        threshold = 13.0
    elif sex in {"f", "female", "woman", "girl"}:
        threshold = 12.0
    else:
        threshold = 11.5
    return "Anemic" if hgb < threshold else "Non-anemic"


def read_tabular_rows(sheet_path: Path) -> list[dict]:
    if sheet_path.suffix.lower() == ".csv":
        with sheet_path.open(encoding="utf-8-sig", newline="") as handle:
            return [{(k or "").strip().lower(): v for k, v in row.items()} for row in csv.DictReader(handle)]
    wb = openpyxl.load_workbook(sheet_path, read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        iterator = ws.iter_rows(values_only=True)
        headers = [str(h or "").strip().lower() for h in next(iterator)]
        out = []
        for values in iterator:
            if any(v is not None for v in values):
                out.append(dict(zip(headers, values)))
        return out
    finally:
        wb.close()


def find_column(row: dict, candidates: tuple[str, ...]) -> str | None:
    for c in candidates:
        if c in row:
            return c
    for key in row:
        for c in candidates:
            if c in key:
                return key
    return None


def select_patient_conjunctiva_images(patient_dir: Path) -> list[Path]:
    all_imgs = sorted(
        p for p in patient_dir.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS
    )
    preferred = [
        p
        for p in all_imgs
        if ("palpebral" in p.stem.lower() or "conjunctiv" in p.stem.lower() or "forniceal" in p.stem.lower())
        and "mask" not in p.stem.lower()
    ]
    if preferred:
        return preferred
    return [p for p in all_imgs if "mask" not in p.stem.lower()]


def load_eyes_defy_anemia_records(
    extra_dir: Path,
    seen_sha256: set[str],
    seen_pixel_sha256: set[str],
) -> list[dict]:
    if not extra_dir.exists():
        print(f"WARNING: --extra-dataset-dir {extra_dir} not found; falling back to CP-AnemiC train only.", flush=True)
        return []

    cohort_roots = []
    for region in ("India", "Italy"):
        matches = [p for p in extra_dir.rglob(region) if p.is_dir()]
        cohort_roots.extend(matches)

    if not cohort_roots:
        print(f"WARNING: No India/ or Italy/ folders found under {extra_dir}; falling back to CP-AnemiC train only.", flush=True)
        return []

    records: list[dict] = []
    skipped_dups = 0
    for cohort_dir in sorted(set(cohort_roots)):
        sheets = sorted(
            [p for p in cohort_dir.glob("*.xlsx")] + [p for p in cohort_dir.glob("*.csv")]
        )
        if not sheets:
            continue
        table_rows = read_tabular_rows(sheets[0])
        for row in table_rows:
            id_col = find_column(row, ("number", "id", "patient", "subject"))
            hgb_col = find_column(row, ("hgb", "hb", "hemoglobin"))
            sex_col = find_column(row, ("gender", "sex"))
            age_col = find_column(row, ("age",))
            if not id_col or not hgb_col:
                continue
            raw_id = row.get(id_col)
            if raw_id is None:
                continue
            pid = str(int(raw_id)) if isinstance(raw_id, float) and raw_id.is_integer() else str(raw_id).strip()
            hgb = parse_float_cell(row.get(hgb_col))
            if not math.isfinite(hgb) or hgb <= 0.0 or hgb > 25.0:
                continue
            patient_dir = cohort_dir / pid
            if not patient_dir.is_dir():
                continue
            label = hgb_to_label(hgb, row.get(sex_col) if sex_col else None, row.get(age_col) if age_col else None)
            for img_path in select_patient_conjunctiva_images(patient_dir):
                try:
                    digest = file_sha256(img_path)
                    if digest in seen_sha256:
                        skipped_dups += 1
                        continue
                    pix_digest = decoded_pixel_sha256(img_path)
                    if pix_digest in seen_pixel_sha256:
                        skipped_dups += 1
                        continue
                except Exception:
                    continue
                seen_sha256.add(digest)
                seen_pixel_sha256.add(pix_digest)
                records.append({
                    "abs_path": img_path,
                    "label": label,
                    "sha256": digest,
                    "pixel_sha256": pix_digest,
                    "source": f"eyes_defy_anemia:{cohort_dir.name}",
                })

    print(
        f"EYES-DEFY-ANEMIA intake (train only): added {len(records)} unique images "
        f"(Anemic={sum(r['label'] == 'Anemic' for r in records)}, "
        f"Non-anemic={sum(r['label'] == 'Non-anemic' for r in records)}, skipped_dups={skipped_dups})",
        flush=True,
    )
    return records


def shades_of_gray_normalize(rgb_u8: np.ndarray, power: float = 6.0) -> np.ndarray:
    img = rgb_u8.astype(np.float32)
    channel_norm = np.power(np.mean(np.power(img, power), axis=(0, 1)), 1.0 / power)
    channel_norm = np.maximum(channel_norm, 1e-6)
    mean_norm = float(np.mean(channel_norm))
    scale = mean_norm / channel_norm
    balanced = np.clip(img * scale[np.newaxis, np.newaxis, :], 0.0, 255.0)
    return balanced.astype(np.uint8)


def channel_stats(arr: np.ndarray) -> list[float]:
    flat = arr.reshape(-1, arr.shape[-1])
    stats: list[float] = []
    stats.extend(flat.mean(axis=0).tolist())
    stats.extend(flat.std(axis=0).tolist())
    stats.extend(np.percentile(flat, [25, 50, 75], axis=0).reshape(-1).tolist())
    return stats


def region_color_features(rgb_u8: np.ndarray) -> list[float]:
    rgb_f = rgb_u8.astype(np.float32) / 255.0
    lab_f = cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2LAB).astype(np.float32) / 255.0
    hsv_f = cv2.cvtColor(rgb_u8, cv2.COLOR_RGB2HSV).astype(np.float32) / 255.0
    eps = 1e-4
    erythema = np.log((rgb_f[..., 0] + eps) / (rgb_f[..., 1] + eps))[..., np.newaxis]

    feats: list[float] = []
    feats.extend(channel_stats(rgb_f))
    feats.extend(channel_stats(lab_f))
    feats.extend(channel_stats(hsv_f))
    feats.extend(channel_stats(erythema))
    return feats


def extract_wb_conjunctival_color_features(pil_rgb: Image.Image) -> np.ndarray:
    rgb_u8 = np.asarray(pil_rgb.resize((224, 224), Image.Resampling.BILINEAR), dtype=np.uint8)
    wb_u8 = shades_of_gray_normalize(rgb_u8, power=6.0)
    h, w, _ = wb_u8.shape
    y0, y1 = h // 4, (3 * h) // 4
    x0, x1 = w // 4, (3 * w) // 4
    center_crop = wb_u8[y0:y1, x0:x1]
    feats = region_color_features(wb_u8) + region_color_features(center_crop)
    return np.asarray(feats, dtype=np.float32)


def make_autocast(device: torch.device):
    use_amp = device.type == "cuda"
    if hasattr(torch, "amp") and hasattr(torch.amp, "autocast"):
        def autocast_ctx():
            return torch.amp.autocast("cuda", enabled=use_amp)
        return autocast_ctx

    def legacy_autocast_ctx():
        return torch.cuda.amp.autocast(enabled=use_amp)
    return legacy_autocast_ctx


@torch.inference_mode()
def extract_split_features(
    rows: list[dict],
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
            with Image.open(row["abs_path"]) as img:
                rgb = ImageOps.exif_transpose(img).convert("RGB")
                batch_tensors.append(eval_tf(rgb))
                color_rows.append(extract_wb_conjunctival_color_features(rgb))
            labels.append(classes.index(row["label"]))
        batch = torch.stack(batch_tensors).to(device, non_blocking=True)
        with autocast_fn():
            emb = backbone(batch).float().cpu().numpy()
        visual_chunks.append(emb)

    visual_mat = np.concatenate(visual_chunks, axis=0).astype(np.float32)
    color_mat = np.stack(color_rows, axis=0).astype(np.float32)
    y = np.asarray(labels, dtype=np.int64)
    return visual_mat, color_mat, y


def build_preprocessor(visual_dim: int, color_dim: int, n_pca: int, seed: int) -> ColumnTransformer:
    return ColumnTransformer(
        transformers=[
            (
                "visual",
                Pipeline([
                    ("scaler", StandardScaler()),
                    ("pca", PCA(n_components=n_pca, random_state=seed)),
                ]),
                slice(0, visual_dim),
            ),
            ("color", StandardScaler(), slice(visual_dim, visual_dim + color_dim)),
        ]
    )


def tune_estimator(
    X_train: np.ndarray,
    y_train: np.ndarray,
    visual_dim: int,
    color_dim: int,
    n_pca: int,
    estimator,
    param_grid: dict,
    cv: StratifiedKFold,
    seed: int,
) -> tuple[object, dict, float]:
    pipe = Pipeline([
        ("prep", build_preprocessor(visual_dim, color_dim, n_pca, seed)),
        ("clf", estimator),
    ])
    search = GridSearchCV(
        estimator=pipe,
        param_grid={f"clf__{k}": v for k, v in param_grid.items()},
        scoring="balanced_accuracy",
        cv=cv,
        refit=False,
        n_jobs=-1,
    )
    search.fit(X_train, y_train)
    best_params = {k.replace("clf__", ""): v for k, v in search.best_params_.items()}
    tuned = estimator.set_params(**best_params)
    return tuned, best_params, float(search.best_score_)


def tune_threshold_on_validation(
    val_truth: np.ndarray,
    val_probs_anemic: np.ndarray,
    anemic_index: int = 0,
) -> tuple[float, float]:
    non_anemic_index = 1 - anemic_index
    best_threshold = 0.5
    best_bal_acc = -1.0
    for threshold in np.linspace(0.15, 0.85, 71):
        t = float(round(threshold, 4))
        preds = np.where(val_probs_anemic >= t, anemic_index, non_anemic_index)
        bal = float(balanced_accuracy_score(val_truth, preds))
        if bal > best_bal_acc or (abs(bal - best_bal_acc) < 1e-12 and abs(t - 0.5) < abs(best_threshold - 0.5)):
            best_bal_acc = bal
            best_threshold = t
    return best_threshold, best_bal_acc


def compute_binary_metrics(
    truth: np.ndarray,
    probs_anemic: np.ndarray,
    threshold: float,
    classes: list[str],
) -> dict:
    preds = np.where(probs_anemic >= threshold, 0, 1)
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
    parser = argparse.ArgumentParser(description="Multi-cohort DINOv2 + Shades-of-Gray Color Ensemble for Anemia")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=ROOT / "datasets/kaggle/cp_anemic_v1/cleaned/manifest.json",
    )
    parser.add_argument(
        "--extra-dataset-dir",
        type=Path,
        default=ROOT / "datasets/kaggle/eyes_defy_anemia/raw",
    )
    parser.add_argument("--arch", type=str, default=DEFAULT_ARCH)
    parser.add_argument("--img-size", type=int, default=280)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--pca-components", type=int, default=48)
    parser.add_argument("--cv-folds", type=int, default=5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=ROOT / "models/research/anemia-v2-dinov2")
    args = parser.parse_args()

    if args.img_size % 14 != 0:
        raise ValueError(f"--img-size must be divisible by 14 for DINOv2 patch14, got {args.img_size}")
    if (args.output / "model.joblib").exists():
        raise ValueError(f"Output directory {args.output} already contains model.joblib; choose a new --output path")

    seed_everything(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    gpu_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "CPU"
    print(f"Device: {device} ({gpu_name}) | Backbone: {args.arch} | img_size={args.img_size}", flush=True)

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if manifest.get("clinical_ready") is not False:
        raise ValueError("Explicit research-only cleaned manifest required")

    raw_root = args.manifest.parents[1] / "raw"
    cp_rows = []
    seen_sha256: set[str] = set()
    seen_pixel_sha256: set[str] = set()
    for row in manifest["records"]:
        abs_path = checked_path(raw_root, row["path"], row["sha256"])
        seen_sha256.add(row["sha256"])
        seen_pixel_sha256.add(row["pixel_sha256"])
        cp_rows.append({**row, "abs_path": abs_path, "source": "cp_anemic"})

    classes = sorted({r["label"] for r in cp_rows})
    if classes != ["Anemic", "Non-anemic"]:
        raise ValueError(f"Expected binary classes ['Anemic', 'Non-anemic'], got {classes}")

    splits = exploratory_split(cp_rows, seed=args.seed)
    cp_train_count = len(splits["train"])
    extra_train_rows = load_eyes_defy_anemia_records(args.extra_dataset_dir, seen_sha256, seen_pixel_sha256)
    combined_train_rows = splits["train"] + extra_train_rows

    print(
        f"Splits: train={len(combined_train_rows)} (cp_anemic={cp_train_count} + extra={len(extra_train_rows)}), "
        f"val={len(splits['val'])} (untouched cp_anemic), test={len(splits['test'])} (untouched cp_anemic)",
        flush=True,
    )

    backbone = timm.create_model(args.arch, pretrained=True, num_classes=0, dynamic_img_size=True)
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

    print("Extracting frozen DINOv2 embeddings + Shades-of-Gray (p=6) conjunctival color features...", flush=True)
    vis_train, col_train, y_train = extract_split_features(
        combined_train_rows, classes, backbone, eval_tf, device, args.batch_size
    )
    vis_val, col_val, y_val = extract_split_features(
        splits["val"], classes, backbone, eval_tf, device, args.batch_size
    )
    vis_test, col_test, y_test = extract_split_features(
        splits["test"], classes, backbone, eval_tf, device, args.batch_size
    )

    visual_dim = int(vis_train.shape[1])
    color_dim = int(col_train.shape[1])
    X_train = np.concatenate([vis_train, col_train], axis=1)
    X_val = np.concatenate([vis_val, col_val], axis=1)
    X_test = np.concatenate([vis_test, col_test], axis=1)

    min_fold_train = int(len(y_train) * (args.cv_folds - 1) / args.cv_folds)
    n_pca = max(2, min(args.pca_components, min_fold_train - 1, visual_dim))
    print(f"Feature dims: visual={visual_dim} -> PCA({n_pca}) + wb_color={color_dim} (total={n_pca + color_dim})", flush=True)

    cv = StratifiedKFold(n_splits=args.cv_folds, shuffle=True, random_state=args.seed)

    lr_est, lr_params, lr_cv = tune_estimator(
        X_train,
        y_train,
        visual_dim,
        color_dim,
        n_pca,
        LogisticRegression(class_weight="balanced", max_iter=2000, random_state=args.seed),
        {"C": [0.005, 0.02, 0.1, 0.5, 2.0]},
        cv,
        args.seed,
    )
    mlp_est, mlp_params, mlp_cv = tune_estimator(
        X_train,
        y_train,
        visual_dim,
        color_dim,
        n_pca,
        MLPClassifier(hidden_layer_sizes=(64,), max_iter=500, early_stopping=True, random_state=args.seed),
        {"alpha": [0.01, 0.1, 1.0]},
        cv,
        args.seed,
    )
    hgb_est, hgb_params, hgb_cv = tune_estimator(
        X_train,
        y_train,
        visual_dim,
        color_dim,
        n_pca,
        HistGradientBoostingClassifier(class_weight="balanced", max_iter=150, max_depth=4, random_state=args.seed),
        {"learning_rate": [0.03, 0.1], "min_samples_leaf": [10, 20]},
        cv,
        args.seed,
    )
    print(
        f"5-fold CV balanced acc | LogReg={lr_cv * 100:.2f}% {lr_params} | "
        f"MLP={mlp_cv * 100:.2f}% {mlp_params} | HGB={hgb_cv * 100:.2f}% {hgb_params}",
        flush=True,
    )

    voting = VotingClassifier(
        estimators=[("lr", lr_est), ("mlp", mlp_est), ("hgb", hgb_est)],
        voting="soft",
    )
    ensemble_pipeline = Pipeline([
        ("prep", build_preprocessor(visual_dim, color_dim, n_pca, args.seed)),
        ("clf", voting),
    ])
    ensemble_pipeline.fit(X_train, y_train)

    val_probs_anemic = ensemble_pipeline.predict_proba(X_val)[:, 0]
    best_threshold, val_bal_tuned = tune_threshold_on_validation(y_val, val_probs_anemic, anemic_index=0)
    val_default = compute_binary_metrics(y_val, val_probs_anemic, 0.5, classes)
    val_tuned = compute_binary_metrics(y_val, val_probs_anemic, best_threshold, classes)
    print(
        f"Untouched CP-AnemiC val threshold tuning: default(0.50)={val_default['balanced_accuracy'] * 100:.2f}% -> "
        f"tuned({best_threshold:.2f})={val_bal_tuned * 100:.2f}%",
        flush=True,
    )

    test_probs_anemic = ensemble_pipeline.predict_proba(X_test)[:, 0]
    test_default = compute_binary_metrics(y_test, test_probs_anemic, 0.5, classes)
    test_tuned = compute_binary_metrics(y_test, test_probs_anemic, best_threshold, classes)

    cm = test_tuned["confusion_matrix"]
    print("\n" + "=" * 78)
    print(
        f"HELD-OUT CP-ANEMIC TEST (v2 DINOv2 Ensemble, threshold={best_threshold:.2f}) | "
        f"Balanced Acc: {test_tuned['balanced_accuracy'] * 100:.2f}% | "
        f"Sensitivity: {test_tuned['sensitivity_anemic_recall'] * 100:.2f}% | "
        f"Specificity: {test_tuned['specificity'] * 100:.2f}%"
    )
    print("=" * 78)
    print(
        f"  Default (0.50) Balanced Acc: {test_default['balanced_accuracy'] * 100:.2f}% | "
        f"Anemic F1: {test_tuned['anemic_f1'] * 100:.2f}% | "
        f"Macro F1: {test_tuned['macro_f1'] * 100:.2f}% | "
        f"ROC-AUC: {test_tuned['roc_auc']:.4f}"
    )
    print("  2x2 Confusion Matrix (rows = actual, cols = predicted [Anemic, Non-anemic]):")
    print(f"    Actual Anemic     (n={cm[0][0] + cm[0][1]:2d}) -> [TP={cm[0][0]:2d}, FN={cm[0][1]:2d}]")
    print(f"    Actual Non-anemic (n={cm[1][0] + cm[1][1]:2d}) -> [FP={cm[1][0]:2d}, TN={cm[1][1]:2d}]")
    print("=" * 78 + "\n", flush=True)

    args.output.mkdir(parents=True, exist_ok=True)
    model_path = args.output / "model.joblib"
    joblib.dump(
        {
            "pipeline": ensemble_pipeline,
            "threshold": best_threshold,
            "classes": classes,
            "arch": args.arch,
            "img_size": args.img_size,
            "visual_dim": visual_dim,
            "color_dim": color_dim,
            "pca_components": n_pca,
            "white_balance": "shades_of_gray_p6",
            "normalization": {"mean": list(mean), "std": list(std)},
        },
        model_path,
    )

    card = {
        "model": args.output.name,
        "task": "anemia_conjunctiva",
        "architecture": f"Frozen-{args.arch}+PCA({n_pca})+ShadesOfGrayColor100+SoftVoting(LR+MLP+HGB)",
        "visual_backbone": args.arch,
        "visual_dim": visual_dim,
        "pca_components": n_pca,
        "color_dim": color_dim,
        "white_balance": "shades_of_gray_p6",
        "img_size": args.img_size,
        "classes": classes,
        "seed": args.seed,
        "device_extracted_on": gpu_name,
        "split_identity": "cp_anemic_untouched_val_test_with_external_train_only",
        "split_counts": {
            "train_total": len(combined_train_rows),
            "train_cp_anemic": cp_train_count,
            "train_eyes_defy_anemia": len(extra_train_rows),
            "val_cp_anemic": len(splits["val"]),
            "test_cp_anemic": len(splits["test"]),
        },
        "cv_folds": args.cv_folds,
        "cv_member_scores": {
            "logistic_regression": {"best_params": lr_params, "cv_balanced_accuracy": lr_cv},
            "mlp": {"best_params": mlp_params, "cv_balanced_accuracy": mlp_cv},
            "hist_gradient_boosting": {"best_params": hgb_params, "cv_balanced_accuracy": hgb_cv},
        },
        "selected_threshold": best_threshold,
        "validation_default_balanced_accuracy": val_default["balanced_accuracy"],
        "validation_balanced_accuracy": val_tuned["balanced_accuracy"],
        "validation_confusion_matrix": val_tuned["confusion_matrix"],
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
        "checkpoint_sha256": file_sha256(model_path),
        "manifest_sha256": file_sha256(args.manifest),
        "limitations": [
            "CP-AnemiC val/test splits are deduplicated image-level splits without verified patient IDs.",
            "External EYES-DEFY-ANEMIA images are restricted strictly to training with SHA-256 and pixel deduplication.",
            "Not approved for clinical patient diagnosis; clinical_approved remains False.",
        ],
    }

    card_path = args.output / "model_card.json"
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    print(f"Saved model bundle: {model_path}")
    print(f"Saved model card  : {card_path}", flush=True)


if __name__ == "__main__":
    main()
