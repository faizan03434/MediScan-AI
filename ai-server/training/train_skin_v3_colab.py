import argparse
import csv
import hashlib
import json
import math
import random
import re
from collections import defaultdict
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
from torch.utils.data import DataLoader, Dataset, WeightedRandomSampler
from torchvision import transforms

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_ARCHS = ("convnext_tiny", "vit_base_patch14_dinov2.lvd142m")
RARE_DERMNET_CLASSES = {"Atopic Dermatitis (AD)", "Seborrheic Dermatitis (SD)"}
MISSING_TOKEN = "__missing__"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
AGE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)\s*(month|months|mo|m|day|days|d|year|years|yr|yrs|y)?$", re.IGNORECASE)


def seed_everything(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def decoded_pixel_sha256(path: Path) -> str:
    with Image.open(path) as img:
        rgb = ImageOps.exif_transpose(img).convert("RGB")
        return hashlib.sha256(rgb.tobytes()).hexdigest()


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
        if file_sha256(source) != row["sha256"]:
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

    return lookup, {"age": age_col, "sex": sex_col, "leision_location": loc_col}


def fit_and_transform_metadata(
    splits: dict[str, list[dict]],
    metadata_lookup: dict[str, dict],
) -> tuple[dict[str, np.ndarray], dict]:
    split_raw: dict[str, tuple[np.ndarray, list[list[str]]]] = {}
    missing_age_counts: dict[str, int] = {}

    for split_name, rows in splits.items():
        ages, cats = [], []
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
        raise ValueError("All training Age values are NaN")

    age_imputer = SimpleImputer(strategy="median")
    age_scaler = StandardScaler()
    age_scaler.fit(age_imputer.fit_transform(train_ages))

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
        "fitted_on_split": "skindisnet_train",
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


def map_dermnet_folder_to_class(folder_name: str) -> str | None:
    lower = folder_name.strip().lower()
    if "atopic dermatitis" in lower:
        return "Atopic Dermatitis (AD)"
    if "contact dermatitis" in lower:
        return "Contact Dermatitis (CD)"
    if "eczema" in lower:
        return "Eczema (EC)"
    if "scabies" in lower:
        return "Scabies (SC)"
    if "seborrheic dermatitis" in lower:
        return "Seborrheic Dermatitis (SD)"
    if "tinea" in lower:
        return "Tinea Corporis (TC)"
    return None


def load_dermnet_train_records(
    dermnet_dir: Path,
    max_per_class: int,
    rare_only: bool,
    seen_sha256: set[str],
    seen_pixel_sha256: set[str],
    seed: int = 42,
) -> list[dict]:
    if not dermnet_dir.exists() or max_per_class <= 0:
        print(f"WARNING: --dermnet-dir {dermnet_dir} not found or disabled; training on SkinDisNet train only.", flush=True)
        return []

    candidates_by_class: dict[str, list[Path]] = defaultdict(list)
    for folder in sorted(p for p in dermnet_dir.rglob("*") if p.is_dir()):
        mapped = map_dermnet_folder_to_class(folder.name)
        if not mapped:
            continue
        if rare_only and mapped not in RARE_DERMNET_CLASSES:
            continue
        for img_path in sorted(folder.iterdir()):
            if img_path.is_file() and img_path.suffix.lower() in IMAGE_EXTS:
                candidates_by_class[mapped].append(img_path)

    rng = random.Random(seed)
    added: list[dict] = []
    counts_added: dict[str, int] = {}
    skipped_dups = 0

    for cls in sorted(candidates_by_class):
        paths = list(candidates_by_class[cls])
        rng.shuffle(paths)
        kept_for_cls = 0
        for img_path in paths:
            if kept_for_cls >= max_per_class:
                break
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
            added.append({
                "abs_path": img_path,
                "label": cls,
                "sha256": digest,
                "pixel_sha256": pix_digest,
                "has_metadata": False,
                "source": "dermnet",
            })
            kept_for_cls += 1
        counts_added[cls] = kept_for_cls

    mode = "rare_only(AD,SD)" if rare_only else "all_6_classes"
    print(f"DermNet intake [{mode}] (train only): added {len(added)} images {counts_added} (skipped_dups={skipped_dups})", flush=True)
    return added


class SkinMultimodalDataset(Dataset):
    def __init__(self, rows: list[dict], meta_features: np.ndarray, classes: list[str], transform):
        if len(rows) != len(meta_features):
            raise ValueError("Row count and metadata feature matrix row count mismatch")
        self.rows = rows
        self.meta_features = torch.from_numpy(meta_features.astype(np.float32, copy=False))
        self.has_metadata = torch.tensor([bool(r.get("has_metadata", True)) for r in rows], dtype=torch.bool)
        self.classes = classes
        self.transform = transform

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int):
        row = self.rows[index]
        with Image.open(row["abs_path"]) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            tensor = self.transform(rgb)
        return tensor, self.meta_features[index], self.has_metadata[index], self.classes.index(row["label"])


class SkinMultimodalV3Net(nn.Module):
    def __init__(
        self,
        arch: str,
        meta_dim: int,
        num_classes: int = 6,
        pretrained: bool = True,
        drop_path_rate: float = 0.2,
        meta_dropout: float = 0.5,
    ):
        super().__init__()
        backbone_kwargs: dict = {
            "pretrained": pretrained,
            "num_classes": 0,
            "drop_path_rate": drop_path_rate,
        }
        if "vit" in arch or "dinov2" in arch:
            backbone_kwargs["dynamic_img_size"] = True
        self.backbone = timm.create_model(arch, **backbone_kwargs)
        visual_dim = int(self.backbone.num_features)
        self.visual_dim = visual_dim
        self.meta_dim = meta_dim
        self.meta_dropout = meta_dropout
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

    def forward(self, images: torch.Tensor, meta: torch.Tensor, has_metadata: torch.Tensor) -> torch.Tensor:
        image_emb = self.backbone(images)
        keep_mask = has_metadata.to(device=image_emb.device, dtype=image_emb.dtype)
        if self.training and self.meta_dropout > 0.0:
            sample_keep = (torch.rand(images.size(0), device=images.device) >= self.meta_dropout).to(dtype=image_emb.dtype)
            keep_mask = keep_mask * sample_keep
        keep_col = keep_mask.unsqueeze(1)
        meta_in = meta * keep_col.to(dtype=meta.dtype)
        meta_emb = self.meta_mlp(meta_in).to(dtype=image_emb.dtype) * keep_col
        fused = torch.cat([image_emb, meta_emb], dim=1)
        return self.fusion_head(fused)


def unfreeze_backbone_for_stage2(backbone: nn.Module, num_blocks: int = 4) -> list[nn.Parameter]:
    if hasattr(backbone, "blocks") and isinstance(backbone.blocks, (nn.ModuleList, nn.Sequential)):
        for p in backbone.parameters():
            p.requires_grad_(False)
        trainable_modules: list[nn.Module] = list(backbone.blocks)[-num_blocks:]
        for norm_name in ("norm", "fc_norm"):
            mod = getattr(backbone, norm_name, None)
            if isinstance(mod, nn.Module):
                trainable_modules.append(mod)
        unfrozen: list[nn.Parameter] = []
        seen: set[int] = set()
        for mod in trainable_modules:
            for p in mod.parameters():
                p.requires_grad_(True)
                if id(p) not in seen:
                    seen.add(id(p))
                    unfrozen.append(p)
        return unfrozen
    for p in backbone.parameters():
        p.requires_grad_(True)
    return list(backbone.parameters())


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

        def autocast_ctx():
            return torch.amp.autocast("cuda", enabled=use_amp)

        return scaler, autocast_ctx

    scaler = torch.cuda.amp.GradScaler(enabled=use_amp)

    def legacy_autocast_ctx():
        return torch.cuda.amp.autocast(enabled=use_amp)

    return scaler, legacy_autocast_ctx


def run_epoch(model: SkinMultimodalV3Net, loader: DataLoader, criterion, optimizer, scaler, autocast_fn, device: torch.device) -> float:
    model.train()
    total_loss, total_items = 0.0, 0
    for images, meta, has_meta, labels in loader:
        images = images.to(device, non_blocking=True)
        meta = meta.to(device, non_blocking=True)
        has_meta = has_meta.to(device, non_blocking=True)
        labels = labels.to(device, non_blocking=True)
        optimizer.zero_grad(set_to_none=True)
        with autocast_fn():
            logits = model(images, meta, has_meta)
            loss = criterion(logits, labels)
        scaler.scale(loss).backward()
        scaler.step(optimizer)
        scaler.update()
        total_loss += loss.item() * labels.size(0)
        total_items += labels.size(0)
    return total_loss / max(total_items, 1)


@torch.no_grad()
def evaluate_logits(model: SkinMultimodalV3Net, loader: DataLoader, device: torch.device, autocast_fn, tta: bool = False):
    model.eval()
    truth, logits_list = [], []
    for images, meta, has_meta, labels in loader:
        images = images.to(device, non_blocking=True)
        meta = meta.to(device, non_blocking=True)
        has_meta = has_meta.to(device, non_blocking=True)
        if tta:
            views = (images, images.flip(-1))
            logit_sum = None
            for view in views:
                with autocast_fn():
                    logits = model(view, meta, has_meta).float()
                logit_sum = logits if logit_sum is None else (logit_sum + logits)
            logits_list.append((logit_sum / len(views)).cpu())
        else:
            with autocast_fn():
                logits = model(images, meta, has_meta).float()
            logits_list.append(logits.cpu())
        truth.extend(labels.tolist())
    return truth, torch.cat(logits_list, dim=0)


def tune_logit_adjustment_tau(
    val_truth: list[int],
    val_logits: torch.Tensor,
    log_prior: torch.Tensor,
    tau_grid: tuple[float, ...] = (0.0, 0.25, 0.5, 0.75, 1.0),
) -> tuple[float, list[dict]]:
    sweep = []
    best_tau = 0.0
    best_bal_acc = -1.0
    for tau in tau_grid:
        preds = (val_logits - tau * log_prior).argmax(dim=1).tolist()
        bal_acc = float(balanced_accuracy_score(val_truth, preds))
        sweep.append({"tau": tau, "val_balanced_accuracy": bal_acc})
        if bal_acc > best_bal_acc:
            best_bal_acc = bal_acc
            best_tau = tau
    return best_tau, sweep


def print_test_summary(
    title: str,
    classes: list[str],
    report: dict,
    cm: list[list[int]],
    bal_acc: float,
    acc: float,
) -> None:
    print("\n" + "=" * 82)
    print(f"{title} | Balanced Acc: {bal_acc * 100:.2f}% | Ordinary Acc: {acc * 100:.2f}%")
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
    parser = argparse.ArgumentParser(description="Multimodal 6-class SkinDisNet v3 with balanced sampling and rare-only DermNet")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=ROOT / "datasets/kaggle/skindisnet_3_v1/research_patient_manifest.json",
    )
    parser.add_argument("--metadata-csv", type=Path, default=None)
    parser.add_argument("--dermnet-dir", type=Path, default=ROOT / "datasets/kaggle/dermnet/raw")
    parser.add_argument("--dermnet-rare-only", dest="dermnet_rare_only", action="store_true", default=True)
    parser.add_argument("--all-dermnet", dest="dermnet_rare_only", action="store_false")
    parser.add_argument("--max-external-per-class", type=int, default=80)
    parser.add_argument("--arch", choices=SUPPORTED_ARCHS, default="convnext_tiny")
    parser.add_argument("--img-size", type=int, default=None)
    parser.add_argument("--balanced-sampler", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--meta-dropout", type=float, default=0.5)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--warmup-epochs", type=int, default=4)
    parser.add_argument("--finetune-epochs", type=int, default=36)
    parser.add_argument("--unfreeze-blocks", type=int, default=4)
    parser.add_argument("--patience", type=int, default=10)
    parser.add_argument("--warmup-lr", type=float, default=1e-3)
    parser.add_argument("--backbone-lr", type=float, default=None)
    parser.add_argument("--head-lr", type=float, default=3e-4)
    parser.add_argument("--weight-decay", type=float, default=0.05)
    parser.add_argument("--drop-path-rate", type=float, default=0.2)
    parser.add_argument("--num-workers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=ROOT / "models/research/skindisnet-v3-balanced")
    args = parser.parse_args()

    is_dinov2 = "dinov2" in args.arch or "vit" in args.arch
    img_size = args.img_size if args.img_size is not None else (280 if is_dinov2 else 288)
    backbone_lr = args.backbone_lr if args.backbone_lr is not None else (2e-5 if is_dinov2 else 5e-5)

    if "patch14" in args.arch and img_size % 14 != 0:
        raise ValueError(f"--img-size must be divisible by 14 for {args.arch}, got {img_size}")
    if args.warmup_epochs < 0 or args.finetune_epochs < 1:
        raise ValueError("finetune-epochs must be >= 1 and warmup-epochs >= 0")
    if not 0.0 <= args.meta_dropout <= 1.0:
        raise ValueError("--meta-dropout must be in [0.0, 1.0]")
    if (args.output / "weights.pt").exists():
        raise ValueError(f"Output directory {args.output} already contains weights.pt; choose a new --output path")

    seed_everything(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    gpu_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "CPU"
    print(
        f"Device: {device} ({gpu_name}) | Arch: {args.arch} | img_size={img_size} | "
        f"balanced_sampler={args.balanced_sampler} | meta_dropout={args.meta_dropout} | "
        f"dermnet_rare_only={args.dermnet_rare_only}",
        flush=True,
    )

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

    seen_sha256 = {r["sha256"] for r in rows}
    seen_pixel_sha256 = {r["pixel_sha256"] for r in rows if "pixel_sha256" in r}
    for split_rows in splits.values():
        for r in split_rows:
            r["abs_path"] = (args.manifest.parent / r["path"]).resolve()
            r["has_metadata"] = True

    dermnet_rows = load_dermnet_train_records(
        args.dermnet_dir,
        args.max_external_per_class,
        args.dermnet_rare_only,
        seen_sha256,
        seen_pixel_sha256,
        seed=args.seed,
    )
    combined_train_rows = splits["train"] + dermnet_rows
    if dermnet_rows:
        zero_meta = np.zeros((len(dermnet_rows), meta_dim), dtype=np.float32)
        combined_train_meta = np.concatenate([encoded_meta["train"], zero_meta], axis=0)
    else:
        combined_train_meta = encoded_meta["train"]

    print(
        f"Splits: train={len(combined_train_rows)} (skindisnet={len(splits['train'])} + dermnet={len(dermnet_rows)}), "
        f"val={len(splits['val'])} (untouched), test={len(splits['test'])} (untouched) | meta_dim={meta_dim}",
        flush=True,
    )

    model = SkinMultimodalV3Net(
        arch=args.arch,
        meta_dim=meta_dim,
        num_classes=len(classes),
        pretrained=True,
        drop_path_rate=args.drop_path_rate,
        meta_dropout=args.meta_dropout,
    )
    data_cfg = timm.data.resolve_model_data_config(model.backbone)
    mean, std = tuple(data_cfg["mean"]), tuple(data_cfg["std"])
    model = model.to(device)

    train_tf, eval_tf = build_transforms(img_size, mean, std)
    train_ds = SkinMultimodalDataset(combined_train_rows, combined_train_meta, classes, train_tf)
    val_ds = SkinMultimodalDataset(splits["val"], encoded_meta["val"], classes, eval_tf)
    test_ds = SkinMultimodalDataset(splits["test"], encoded_meta["test"], classes, eval_tf)

    train_labels = [classes.index(r["label"]) for r in combined_train_rows]
    counts = torch.bincount(torch.tensor(train_labels, dtype=torch.long), minlength=len(classes)).float()
    class_priors = counts / counts.sum().clamp_min(1.0)
    log_prior = torch.log(class_priors.clamp_min(1e-12))
    inv_freq = counts.sum() / (len(classes) * counts.clamp_min(1.0))

    pin = device.type == "cuda"
    if args.balanced_sampler:
        sample_weights = [float(inv_freq[label]) for label in train_labels]
        sampler = WeightedRandomSampler(sample_weights, num_samples=len(sample_weights), replacement=True)
        train_loader = DataLoader(
            train_ds, batch_size=args.batch_size, sampler=sampler, num_workers=args.num_workers, pin_memory=pin
        )
        criterion = nn.CrossEntropyLoss(label_smoothing=0.05)
        sampling_desc = "WeightedRandomSampler(inverse_class_frequency)"
        loss_desc = "CrossEntropyLoss(unweighted, label_smoothing=0.05)"
    else:
        train_loader = DataLoader(
            train_ds, batch_size=args.batch_size, shuffle=True, num_workers=args.num_workers, pin_memory=pin
        )
        sqrt_weights = torch.sqrt(inv_freq)
        criterion = nn.CrossEntropyLoss(weight=sqrt_weights.to(device), label_smoothing=0.05)
        sampling_desc = "Standard shuffled DataLoader"
        loss_desc = "CrossEntropyLoss(sqrt_inv_freq_weights, label_smoothing=0.05)"

    val_loader = DataLoader(
        val_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin
    )
    test_loader = DataLoader(
        test_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin
    )

    scaler, autocast_fn = make_amp(device)
    head_params = list(model.meta_mlp.parameters()) + list(model.fusion_head.parameters())

    args.output.mkdir(parents=True, exist_ok=True)
    checkpoint_path = args.output / "weights.pt"
    preprocessor_path = args.output / "metadata_preprocessor.json"
    preprocessor_path.write_text(json.dumps(preprocessor_spec, indent=2), encoding="utf-8")

    history = []
    best_val_bal_acc = -1.0
    best_epoch = 0

    if args.warmup_epochs > 0:
        print(f"==> Stage 1: Frozen backbone warmup ({args.warmup_epochs} epochs, lr={args.warmup_lr})...", flush=True)
        for p in model.backbone.parameters():
            p.requires_grad_(False)
        for p in head_params:
            p.requires_grad_(True)
        warmup_opt = torch.optim.AdamW(head_params, lr=args.warmup_lr, weight_decay=args.weight_decay)
        for epoch in range(1, args.warmup_epochs + 1):
            train_loss = run_epoch(model, train_loader, criterion, warmup_opt, scaler, autocast_fn, device)
            val_truth, val_logits = evaluate_logits(model, val_loader, device, autocast_fn, tta=False)
            val_bal = float(balanced_accuracy_score(val_truth, val_logits.argmax(dim=1).tolist()))
            history.append({"stage": "warmup", "epoch": epoch, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
            if val_bal > best_val_bal_acc:
                best_val_bal_acc, best_epoch = val_bal, epoch
                torch.save(model.state_dict(), checkpoint_path)
            print(f"[Warmup {epoch}/{args.warmup_epochs}] loss={train_loss:.4f} | val_bal_acc={val_bal * 100:.2f}%", flush=True)

    unfrozen_backbone_params = unfreeze_backbone_for_stage2(model.backbone, num_blocks=args.unfreeze_blocks)
    for p in head_params:
        p.requires_grad_(True)

    print(
        f"==> Stage 2: Fine-tuning {args.arch} + fusion head "
        f"(up to {args.finetune_epochs} epochs, backbone_lr={backbone_lr}, head_lr={args.head_lr}, "
        f"weight_decay={args.weight_decay}, patience={args.patience})...",
        flush=True,
    )
    finetune_opt = torch.optim.AdamW(
        [
            {"params": unfrozen_backbone_params, "lr": backbone_lr},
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
        val_truth, val_logits = evaluate_logits(model, val_loader, device, autocast_fn, tta=False)
        val_bal = float(balanced_accuracy_score(val_truth, val_logits.argmax(dim=1).tolist()))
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

    model.load_state_dict(torch.load(checkpoint_path, map_location=device, weights_only=True))
    val_truth, val_logits_tta = evaluate_logits(model, val_loader, device, autocast_fn, tta=True)
    test_truth_single, test_logits_single = evaluate_logits(model, test_loader, device, autocast_fn, tta=False)
    test_truth, test_logits_tta = evaluate_logits(model, test_loader, device, autocast_fn, tta=True)

    tau_grid = (0.0, 0.25, 0.5, 0.75, 1.0)
    best_tau, tau_sweep = tune_logit_adjustment_tau(val_truth, val_logits_tta, log_prior, tau_grid=tau_grid)
    print(
        "Validation Logit Adjustment sweep: "
        + ", ".join(f"tau={row['tau']:.2f}->{row['val_balanced_accuracy'] * 100:.2f}%" for row in tau_sweep)
        + f" | selected tau={best_tau:.2f}",
        flush=True,
    )

    label_indices = list(range(len(classes)))
    val_pred_raw = val_logits_tta.argmax(dim=1).tolist()
    val_pred_adj = (val_logits_tta - best_tau * log_prior).argmax(dim=1).tolist()
    val_bal_tta_raw = float(balanced_accuracy_score(val_truth, val_pred_raw))
    val_bal_tta_adj = float(balanced_accuracy_score(val_truth, val_pred_adj))
    val_cm = confusion_matrix(val_truth, val_pred_adj, labels=label_indices).tolist()

    test_bal_single = float(balanced_accuracy_score(test_truth_single, test_logits_single.argmax(dim=1).tolist()))

    test_pred_raw = test_logits_tta.argmax(dim=1).tolist()
    test_raw_bal = float(balanced_accuracy_score(test_truth, test_pred_raw))
    test_raw_acc = float(accuracy_score(test_truth, test_pred_raw))
    test_raw_cm = confusion_matrix(test_truth, test_pred_raw, labels=label_indices).tolist()
    test_raw_report = classification_report(
        test_truth, test_pred_raw, labels=label_indices, target_names=classes, output_dict=True, zero_division=0
    )
    test_raw_per_class = {
        cls: {
            "precision": float(test_raw_report[cls]["precision"]),
            "recall": float(test_raw_report[cls]["recall"]),
            "f1_score": float(test_raw_report[cls]["f1-score"]),
            "support": int(test_raw_report[cls]["support"]),
        }
        for cls in classes
    }

    test_pred_adj = (test_logits_tta - best_tau * log_prior).argmax(dim=1).tolist()
    test_adj_bal = float(balanced_accuracy_score(test_truth, test_pred_adj))
    test_adj_acc = float(accuracy_score(test_truth, test_pred_adj))
    test_adj_cm = confusion_matrix(test_truth, test_pred_adj, labels=label_indices).tolist()
    test_adj_report = classification_report(
        test_truth, test_pred_adj, labels=label_indices, target_names=classes, output_dict=True, zero_division=0
    )
    test_adj_per_class = {
        cls: {
            "precision": float(test_adj_report[cls]["precision"]),
            "recall": float(test_adj_report[cls]["recall"]),
            "f1_score": float(test_adj_report[cls]["f1-score"]),
            "support": int(test_adj_report[cls]["support"]),
        }
        for cls in classes
    }

    print_test_summary(
        "HELD-OUT SKINDISNET TEST — RAW 2-VIEW H-FLIP TTA (tau=0.00)",
        classes, test_raw_report, test_raw_cm, test_raw_bal, test_raw_acc,
    )
    print_test_summary(
        f"HELD-OUT SKINDISNET TEST — LOGIT-ADJUSTED 2-VIEW H-FLIP TTA (tau={best_tau:.2f})",
        classes, test_adj_report, test_adj_cm, test_adj_bal, test_adj_acc,
    )

    card = {
        "model": args.output.name,
        "task": "skin_multimodal_v3",
        "architecture": f"{args.arch}+MetadataMLP64",
        "visual_backbone": args.arch,
        "visual_dim": model.visual_dim,
        "meta_dim": meta_dim,
        "metadata_columns": col_map,
        "img_size": img_size,
        "classes": classes,
        "seed": args.seed,
        "device_trained_on": gpu_name,
        "epochs_completed": len(history),
        "best_epoch": best_epoch,
        "split_identity": "skindisnet_patient_disjoint_with_dermnet_train_only",
        "dermnet_rare_only": args.dermnet_rare_only,
        "max_external_per_class": args.max_external_per_class,
        "split_counts": {
            "train_total": len(combined_train_rows),
            "train_skindisnet": len(splits["train"]),
            "train_dermnet": len(dermnet_rows),
            "val_skindisnet": len(splits["val"]),
            "test_skindisnet": len(splits["test"]),
        },
        "training_recipe": {
            "balanced_sampler": args.balanced_sampler,
            "sampler": sampling_desc,
            "loss": loss_desc,
            "meta_dropout": args.meta_dropout,
            "backbone_lr": backbone_lr,
            "head_lr": args.head_lr,
            "weight_decay": args.weight_decay,
            "drop_path_rate": args.drop_path_rate,
        },
        "validation_balanced_accuracy": best_val_bal_acc,
        "validation_tta_raw_balanced_accuracy": val_bal_tta_raw,
        "validation_tta_logit_adjusted_balanced_accuracy": val_bal_tta_adj,
        "validation_confusion_matrix": val_cm,
        "logit_adjustment": {
            "fitted_on_split": "skindisnet_val",
            "train_class_priors": {cls: float(class_priors[i]) for i, cls in enumerate(classes)},
            "tau_sweep": tau_sweep,
            "selected_tau": best_tau,
        },
        "test_evaluated": True,
        "test_tta_views": ["orig", "hflip"],
        "external_test": False,
        "patient_identity_verified": False,
        "clinical_ground_truth_reviewed": False,
        "clinical_approved": False,
        "commercial_release_allowed": False,
        "release_status": "research_only",
        "test_single_view_raw_balanced_accuracy": test_bal_single,
        "test_raw_metrics": {
            "balanced_accuracy": test_raw_bal,
            "ordinary_accuracy": test_raw_acc,
            "per_class": test_raw_per_class,
            "confusion_matrix": test_raw_cm,
            "report": test_raw_report,
        },
        "test_logit_adjusted_metrics": {
            "tau": best_tau,
            "balanced_accuracy": test_adj_bal,
            "ordinary_accuracy": test_adj_acc,
            "per_class": test_adj_per_class,
            "confusion_matrix": test_adj_cm,
            "report": test_adj_report,
        },
        "test_balanced_accuracy": test_adj_bal,
        "test_ordinary_accuracy": test_adj_acc,
        "test_per_class": test_adj_per_class,
        "test_confusion_matrix": test_adj_cm,
        "test_report": test_adj_report,
        "checkpoint_sha256": file_sha256(checkpoint_path),
        "metadata_preprocessor_sha256": file_sha256(preprocessor_path),
        "manifest_sha256": file_sha256(args.manifest),
        "metadata_csv_sha256": file_sha256(csv_path),
        "limitations": manifest.get("limitations", []) + [
            "DermNet external images are restricted strictly to training with SHA-256 and pixel deduplication.",
            "SkinDisNet 263-image val and 227-image test splits remain untouched.",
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
