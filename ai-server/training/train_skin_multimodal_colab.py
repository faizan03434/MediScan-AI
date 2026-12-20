"""
GPU-ready Multimodal 6-class SkinDisNet fine-tuning for Google Colab T4.
Fuses ConvNeXt/EfficientNet visual embeddings with patient metadata (Age, Sex, Leision_location)
fitted strictly on the training split, with anti-overfitting regularization and 4-view TTA.
Keeps clinical_approved=False until external clinical validation passes.
"""
import argparse
import csv
import hashlib
import json
import math
import random
import re
from pathlib import Path

import numpy as np
import timm
import timm.data
import torch
from PIL import Image, ImageOps
from sklearn.impute import SimpleImputer
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from torch import nn
from torch.utils.data import DataLoader, Dataset
from torchvision import transforms

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_ARCHS = ("convnext_tiny", "tf_efficientnetv2_s", "efficientnet_b2")
MISSING_TOKEN = "__missing__"
AGE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)\s*(month|months|mo|m|day|days|d|year|years|yr|yrs|y)?$", re.IGNORECASE)


def seed_everything(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False


def validate_splits(rows: list[dict], identity: str) -> dict[str, list[dict]]:
    if any(row.get("split") not in {"train", "val", "test"} for row in rows):
        raise ValueError("Every image must have an explicit train/val/test assignment")
    splits = {s: [r for r in rows if r["split"] == s] for s in ("train", "val", "test")}
    classes = {row["label"] for row in rows}
    if not classes or any({row["label"] for row in split} != classes for split in splits.values()):
        raise ValueError("Each split must contain every class")
    fields = [identity, "sha256"] + (["pixel_sha256"] if all("pixel_sha256" in r for r in rows) else [])
    for field in fields:
        if any(not row.get(field) for row in rows):
            raise ValueError(f"Missing split identity or integrity field: {field}")
        groups = [set(r[field] for r in split) for split in splits.values()]
        if any(groups[i] & groups[j] for i in range(3) for j in range(i + 1, 3)):
            raise ValueError(f"Split leakage detected on field: {field}")
    return splits


def verify_manifest_files(rows: list[dict], base_dir: Path) -> None:
    resolved_base = base_dir.resolve()
    for row in rows:
        source = (resolved_base / row["path"]).resolve()
        if not source.is_relative_to(resolved_base) or not source.is_file():
            raise ValueError(f"Unsafe or missing image path: {row.get('path')}")
        if hashlib.sha256(source.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError(f"Image SHA-256 mismatch: {row.get('path')}")


def parse_age_years(raw_value: str) -> float:
    text = (raw_value or "").strip()
    if not text or text.lower() in {"na", "n/a", "none", "null", "unknown", "-"}:
        return float("nan")
    try:
        val = float(text)
        return val if math.isfinite(val) and 0.0 <= val <= 130.0 else float("nan")
    except ValueError:
        match = AGE_PATTERN.match(text)
        if not match:
            return float("nan")
        val = float(match.group(1))
        unit = (match.group(2) or "y").lower()
        if unit.startswith("m"):
            val /= 12.0
        elif unit.startswith("d"):
            val /= 365.25
        return val if math.isfinite(val) and 0.0 <= val <= 130.0 else float("nan")


def clean_category(raw_value: str) -> str:
    text = " ".join((raw_value or "").strip().split())
    if not text or text.lower() in {"na", "n/a", "none", "null", "unknown", "-"}:
        return MISSING_TOKEN
    return text


def resolve_column(headers: list[str], candidates: tuple[str, ...]) -> str:
    lookup = {h.lower(): h for h in headers}
    for candidate in candidates:
        if candidate in headers:
            return candidate
        if candidate.lower() in lookup:
            return lookup[candidate.lower()]
    raise ValueError(f"Required metadata column {candidates[0]!r} not found in CSV headers: {headers}")


def load_metadata_lookup(csv_path: Path) -> tuple[dict[str, dict], dict[str, str]]:
    if not csv_path.is_file():
        raise FileNotFoundError(f"SkinDisNet metadata CSV not found at {csv_path}")
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError("SkinDisNet_Metadata.csv has no header row")
        raw_rows = [{k.strip(): (v or "").strip() for k, v in row.items() if k is not None} for row in reader]

    headers = list(raw_rows[0].keys()) if raw_rows else []
    folder_col = resolve_column(headers, ("Folder_name",))
    image_col = resolve_column(headers, ("Image_id",))
    age_col = resolve_column(headers, ("Age",))
    sex_col = resolve_column(headers, ("Sex", "Gender"))
    loc_col = resolve_column(headers, ("Leision_location", "Lesion_location"))

    lookup: dict[str, dict] = {}
    canonical_seen: set[str] = set()
    for row in raw_rows:
        folder = row[folder_col]
        image_id = row[image_col]
        rel_inside_raw = f"SkinDisNet_3/Processed/{folder}/{image_id}.jpg"
        rel_from_dataset = f"raw/{rel_inside_raw}"
        if rel_from_dataset in canonical_seen:
            raise ValueError(f"Duplicate metadata row in CSV for {rel_from_dataset}")
        canonical_seen.add(rel_from_dataset)
        parsed = {
            "age": parse_age_years(row[age_col]),
            "sex": clean_category(row[sex_col]),
            "leision_location": clean_category(row[loc_col]),
        }
        lookup[rel_from_dataset] = parsed
        lookup[rel_inside_raw] = parsed

    col_map = {"age": age_col, "sex": sex_col, "leision_location": loc_col}
    return lookup, col_map


def fit_and_transform_metadata(
    splits: dict[str, list[dict]],
    metadata_lookup: dict[str, dict],
) -> tuple[dict[str, np.ndarray], dict]:
    split_raw: dict[str, tuple[np.ndarray, list[list[str]]]] = {}
    missing_age_counts: dict[str, int] = {}

    for split_name, rows in splits.items():
        ages = []
        cats = []
        for row in rows:
            key = Path(row["path"]).as_posix()
            if key not in metadata_lookup:
                raise KeyError(f"Manifest image {key!r} has no matching row in SkinDisNet_Metadata.csv")
            meta = metadata_lookup[key]
            ages.append([meta["age"]])
            cats.append([meta["sex"], meta["leision_location"]])
        age_arr = np.asarray(ages, dtype=np.float64)
        missing_age_counts[split_name] = int(np.isnan(age_arr).sum())
        split_raw[split_name] = (age_arr, cats)

    train_ages, train_cats = split_raw["train"]
    if np.isnan(train_ages).all():
        raise ValueError("All training Age values are NaN; check SkinDisNet_Metadata.csv Age column")

    # Strictly fit ONLY on train split to prevent any validation/test leakage.
    age_imputer = SimpleImputer(strategy="median")
    age_scaler = StandardScaler()
    train_ages_imputed = age_imputer.fit_transform(train_ages)
    age_scaler.fit(train_ages_imputed)

    cat_encoder = OneHotEncoder(handle_unknown="ignore", sparse_output=False, dtype=np.float32)
    cat_encoder.fit(train_cats)

    encoded_splits: dict[str, np.ndarray] = {}
    for split_name, (age_arr, cats) in split_raw.items():
        age_scaled = age_scaler.transform(age_imputer.transform(age_arr)).astype(np.float32)
        cat_onehot = cat_encoder.transform(cats).astype(np.float32)
        encoded_splits[split_name] = np.concatenate([age_scaled, cat_onehot], axis=1)

    sex_categories = [str(c) for c in cat_encoder.categories_[0].tolist()]
    loc_categories = [str(c) for c in cat_encoder.categories_[1].tolist()]
    feature_names = (
        ["age_standardized"]
        + [f"sex={c}" for c in sex_categories]
        + [f"leision_location={c}" for c in loc_categories]
    )
    meta_dim = int(encoded_splits["train"].shape[1])

    preprocessor_spec = {
        "fitted_on_split": "train",
        "meta_dim": meta_dim,
        "missing_token": MISSING_TOKEN,
        "age_imputer_strategy": "median",
        "age_median": float(age_imputer.statistics_[0]),
        "age_mean": float(age_scaler.mean_[0]),
        "age_scale": float(age_scaler.scale_[0]),
        "sex_categories": sex_categories,
        "leision_location_categories": loc_categories,
        "feature_names": feature_names,
        "missing_age_counts": missing_age_counts,
    }
    return encoded_splits, preprocessor_spec


class SkinMultimodalDataset(Dataset):
    def __init__(self, rows: list[dict], meta_features: np.ndarray, base_dir: Path, classes: list[str], transform):
        if len(rows) != len(meta_features):
            raise ValueError("Row count and metadata feature matrix row count mismatch")
        self.rows = rows
        self.meta_features = torch.from_numpy(meta_features.astype(np.float32, copy=False))
        self.base_dir = base_dir
        self.classes = classes
        self.transform = transform

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int):
        row = self.rows[index]
        with Image.open(self.base_dir / row["path"]) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            tensor = self.transform(rgb)
        return tensor, self.meta_features[index], self.classes.index(row["label"])


class SkinMultimodalNet(nn.Module):
    def __init__(
        self,
        arch: str,
        meta_dim: int,
        num_classes: int = 6,
        pretrained: bool = True,
        drop_path_rate: float = 0.2,
        meta_dropout_prob: float = 0.15,
    ):
        super().__init__()
        self.backbone = timm.create_model(
            arch,
            pretrained=pretrained,
            num_classes=0,
            drop_path_rate=drop_path_rate,
        )
        visual_dim = int(self.backbone.num_features)
        self.visual_dim = visual_dim
        self.meta_dim = meta_dim
        self.meta_dropout_prob = meta_dropout_prob
        self.meta_mlp = nn.Sequential(
            nn.Linear(meta_dim, 64),
            nn.LayerNorm(64),
            nn.GELU(),
            nn.Dropout(0.2),
            nn.Linear(64, 64),
        )
        self.fusion_head = nn.Sequential(
            nn.Dropout(0.4),
            nn.Linear(visual_dim + 64, num_classes),
        )

    def forward(self, images: torch.Tensor, meta: torch.Tensor) -> torch.Tensor:
        image_emb = self.backbone(images)
        # 15% batch-level metadata modality dropout during training keeps the visual branch strong.
        if self.training and self.meta_dropout_prob > 0.0 and torch.rand((), device=images.device).item() < self.meta_dropout_prob:
            meta_emb = torch.zeros((images.size(0), 64), dtype=image_emb.dtype, device=image_emb.device)
        else:
            meta_emb = self.meta_mlp(meta).to(dtype=image_emb.dtype)
        fused = torch.cat([image_emb, meta_emb], dim=1)
        return self.fusion_head(fused)


def build_transforms(img_size: int, mean: tuple[float, ...], std: tuple[float, ...]):
    eval_resize = int(round(img_size / 0.875))
    train_tf = transforms.Compose([
        transforms.RandomResizedCrop(img_size, scale=(0.8, 1.0), ratio=(0.9, 1.1)),
        transforms.RandomHorizontalFlip(p=0.5),
        transforms.RandomVerticalFlip(p=0.5),
        transforms.RandomRotation(degrees=20),
        transforms.ColorJitter(brightness=0.1, contrast=0.1),
        transforms.ToTensor(),
        transforms.Normalize(mean=mean, std=std),
    ])
    eval_tf = transforms.Compose([
        transforms.Resize(eval_resize),
        transforms.CenterCrop(img_size),
        transforms.ToTensor(),
        transforms.Normalize(mean=mean, std=std),
    ])
    return train_tf, eval_tf


def make_amp(device: torch.device):
    use_amp = device.type == "cuda"
    if hasattr(torch, "amp") and hasattr(torch.amp, "GradScaler"):
        scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
        autocast_fn = lambda: torch.amp.autocast("cuda", enabled=use_amp)  # noqa: E731
    else:
        scaler = torch.cuda.amp.GradScaler(enabled=use_amp)
        autocast_fn = lambda: torch.cuda.amp.autocast(enabled=use_amp)  # noqa: E731
    return scaler, autocast_fn


def run_epoch(model: SkinMultimodalNet, loader: DataLoader, criterion, optimizer, scaler, autocast_fn, device: torch.device) -> float:
    model.train()
    total_loss, total_items = 0.0, 0
    for images, meta, labels in loader:
        images = images.to(device, non_blocking=True)
        meta = meta.to(device, non_blocking=True)
        labels = labels.to(device, non_blocking=True)
        optimizer.zero_grad(set_to_none=True)
        with autocast_fn():
            logits = model(images, meta)
            loss = criterion(logits, labels)
        scaler.scale(loss).backward()
        scaler.step(optimizer)
        scaler.update()
        total_loss += loss.item() * labels.size(0)
        total_items += labels.size(0)
    return total_loss / max(total_items, 1)


@torch.no_grad()
def evaluate(model: SkinMultimodalNet, loader: DataLoader, device: torch.device, autocast_fn, tta: bool = False):
    model.eval()
    truth, predicted = [], []
    for images, meta, labels in loader:
        images = images.to(device, non_blocking=True)
        meta = meta.to(device, non_blocking=True)
        if tta:
            views = (
                images,
                images.flip(-1),
                images.flip(-2),
                images.flip((-2, -1)),
            )
            prob_sum = None
            for view in views:
                with autocast_fn():
                    probs = model(view, meta).float().softmax(dim=1)
                prob_sum = probs if prob_sum is None else (prob_sum + probs)
            avg_probs = prob_sum / len(views)
            predicted.extend(avg_probs.argmax(dim=1).cpu().tolist())
        else:
            with autocast_fn():
                logits = model(images, meta)
            predicted.extend(logits.argmax(dim=1).cpu().tolist())
        truth.extend(labels.tolist())
    return truth, predicted


def print_test_summary(
    classes: list[str],
    report: dict,
    cm: list[list[int]],
    bal_acc_tta: float,
    acc_tta: float,
    bal_acc_single: float,
) -> None:
    print("\n" + "=" * 82)
    print(
        f"HELD-OUT MULTIMODAL TEST (4-VIEW TTA) | Balanced Acc: {bal_acc_tta * 100:.2f}% | "
        f"Ordinary Acc: {acc_tta * 100:.2f}% | Single-View Bal Acc: {bal_acc_single * 100:.2f}%"
    )
    print("=" * 82)
    print(f"{'Class':30} {'Precision':>10} {'Recall':>10} {'F1-Score':>10} {'Support':>9}")
    print("-" * 82)
    for cls in classes:
        row = report[cls]
        print(
            f"{cls:30} {row['precision'] * 100:9.2f}% {row['recall'] * 100:9.2f}% "
            f"{row['f1-score'] * 100:9.2f}% {int(row['support']):9d}"
        )
    print("-" * 82)
    print("6x6 Confusion Matrix (rows = true class, cols = predicted class):")
    for idx, row_vals in enumerate(cm):
        formatted = " ".join(f"{val:4d}" for val in row_vals)
        print(f"  [{idx}] {classes[idx]:28} -> {formatted}")
    print("=" * 82 + "\n", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Colab T4 multimodal (image + clinical metadata) SkinDisNet training")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=ROOT / "datasets/kaggle/skindisnet_3_v1/research_patient_manifest.json",
    )
    parser.add_argument(
        "--metadata-csv",
        type=Path,
        default=None,
        help="Defaults to <manifest_dir>/raw/SkinDisNet_3/SkinDisNet_Metadata.csv",
    )
    parser.add_argument("--arch", choices=SUPPORTED_ARCHS, default="convnext_tiny")
    parser.add_argument("--img-size", type=int, default=288)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--warmup-epochs", type=int, default=4)
    parser.add_argument("--finetune-epochs", type=int, default=36)
    parser.add_argument("--patience", type=int, default=10)
    parser.add_argument("--warmup-lr", type=float, default=1e-3)
    parser.add_argument("--backbone-lr", type=float, default=5e-5)
    parser.add_argument("--head-lr", type=float, default=3e-4)
    parser.add_argument("--weight-decay", type=float, default=0.05)
    parser.add_argument("--drop-path-rate", type=float, default=0.2)
    parser.add_argument("--meta-dropout-prob", type=float, default=0.15)
    parser.add_argument("--num-workers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=ROOT / "models/research/skindisnet-multimodal-v1")
    args = parser.parse_args()

    if args.warmup_epochs < 0 or args.finetune_epochs < 1:
        raise ValueError("finetune-epochs must be >= 1 and warmup-epochs >= 0")
    if (args.output / "weights.pt").exists():
        raise ValueError(f"Output directory {args.output} already contains weights.pt; choose a new --output path")

    seed_everything(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    gpu_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "CPU"
    print(f"Device: {device} ({gpu_name}) | Arch: {args.arch} | Image size: {args.img_size}", flush=True)

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if manifest.get("clinical_ready") is not False or not manifest.get("patient_mapping_complete"):
        raise ValueError("Audited research patient manifest with patient_mapping_complete=True required")

    rows = manifest["records"]
    identity = "patient_group"
    splits = validate_splits(rows, identity)
    verify_manifest_files(rows, args.manifest.parent)
    classes = sorted({r["label"] for r in rows})
    if len(classes) != 6:
        raise ValueError(f"Expected 6 SkinDisNet classes, found {len(classes)}: {classes}")

    csv_path = args.metadata_csv or (args.manifest.parent / "raw/SkinDisNet_3/SkinDisNet_Metadata.csv")
    metadata_lookup, col_map = load_metadata_lookup(csv_path)
    encoded_meta, preprocessor_spec = fit_and_transform_metadata(splits, metadata_lookup)
    meta_dim = preprocessor_spec["meta_dim"]
    print(
        f"Verified patient-disjoint splits & train-only metadata encoding: "
        f"train={len(splits['train'])}, val={len(splits['val'])}, test={len(splits['test'])} | "
        f"meta_dim={meta_dim} (Age median={preprocessor_spec['age_median']:.1f}, "
        f"Sex={len(preprocessor_spec['sex_categories'])}, "
        f"Leision_location={len(preprocessor_spec['leision_location_categories'])})",
        flush=True,
    )

    model = SkinMultimodalNet(
        arch=args.arch,
        meta_dim=meta_dim,
        num_classes=len(classes),
        pretrained=True,
        drop_path_rate=args.drop_path_rate,
        meta_dropout_prob=args.meta_dropout_prob,
    )
    data_cfg = timm.data.resolve_model_data_config(model.backbone)
    mean, std = tuple(data_cfg["mean"]), tuple(data_cfg["std"])
    model = model.to(device)

    train_tf, eval_tf = build_transforms(args.img_size, mean, std)
    train_ds = SkinMultimodalDataset(splits["train"], encoded_meta["train"], args.manifest.parent, classes, train_tf)
    val_ds = SkinMultimodalDataset(splits["val"], encoded_meta["val"], args.manifest.parent, classes, eval_tf)
    test_ds = SkinMultimodalDataset(splits["test"], encoded_meta["test"], args.manifest.parent, classes, eval_tf)

    # Anti-overfitting: standard shuffled DataLoader (NO WeightedRandomSampler double-weighting)
    pin = device.type == "cuda"
    train_loader = DataLoader(
        train_ds, batch_size=args.batch_size, shuffle=True, num_workers=args.num_workers, pin_memory=pin
    )
    val_loader = DataLoader(
        val_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin
    )
    test_loader = DataLoader(
        test_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin
    )

    train_labels = [classes.index(r["label"]) for r in splits["train"]]
    counts = torch.bincount(torch.tensor(train_labels, dtype=torch.long), minlength=len(classes)).float()
    inv_freq = counts.sum() / (len(classes) * counts.clamp_min(1.0))
    sqrt_weights = torch.sqrt(inv_freq)

    criterion = nn.CrossEntropyLoss(weight=sqrt_weights.to(device), label_smoothing=0.05)
    scaler, autocast_fn = make_amp(device)

    backbone_params = list(model.backbone.parameters())
    head_params = list(model.meta_mlp.parameters()) + list(model.fusion_head.parameters())

    args.output.mkdir(parents=True, exist_ok=True)
    checkpoint_path = args.output / "weights.pt"
    preprocessor_path = args.output / "metadata_preprocessor.json"
    preprocessor_path.write_text(json.dumps(preprocessor_spec, indent=2), encoding="utf-8")

    history = []
    best_val_bal_acc = -1.0
    best_epoch = 0

    # Stage 1: Frozen visual backbone warmup (train metadata MLP + fusion head)
    if args.warmup_epochs > 0:
        print(f"==> Stage 1: Frozen backbone warmup ({args.warmup_epochs} epochs, lr={args.warmup_lr})...", flush=True)
        for p in backbone_params:
            p.requires_grad_(False)
        for p in head_params:
            p.requires_grad_(True)
        warmup_opt = torch.optim.AdamW(head_params, lr=args.warmup_lr, weight_decay=args.weight_decay)
        for epoch in range(1, args.warmup_epochs + 1):
            train_loss = run_epoch(model, train_loader, criterion, warmup_opt, scaler, autocast_fn, device)
            val_truth, val_pred = evaluate(model, val_loader, device, autocast_fn, tta=False)
            val_bal = float(balanced_accuracy_score(val_truth, val_pred))
            history.append({"stage": "warmup", "epoch": epoch, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
            if val_bal > best_val_bal_acc:
                best_val_bal_acc, best_epoch = val_bal, epoch
                torch.save(model.state_dict(), checkpoint_path)
            print(f"[Warmup {epoch}/{args.warmup_epochs}] loss={train_loss:.4f} | val_bal_acc={val_bal * 100:.2f}%", flush=True)

    # Stage 2: Full unfreeze with differential LR, weight_decay=0.05, CosineAnnealingLR, patience=10
    print(
        f"==> Stage 2: Full multimodal fine-tuning (up to {args.finetune_epochs} epochs, "
        f"backbone_lr={args.backbone_lr}, head_lr={args.head_lr}, weight_decay={args.weight_decay}, patience={args.patience})...",
        flush=True,
    )
    for p in model.parameters():
        p.requires_grad_(True)
    finetune_opt = torch.optim.AdamW(
        [
            {"params": backbone_params, "lr": args.backbone_lr},
            {"params": head_params, "lr": args.head_lr},
        ],
        weight_decay=args.weight_decay,
    )
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(finetune_opt, T_max=args.finetune_epochs, eta_min=1e-6)
    stale_epochs = 0

    for step in range(1, args.finetune_epochs + 1):
        global_epoch = args.warmup_epochs + step
        train_loss = run_epoch(model, train_loader, criterion, finetune_opt, scaler, autocast_fn, device)
        scheduler.step()
        val_truth, val_pred = evaluate(model, val_loader, device, autocast_fn, tta=False)
        val_bal = float(balanced_accuracy_score(val_truth, val_pred))
        history.append({"stage": "finetune", "epoch": global_epoch, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
        marker = ""
        if val_bal > best_val_bal_acc:
            best_val_bal_acc, best_epoch, stale_epochs = val_bal, global_epoch, 0
            torch.save(model.state_dict(), checkpoint_path)
            marker = " *best*"
        else:
            stale_epochs += 1
        print(
            f"[Finetune {step}/{args.finetune_epochs}] loss={train_loss:.4f} | "
            f"val_bal_acc={val_bal * 100:.2f}%{marker}",
            flush=True,
        )
        if stale_epochs >= args.patience:
            print(f"Early stopping triggered after {stale_epochs} epochs without validation improvement.", flush=True)
            break

    # Final evaluation with 4-view TTA (orig, H-flip, V-flip, HV-flip averaged probabilities)
    model.load_state_dict(torch.load(checkpoint_path, map_location=device, weights_only=True))
    val_truth, val_pred_tta = evaluate(model, val_loader, device, autocast_fn, tta=True)
    test_truth_single, test_pred_single = evaluate(model, test_loader, device, autocast_fn, tta=False)
    test_truth, test_pred_tta = evaluate(model, test_loader, device, autocast_fn, tta=True)

    label_indices = list(range(len(classes)))
    val_bal_tta = float(balanced_accuracy_score(val_truth, val_pred_tta))
    test_bal_single = float(balanced_accuracy_score(test_truth_single, test_pred_single))
    test_bal_tta = float(balanced_accuracy_score(test_truth, test_pred_tta))
    test_acc_tta = float(accuracy_score(test_truth, test_pred_tta))
    test_cm = confusion_matrix(test_truth, test_pred_tta, labels=label_indices).tolist()
    test_report = classification_report(
        test_truth, test_pred_tta, labels=label_indices, target_names=classes, output_dict=True, zero_division=0
    )
    val_cm = confusion_matrix(val_truth, val_pred_tta, labels=label_indices).tolist()
    val_report = classification_report(
        val_truth, val_pred_tta, labels=label_indices, target_names=classes, output_dict=True, zero_division=0
    )

    print_test_summary(classes, test_report, test_cm, test_bal_tta, test_acc_tta, test_bal_single)

    per_class_summary = {
        cls: {
            "precision": float(test_report[cls]["precision"]),
            "recall": float(test_report[cls]["recall"]),
            "f1_score": float(test_report[cls]["f1-score"]),
            "support": int(test_report[cls]["support"]),
        }
        for cls in classes
    }

    card = {
        "model": args.output.name,
        "task": "skin_multimodal",
        "architecture": f"{args.arch}+MetadataMLP64",
        "visual_backbone": args.arch,
        "visual_dim": model.visual_dim,
        "meta_dim": meta_dim,
        "metadata_columns": col_map,
        "img_size": args.img_size,
        "classes": classes,
        "seed": args.seed,
        "device_trained_on": gpu_name,
        "epochs_completed": len(history),
        "best_epoch": best_epoch,
        "split_identity": identity,
        "split_counts": {s: len(v) for s, v in splits.items()},
        "validation_balanced_accuracy": best_val_bal_acc,
        "validation_tta_balanced_accuracy": val_bal_tta,
        "validation_confusion_matrix": val_cm,
        "validation_report": val_report,
        "test_evaluated": True,
        "test_tta_views": ["orig", "hflip", "vflip", "hvflip"],
        "external_test": False,
        "patient_identity_verified": False,
        "clinical_ground_truth_reviewed": False,
        "clinical_approved": False,
        "commercial_release_allowed": manifest.get("commercial_release_allowed", False),
        "release_status": "research_only",
        "source_license": manifest.get("source_license", "Original CC BY-NC 4.0"),
        "test_single_view_balanced_accuracy": test_bal_single,
        "test_balanced_accuracy": test_bal_tta,
        "test_ordinary_accuracy": test_acc_tta,
        "test_per_class": per_class_summary,
        "test_confusion_matrix": test_cm,
        "test_report": test_report,
        "training_recipe": {
            "warmup_epochs": args.warmup_epochs,
            "finetune_epochs": args.finetune_epochs,
            "patience": args.patience,
            "warmup_lr": args.warmup_lr,
            "backbone_lr": args.backbone_lr,
            "head_lr": args.head_lr,
            "weight_decay": args.weight_decay,
            "drop_path_rate": args.drop_path_rate,
            "meta_dropout_prob": args.meta_dropout_prob,
            "sampler": "Standard shuffled DataLoader (no WeightedRandomSampler double-weighting)",
            "loss": "CrossEntropyLoss(sqrt_inv_freq_weights, label_smoothing=0.05)",
            "augmentations": "RandomResizedCrop(0.8-1.0), HFlip, VFlip, Rotation(20), ColorJitter(brightness=0.1, contrast=0.1)",
            "normalization": {"mean": list(mean), "std": list(std)},
        },
        "checkpoint_sha256": hashlib.sha256(checkpoint_path.read_bytes()).hexdigest(),
        "metadata_preprocessor_sha256": hashlib.sha256(preprocessor_path.read_bytes()).hexdigest(),
        "manifest_sha256": hashlib.sha256(args.manifest.read_bytes()).hexdigest(),
        "metadata_csv_sha256": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
        "limitations": manifest.get("limitations", []) + [
            "Internal SkinDisNet multimodal test evaluation does not establish external Pakistan clinical validity.",
            "Metadata preprocessing fitted strictly on train split; requires Age, Sex, and Leision_location inputs (or missing token fallback).",
            "Original SkinDisNet CC BY-NC 4.0 noncommercial restriction applies.",
            "Not approved for clinical patient diagnosis; clinical_approved remains False.",
        ],
    }

    (args.output / "training_history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")
    card_path = args.output / "model_card.json"
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    print(f"Saved checkpoint: {checkpoint_path}")
    print(f"Saved metadata preprocessor: {preprocessor_path}")
    print(f"Saved model card: {card_path}", flush=True)


if __name__ == "__main__":
    main()
