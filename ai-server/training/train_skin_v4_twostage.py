import argparse
import copy
import csv
import hashlib
import json
import math
import random
import re
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import timm
import timm.data
import torch
import torch.nn.functional as F
from PIL import Image, ImageOps
from sklearn.impute import SimpleImputer
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from torch import nn
from torch.utils.data import DataLoader, Dataset, WeightedRandomSampler
from torchvision import transforms

try:
    from skin_taxonomy import (
        CANONICAL_6CLASS,
        SUPPORTED_TAXONOMIES,
        get_taxonomy_classes,
        remap_canonical_class,
    )
except ImportError:
    from training.skin_taxonomy import (
        CANONICAL_6CLASS,
        SUPPORTED_TAXONOMIES,
        get_taxonomy_classes,
        remap_canonical_class,
    )

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_ARCHS = (
    "convnext_tiny",
    "convnext_small.fb_in22k_ft_in1k_384",
    "tf_efficientnetv2_s",
    "vit_base_patch14_dinov2.lvd142m",
)
CANONICAL_CLASSES = CANONICAL_6CLASS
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


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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


def parse_exclude_sources(raw: str | None) -> set[str]:
    if not raw:
        return set()
    sources = {part.strip() for part in raw.split(",") if part.strip()}
    if any(src.lower() == "skindisnet" for src in sources):
        raise ValueError("Cannot exclude 'skindisnet'; --exclude-sources applies only to external Stage 1 train sources")
    return sources


def apply_stage1_class_cap(
    train_rows: list[dict],
    max_per_class: int | None,
    seed: int = 42,
) -> tuple[list[dict], dict[str, int]]:
    if max_per_class is None:
        return list(train_rows), {}
    if max_per_class < 1:
        raise ValueError(f"--s1-max-per-class must be >= 1, got {max_per_class}")

    by_class: dict[str, list[dict]] = defaultdict(list)
    for row in train_rows:
        by_class[row["label"]].append(row)

    rng = random.Random(seed)
    capped: list[dict] = []
    dropped_by_class: dict[str, int] = {}

    for cls in sorted(by_class):
        cls_rows = by_class[cls]
        skin_rows = [r for r in cls_rows if r["source_dataset"] == "skindisnet"]
        ext_rows = [r for r in cls_rows if r["source_dataset"] != "skindisnet"]
        capped.extend(skin_rows)

        remaining = max(0, max_per_class - len(skin_rows))
        if remaining == 0 or not ext_rows:
            dropped_by_class[cls] = len(ext_rows)
            continue

        by_src: dict[str, list[dict]] = defaultdict(list)
        for r in sorted(ext_rows, key=lambda x: (x["source_dataset"], x["sha256"])):
            by_src[r["source_dataset"]].append(r)
        for src in sorted(by_src):
            rng.shuffle(by_src[src])

        selected_ext: list[dict] = []
        src_keys = sorted(by_src)
        idx_map = {src: 0 for src in src_keys}
        while len(selected_ext) < remaining:
            progressed = False
            for src in src_keys:
                if len(selected_ext) >= remaining:
                    break
                pos = idx_map[src]
                if pos < len(by_src[src]):
                    selected_ext.append(by_src[src][pos])
                    idx_map[src] = pos + 1
                    progressed = True
            if not progressed:
                break

        capped.extend(selected_ext)
        dropped_by_class[cls] = len(ext_rows) - len(selected_ext)

    return capped, dropped_by_class


def load_curated_manifest(
    curated_dir: Path,
    taxonomy: str = "6class",
    exclude_sources: set[str] | None = None,
) -> dict[str, list[dict]]:
    manifest_csv = curated_dir / "manifest.csv"
    if not manifest_csv.is_file():
        raise FileNotFoundError(f"Curated manifest.csv not found at {manifest_csv}")

    excluded = {s.strip() for s in (exclude_sources or set()) if s.strip()}
    if any(s.lower() == "skindisnet" for s in excluded):
        raise ValueError("Cannot exclude 'skindisnet'; --exclude-sources applies only to external Stage 1 train sources")

    resolved_root = curated_dir.resolve()
    splits: dict[str, list[dict]] = {"train": [], "val": [], "test": []}
    required_cols = {"image_relpath", "split", "canonical_class", "source_dataset", "sha256"}

    with manifest_csv.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames or not required_cols.issubset(set(reader.fieldnames)):
            raise ValueError(f"manifest.csv missing required columns: {sorted(required_cols)}")
        for row in reader:
            split = (row["split"] or "").strip()
            if split not in splits:
                raise ValueError(f"Invalid split in manifest.csv: {split!r}")
            cls = (row["canonical_class"] or "").strip()
            if cls not in CANONICAL_CLASSES:
                raise ValueError(f"Unknown canonical_class in manifest.csv: {cls!r}")
            src = (row["source_dataset"] or "").strip()
            digest = (row["sha256"] or "").strip().lower()
            if not src or not digest:
                raise ValueError("manifest.csv row missing source_dataset or sha256")
            if split == "train" and src in excluded:
                continue
            img_path = (resolved_root / row["image_relpath"]).resolve()
            if not img_path.is_relative_to(resolved_root) or not img_path.is_file():
                raise ValueError(f"Missing or unsafe curated image path: {row['image_relpath']!r}")
            splits[split].append({
                "abs_path": img_path,
                "image_relpath": row["image_relpath"],
                "split": split,
                "canonical_class": cls,
                "label": remap_canonical_class(cls, taxonomy),
                "source_dataset": src,
                "sha256": digest,
            })

    verify_curated_splits(splits, taxonomy=taxonomy)
    return splits


def verify_curated_splits(splits: dict[str, list[dict]], taxonomy: str = "6class") -> None:
    expected_classes = set(get_taxonomy_classes(taxonomy))
    for split_name in ("train", "val", "test"):
        rows = splits[split_name]
        if not rows:
            raise ValueError(f"Curated split {split_name!r} is empty")
        present = {r["label"] for r in rows}
        if present != expected_classes:
            raise ValueError(f"Split {split_name!r} missing classes: {sorted(expected_classes - present)}")
        if split_name in ("val", "test"):
            non_skin = sorted({r["source_dataset"] for r in rows if r["source_dataset"] != "skindisnet"})
            if non_skin:
                raise ValueError(f"Protected split {split_name!r} contains non-SkinDisNet sources: {non_skin}")

    sha_sets = {s: {r["sha256"] for r in splits[s]} for s in ("train", "val", "test")}
    for a, b in (("train", "val"), ("train", "test"), ("val", "test")):
        overlap = sha_sets[a] & sha_sets[b]
        if overlap:
            raise ValueError(f"SHA-256 leakage detected between {a} and {b}: {len(overlap)} shared hashes")


def build_skindisnet_sha256_index(
    skindisnet_manifest_path: Path,
    metadata_lookup: dict[str, dict],
) -> dict[str, dict]:
    if not skindisnet_manifest_path.is_file():
        raise FileNotFoundError(f"SkinDisNet manifest not found at {skindisnet_manifest_path}")
    manifest = json.loads(skindisnet_manifest_path.read_text(encoding="utf-8"))
    if manifest.get("clinical_ready") is not False or not manifest.get("patient_mapping_complete"):
        raise ValueError("Audited research patient manifest with patient_mapping_complete=True required")

    base_dir = skindisnet_manifest_path.parent.resolve()
    sha_index: dict[str, dict] = {}
    for rec in manifest["records"]:
        split = rec.get("split")
        patient_group = rec.get("patient_group")
        label = rec.get("label")
        rel_path = Path(rec["path"]).as_posix()
        if split not in {"train", "val", "test"} or not patient_group or not label:
            raise ValueError(f"Incomplete SkinDisNet manifest record for {rel_path!r}")
        if rel_path not in metadata_lookup:
            raise KeyError(f"SkinDisNet manifest image {rel_path!r} missing from SkinDisNet_Metadata.csv")

        digest = (rec.get("sha256") or "").strip().lower()
        if not digest:
            raw_path = (base_dir / rel_path).resolve()
            if not raw_path.is_relative_to(base_dir) or not raw_path.is_file():
                raise ValueError(f"Cannot compute fallback sha256 for missing/unsafe path: {rel_path!r}")
            digest = file_sha256(raw_path)

        if digest in sha_index:
            raise ValueError(f"Duplicate SHA-256 in SkinDisNet manifest index: {digest}")

        sha_index[digest] = {
            "sha256": digest,
            "path": rel_path,
            "split": split,
            "label": label,
            "patient_group": patient_group,
            "metadata": metadata_lookup[rel_path],
        }
    return sha_index


def join_skindisnet_splits(
    curated_splits: dict[str, list[dict]],
    sha_index: dict[str, dict],
    taxonomy: str = "6class",
) -> dict[str, list[dict]]:
    joined: dict[str, list[dict]] = {"train": [], "val": [], "test": []}
    for split_name in ("train", "val", "test"):
        for row in curated_splits[split_name]:
            if row["source_dataset"] != "skindisnet":
                continue
            digest = row["sha256"]
            if digest not in sha_index:
                raise KeyError(
                    f"Curated SkinDisNet row {row['image_relpath']!r} (sha256={digest}) not found in SkinDisNet manifest"
                )
            ref = sha_index[digest]
            if ref["split"] != split_name:
                raise ValueError(
                    f"Split mismatch for sha256={digest}: manifest.csv={split_name!r}, research_manifest={ref['split']!r}"
                )
            canonical_cls = row.get("canonical_class", row["label"])
            if ref["label"] != canonical_cls:
                raise ValueError(
                    f"Label mismatch for sha256={digest}: manifest.csv={canonical_cls!r}, research_manifest={ref['label']!r}"
                )
            joined[split_name].append({
                **row,
                "patient_group": ref["patient_group"],
                "metadata": ref["metadata"],
                "has_metadata": True,
            })

    expected_classes = set(get_taxonomy_classes(taxonomy))
    for split_name in ("train", "val", "test"):
        if {r["label"] for r in joined[split_name]} != expected_classes:
            raise ValueError(f"Stage 2 SkinDisNet split {split_name!r} does not cover all {len(expected_classes)} classes")

    patient_sets = {s: {r["patient_group"] for r in joined[s]} for s in ("train", "val", "test")}
    for a, b in (("train", "val"), ("train", "test"), ("val", "test")):
        overlap = patient_sets[a] & patient_sets[b]
        if overlap:
            raise ValueError(f"Patient leakage detected between {a} and {b}: {len(overlap)} shared groups")
    return joined


def fit_and_transform_metadata(
    stage2_splits: dict[str, list[dict]],
) -> tuple[dict[str, np.ndarray], dict]:
    split_raw: dict[str, tuple[np.ndarray, list[list[str]]]] = {}
    missing_age_counts: dict[str, int] = {}

    for split_name, rows in stage2_splits.items():
        ages, cats = [], []
        for row in rows:
            meta = row["metadata"]
            ages.append([meta["age"]])
            cats.append([meta["sex"], meta["leision_location"]])
        age_arr = np.asarray(ages, dtype=np.float64)
        missing_age_counts[split_name] = int(np.isnan(age_arr).sum())
        split_raw[split_name] = (age_arr, cats)

    train_ages, train_cats = split_raw["train"]
    if np.isnan(train_ages).all():
        raise ValueError("All Stage 2 training Age values are NaN")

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


class SkinImageDataset(Dataset):
    def __init__(self, rows: list[dict], classes: list[str], transform):
        self.rows = rows
        self.classes = classes
        self.transform = transform

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int):
        row = self.rows[index]
        with Image.open(row["abs_path"]) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            tensor = self.transform(rgb)
        return tensor, self.classes.index(row["label"])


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


def make_balanced_loader(
    dataset: Dataset,
    labels: list[int],
    num_classes: int,
    batch_size: int,
    num_workers: int,
    pin_memory: bool,
) -> DataLoader:
    counts = torch.bincount(torch.tensor(labels, dtype=torch.long), minlength=num_classes).float()
    inv_freq = counts.sum() / (num_classes * counts.clamp_min(1.0))
    sample_weights = [float(inv_freq[label]) for label in labels]
    sampler = WeightedRandomSampler(sample_weights, num_samples=len(sample_weights), replacement=True)
    return DataLoader(dataset, batch_size=batch_size, sampler=sampler, num_workers=num_workers, pin_memory=pin_memory)


def create_timm_backbone(arch: str, pretrained: bool, drop_path_rate: float) -> nn.Module:
    backbone_kwargs: dict = {
        "pretrained": pretrained,
        "num_classes": 0,
        "drop_path_rate": drop_path_rate,
    }
    if "vit" in arch or "dinov2" in arch:
        backbone_kwargs["dynamic_img_size"] = True
    return timm.create_model(arch, **backbone_kwargs)


class SkinVisualNet(nn.Module):
    def __init__(
        self,
        arch: str,
        num_classes: int = 6,
        pretrained: bool = True,
        drop_path_rate: float = 0.2,
    ):
        super().__init__()
        self.backbone = create_timm_backbone(arch, pretrained=pretrained, drop_path_rate=drop_path_rate)
        self.visual_dim = int(self.backbone.num_features)
        self.head = nn.Sequential(
            nn.Dropout(0.3),
            nn.Linear(self.visual_dim, num_classes),
        )

    def forward(self, images: torch.Tensor) -> torch.Tensor:
        return self.head(self.backbone(images))


class SkinMultimodalNet(nn.Module):
    def __init__(
        self,
        arch: str,
        meta_dim: int,
        num_classes: int = 6,
        pretrained: bool = False,
        drop_path_rate: float = 0.2,
        meta_dropout: float = 0.5,
    ):
        super().__init__()
        self.backbone = create_timm_backbone(arch, pretrained=pretrained, drop_path_rate=drop_path_rate)
        self.visual_dim = int(self.backbone.num_features)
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
            nn.Linear(self.visual_dim + 64, num_classes),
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


def _collect_unique_params(modules: list[nn.Module]) -> list[nn.Parameter]:
    params: list[nn.Parameter] = []
    seen: set[int] = set()
    for mod in modules:
        for p in mod.parameters():
            p.requires_grad_(True)
            if id(p) not in seen:
                seen.add(id(p))
                params.append(p)
    return params


def freeze_early_backbone_stages(
    backbone: nn.Module,
    unfreeze_blocks: int = 4,
) -> tuple[list[nn.Parameter], list[nn.Module]]:
    for p in backbone.parameters():
        p.requires_grad_(False)

    if hasattr(backbone, "stages") and isinstance(backbone.stages, (nn.ModuleList, nn.Sequential)) and len(backbone.stages) >= 4:
        frozen_modules: list[nn.Module] = []
        if hasattr(backbone, "stem") and isinstance(backbone.stem, nn.Module):
            frozen_modules.append(backbone.stem)
        frozen_modules.extend(list(backbone.stages)[:2])
        trainable_modules: list[nn.Module] = list(backbone.stages)[2:]
        for attr in ("head", "norm", "fc_norm", "head_norm"):
            mod = getattr(backbone, attr, None)
            if isinstance(mod, nn.Module):
                trainable_modules.append(mod)
        return _collect_unique_params(trainable_modules), frozen_modules

    if hasattr(backbone, "conv_stem") and hasattr(backbone, "blocks") and isinstance(backbone.blocks, (nn.ModuleList, nn.Sequential)):
        mid = max(1, len(backbone.blocks) // 2)
        frozen_modules = []
        for attr in ("conv_stem", "bn1"):
            mod = getattr(backbone, attr, None)
            if isinstance(mod, nn.Module):
                frozen_modules.append(mod)
        frozen_modules.extend(list(backbone.blocks)[:mid])
        trainable_modules = list(backbone.blocks)[mid:]
        for attr in ("conv_head", "bn2", "head"):
            mod = getattr(backbone, attr, None)
            if isinstance(mod, nn.Module):
                trainable_modules.append(mod)
        return _collect_unique_params(trainable_modules), frozen_modules

    if hasattr(backbone, "blocks") and isinstance(backbone.blocks, (nn.ModuleList, nn.Sequential)):
        blocks = list(backbone.blocks)
        cutoff = max(0, len(blocks) - unfreeze_blocks)
        frozen_modules = []
        for attr in ("patch_embed", "pos_drop", "patch_drop", "norm_pre"):
            mod = getattr(backbone, attr, None)
            if isinstance(mod, nn.Module):
                frozen_modules.append(mod)
        frozen_modules.extend(blocks[:cutoff])
        trainable_modules = blocks[cutoff:]
        for attr in ("norm", "fc_norm"):
            mod = getattr(backbone, attr, None)
            if isinstance(mod, nn.Module):
                trainable_modules.append(mod)
        return _collect_unique_params(trainable_modules), frozen_modules

    children = list(backbone.children())
    mid = len(children) // 2
    return _collect_unique_params(children[mid:]), children[:mid]


def set_train_mode_with_frozen_eval(model: nn.Module, frozen_modules: list[nn.Module]) -> None:
    model.train()
    for mod in frozen_modules:
        mod.eval()


class ModelEMA:
    def __init__(self, model: nn.Module, decay: float = 0.995) -> None:
        if not 0.0 < decay < 1.0:
            raise ValueError(f"EMA decay must be in (0, 1), got {decay}")
        self.decay = float(decay)
        self.updates = 0
        self.module = copy.deepcopy(model).eval()
        for p in self.module.parameters():
            p.requires_grad_(False)

    @torch.no_grad()
    def update(self, model: nn.Module) -> None:
        self.updates += 1
        d = min(self.decay, (1.0 + self.updates) / (10.0 + self.updates))
        ema_state = self.module.state_dict()
        src_state = model.state_dict()
        for key, ema_val in ema_state.items():
            src_val = src_state[key].detach()
            if ema_val.dtype.is_floating_point:
                ema_val.mul_(d).add_(src_val, alpha=1.0 - d)
            else:
                ema_val.copy_(src_val)


def build_warmup_cosine_scheduler(
    optimizer: torch.optim.Optimizer,
    total_epochs: int,
    warmup_epochs: int,
    start_factor: float = 0.1,
    min_lr_ratio: float = 1e-3,
) -> torch.optim.lr_scheduler.LambdaLR:
    total_epochs = max(1, int(total_epochs))
    warmup_epochs = max(0, min(int(warmup_epochs), total_epochs))

    def lr_lambda(epoch_idx: int) -> float:
        if warmup_epochs > 0 and epoch_idx < warmup_epochs:
            if warmup_epochs == 1:
                return 1.0
            progress = epoch_idx / float(warmup_epochs - 1)
            return start_factor + (1.0 - start_factor) * progress
        cosine_steps = max(1, total_epochs - warmup_epochs)
        step = min(max(0, epoch_idx - warmup_epochs), cosine_steps)
        cosine = 0.5 * (1.0 + math.cos(math.pi * step / float(cosine_steps)))
        return min_lr_ratio + (1.0 - min_lr_ratio) * cosine

    return torch.optim.lr_scheduler.LambdaLR(optimizer, lr_lambda=lr_lambda)


def build_transforms(
    img_size: int,
    mean: tuple[float, ...],
    std: tuple[float, ...],
    gradual_aug: bool = False,
):
    eval_resize = int(round(img_size / 0.875))
    if gradual_aug:
        train_tf = transforms.Compose([
            transforms.RandomResizedCrop(img_size, scale=(0.8, 1.0), ratio=(0.9, 1.1)),
            transforms.RandomHorizontalFlip(p=0.5),
            transforms.RandomAffine(degrees=15, translate=(0.05, 0.05)),
            transforms.ColorJitter(brightness=0.15, contrast=0.15, saturation=0.12, hue=0.02),
            transforms.ToTensor(),
            transforms.Normalize(mean=mean, std=std),
            transforms.RandomErasing(p=0.15, scale=(0.02, 0.1)),
        ])
    else:
        train_tf = transforms.Compose([
            transforms.RandomResizedCrop(img_size, scale=(0.8, 1.0), ratio=(0.9, 1.1)),
            transforms.RandomHorizontalFlip(p=0.5),
            transforms.RandomVerticalFlip(p=0.5),
            transforms.RandomRotation(degrees=15),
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


def run_visual_epoch(
    model: SkinVisualNet,
    loader: DataLoader,
    criterion,
    optimizer,
    scaler,
    autocast_fn,
    device: torch.device,
    frozen_modules: list[nn.Module] | None = None,
    mixup_alpha: float = 0.0,
    ema: ModelEMA | None = None,
) -> float:
    set_train_mode_with_frozen_eval(model, frozen_modules or [])
    total_loss, total_items = 0.0, 0
    for images, labels in loader:
        images = images.to(device, non_blocking=True)
        labels = labels.to(device, non_blocking=True)
        optimizer.zero_grad(set_to_none=True)
        use_mixup = mixup_alpha > 0.0 and images.size(0) > 1
        if use_mixup:
            lam = float(np.random.beta(mixup_alpha, mixup_alpha))
            perm = torch.randperm(images.size(0), device=device)
            mixed_images = lam * images + (1.0 - lam) * images[perm]
            labels_b = labels[perm]
            with autocast_fn():
                logits = model(mixed_images)
                loss = lam * criterion(logits, labels) + (1.0 - lam) * criterion(logits, labels_b)
        else:
            with autocast_fn():
                logits = model(images)
                loss = criterion(logits, labels)
        scaler.scale(loss).backward()
        scaler.step(optimizer)
        scaler.update()
        if ema is not None:
            ema.update(model)
        total_loss += loss.item() * labels.size(0)
        total_items += labels.size(0)
    return total_loss / max(total_items, 1)


def run_multimodal_epoch(
    model: SkinMultimodalNet,
    loader: DataLoader,
    criterion,
    optimizer,
    scaler,
    autocast_fn,
    device: torch.device,
    frozen_modules: list[nn.Module] | None = None,
    ema: ModelEMA | None = None,
) -> float:
    set_train_mode_with_frozen_eval(model, frozen_modules or [])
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
        if ema is not None:
            ema.update(model)
        total_loss += loss.item() * labels.size(0)
        total_items += labels.size(0)
    return total_loss / max(total_items, 1)


@torch.no_grad()
def evaluate_visual_logits(model: SkinVisualNet, loader: DataLoader, device: torch.device, autocast_fn, tta: bool = False):
    model.eval()
    truth, logits_list = [], []
    for images, labels in loader:
        images = images.to(device, non_blocking=True)
        if tta:
            views = (images, images.flip(-1))
            logit_sum = None
            for view in views:
                with autocast_fn():
                    logits = model(view).float()
                logit_sum = logits if logit_sum is None else (logit_sum + logits)
            logits_list.append((logit_sum / len(views)).cpu())
        else:
            with autocast_fn():
                logits = model(images).float()
            logits_list.append(logits.cpu())
        truth.extend(labels.tolist())
    return truth, torch.cat(logits_list, dim=0)


@torch.no_grad()
def evaluate_multimodal_logits(
    model: SkinMultimodalNet,
    loader: DataLoader,
    device: torch.device,
    autocast_fn,
    tta: bool = False,
    zero_metadata: bool = False,
):
    model.eval()
    truth, logits_list = [], []
    for images, meta, has_meta, labels in loader:
        images = images.to(device, non_blocking=True)
        if zero_metadata:
            meta = torch.zeros_like(meta, device=device)
            has_meta = torch.zeros_like(has_meta, device=device, dtype=torch.bool)
        else:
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


def build_eval_report(truth: list[int], preds: list[int], classes: list[str]) -> dict:
    label_indices = list(range(len(classes)))
    report = classification_report(
        truth, preds, labels=label_indices, target_names=classes, output_dict=True, zero_division=0
    )
    cm = confusion_matrix(truth, preds, labels=label_indices).tolist()
    return {
        "balanced_accuracy": float(balanced_accuracy_score(truth, preds)),
        "ordinary_accuracy": float(accuracy_score(truth, preds)),
        "per_class": {
            cls: {
                "precision": float(report[cls]["precision"]),
                "recall": float(report[cls]["recall"]),
                "f1": float(report[cls]["f1-score"]),
                "support": int(report[cls]["support"]),
            }
            for cls in classes
        },
        "confusion_matrix": cm,
    }


def print_eval_summary(title: str, classes: list[str], eval_data: dict) -> None:
    bal_acc = eval_data["balanced_accuracy"]
    acc = eval_data["ordinary_accuracy"]
    print("\n" + "=" * 82)
    print(f"{title} | Balanced Acc: {bal_acc * 100:.2f}% | Ordinary Acc: {acc * 100:.2f}%")
    print("=" * 82)
    print(f"{'Class':30} {'Precision':>10} {'Recall':>10} {'F1-Score':>10} {'Support':>9}")
    print("-" * 82)
    for cls in classes:
        row = eval_data["per_class"][cls]
        print(
            f"{cls:30} {row['precision'] * 100:9.2f}% {row['recall'] * 100:9.2f}% "
            f"{row['f1'] * 100:9.2f}% {row['support']:9d}"
        )
    print("-" * 82)
    print(f"{len(classes)}x{len(classes)} Confusion Matrix (rows = true class, cols = predicted class):")
    for idx, row_vals in enumerate(eval_data["confusion_matrix"]):
        formatted = " ".join(f"{val:4d}" for val in row_vals)
        print(f"  [{idx}] {classes[idx]:28} -> {formatted}")
    print("=" * 82 + "\n", flush=True)


def check_output_dir(output_dir: Path) -> None:
    if (output_dir / "weights.pt").exists():
        raise ValueError(f"Output directory {output_dir} already contains weights.pt; choose a new --output path")


class TemperatureScaler(nn.Module):
    def __init__(self, init_temp: float = 1.0) -> None:
        super().__init__()
        self.log_temp = nn.Parameter(torch.tensor([math.log(max(init_temp, 0.05))], dtype=torch.float32))

    def temperature(self) -> torch.Tensor:
        return torch.exp(self.log_temp).clamp(min=0.05, max=20.0)

    def forward(self, logits: torch.Tensor) -> torch.Tensor:
        return logits / self.temperature()


def fit_temperature(val_logits: torch.Tensor, val_truth: list[int]) -> tuple[float, float, float]:
    logits = val_logits.detach().float().cpu()
    targets = torch.tensor(val_truth, dtype=torch.long)
    nll_before = float(F.cross_entropy(logits, targets).item())

    scaler = TemperatureScaler(init_temp=1.0)
    optimizer = torch.optim.LBFGS([scaler.log_temp], lr=0.1, max_iter=50, line_search_fn="strong_wolfe")

    def closure():
        optimizer.zero_grad()
        loss = F.cross_entropy(scaler(logits), targets)
        loss.backward()
        return loss

    optimizer.step(closure)
    with torch.no_grad():
        temp_val = float(scaler.temperature().item())
        nll_after = float(F.cross_entropy(logits / temp_val, targets).item())

    if not math.isfinite(nll_after) or nll_after > nll_before:
        adam_scaler = TemperatureScaler(init_temp=1.0)
        adam_opt = torch.optim.Adam([adam_scaler.log_temp], lr=0.05)
        for _ in range(200):
            adam_opt.zero_grad()
            loss = F.cross_entropy(adam_scaler(logits), targets)
            loss.backward()
            adam_opt.step()
        with torch.no_grad():
            cand_temp = float(adam_scaler.temperature().item())
            cand_nll = float(F.cross_entropy(logits / cand_temp, targets).item())
        if math.isfinite(cand_nll) and cand_nll <= nll_before:
            return cand_temp, nll_before, cand_nll
        return 1.0, nll_before, nll_before

    return temp_val, nll_before, nll_after


def compute_ece(probs: torch.Tensor, truth: list[int], n_bins: int = 10) -> float:
    probs_f = probs.detach().float().cpu()
    targets = torch.tensor(truth, dtype=torch.long)
    if len(targets) == 0:
        return 0.0
    confidences, predictions = probs_f.max(dim=1)
    accuracies = predictions.eq(targets).float()
    bin_boundaries = torch.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    total = float(len(targets))
    for idx in range(n_bins):
        low = bin_boundaries[idx]
        high = bin_boundaries[idx + 1]
        if idx == 0:
            in_bin = (confidences >= low) & (confidences <= high)
        else:
            in_bin = (confidences > low) & (confidences <= high)
        count = int(in_bin.sum().item())
        if count > 0:
            avg_conf = float(confidences[in_bin].mean().item())
            avg_acc = float(accuracies[in_bin].mean().item())
            ece += (count / total) * abs(avg_acc - avg_conf)
    return float(ece)


def evaluate_selective_abstention(
    probs: torch.Tensor,
    truth: list[int],
    classes: list[str],
    threshold: float = 0.55,
) -> dict:
    probs_f = probs.detach().float().cpu()
    confidences, predictions = probs_f.max(dim=1)
    total = len(truth)
    accepted_mask = [float(confidences[i].item()) >= threshold for i in range(total)]
    accepted_truth = [truth[i] for i in range(total) if accepted_mask[i]]
    accepted_preds = [int(predictions[i].item()) for i in range(total) if accepted_mask[i]]
    accepted_count = len(accepted_truth)
    abstained_count = total - accepted_count
    coverage = float(accepted_count / total) if total > 0 else 0.0

    if accepted_count == 0:
        selective_acc = None
        selective_bal_acc = None
    else:
        selective_acc = float(accuracy_score(accepted_truth, accepted_preds))
        selective_bal_acc = float(balanced_accuracy_score(accepted_truth, accepted_preds))

    per_class: dict[str, dict] = {}
    for cls_idx, cls_name in enumerate(classes):
        cls_indices = [i for i, y in enumerate(truth) if y == cls_idx]
        cls_total = len(cls_indices)
        cls_accepted = [i for i in cls_indices if accepted_mask[i]]
        cls_abstained = cls_total - len(cls_accepted)
        if len(cls_accepted) == 0:
            cls_sel_recall = None
        else:
            correct = sum(1 for i in cls_accepted if int(predictions[i].item()) == cls_idx)
            cls_sel_recall = float(correct / len(cls_accepted))
        per_class[cls_name] = {
            "total": int(cls_total),
            "accepted": int(len(cls_accepted)),
            "abstained": int(cls_abstained),
            "abstention_rate": float(cls_abstained / cls_total) if cls_total > 0 else 0.0,
            "selective_recall": cls_sel_recall,
        }

    return {
        "threshold": float(threshold),
        "total": int(total),
        "accepted_count": int(accepted_count),
        "abstained_count": int(abstained_count),
        "coverage": coverage,
        "selective_accuracy": selective_acc,
        "selective_balanced_accuracy": selective_bal_acc,
        "per_class_abstention": per_class,
    }


def build_stage2_checkpoint_bundle(
    state_dict: dict[str, torch.Tensor],
    arch: str,
    img_size: int,
    meta_dim: int,
    classes: list[str],
    calibration_temperature: float,
    selected_tau: float,
    abstain_threshold: float,
    log_prior: torch.Tensor,
    taxonomy: str = "6class",
) -> dict:
    return {
        "state_dict": state_dict,
        "taxonomy": str(taxonomy),
        "arch": str(arch),
        "img_size": int(img_size),
        "meta_dim": int(meta_dim),
        "classes": [str(c) for c in classes],
        "calibration_temperature": float(calibration_temperature),
        "selected_tau": float(selected_tau),
        "abstain_threshold": float(abstain_threshold),
        "log_prior": [float(x) for x in log_prior.detach().cpu().tolist()],
    }


def save_split_logits(
    output_path: Path,
    split_name: str,
    taxonomy: str,
    classes: list[str],
    arch: str,
    img_size: int,
    logits: torch.Tensor,
    truth: list[int],
    sha256_list: list[str],
    log_prior: torch.Tensor,
) -> dict:
    payload = {
        "split": str(split_name),
        "taxonomy": str(taxonomy),
        "classes": [str(c) for c in classes],
        "arch": str(arch),
        "img_size": int(img_size),
        "logits": logits.detach().cpu().float(),
        "truth": [int(y) for y in truth],
        "sha256": [str(s) for s in sha256_list],
        "log_prior": [float(x) for x in log_prior.detach().cpu().tolist()],
    }
    torch.save(payload, output_path)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Two-stage 6-class skin training pipeline: Stage 1 curated visual pretraining + Stage 2 SkinDisNet multimodal adaptation"
    )
    parser.add_argument("--curated-dir", type=Path, default=ROOT / "datasets/curated/mediscan_skin_6class_v1")
    parser.add_argument(
        "--skindisnet-manifest",
        type=Path,
        default=ROOT / "datasets/kaggle/skindisnet_3_v1/research_patient_manifest.json",
    )
    parser.add_argument("--metadata-csv", type=Path, default=None)
    parser.add_argument("--taxonomy", choices=SUPPORTED_TAXONOMIES, default="6class")
    parser.add_argument("--exclude-sources", type=str, default=None)
    parser.add_argument("--s1-max-per-class", type=int, default=None)
    parser.add_argument("--arch", choices=SUPPORTED_ARCHS, default="convnext_tiny")
    parser.add_argument("--img-size", type=int, default=None)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--s1-warmup-epochs", type=int, default=3)
    parser.add_argument("--s1-lr-warmup-epochs", type=int, default=5)
    parser.add_argument("--s1-finetune-epochs", type=int, default=30)
    parser.add_argument("--s1-warmup-lr", type=float, default=1e-3)
    parser.add_argument("--s1-backbone-lr", type=float, default=2e-5)
    parser.add_argument("--s1-head-lr", type=float, default=3e-4)
    parser.add_argument("--s1-patience", type=int, default=12)
    parser.add_argument("--ema-decay", type=float, default=0.995)
    parser.add_argument("--mixup-alpha", type=float, default=0.2)
    parser.add_argument("--randaugment", "--gradual-aug", dest="gradual_aug", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--s2-freeze-backbone", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--s2-warmup-epochs", type=int, default=3)
    parser.add_argument("--s2-epochs", type=int, default=25)
    parser.add_argument("--s2-warmup-lr", type=float, default=1e-3)
    parser.add_argument("--s2-backbone-lr", type=float, default=2e-5)
    parser.add_argument("--s2-head-lr", type=float, default=3e-4)
    parser.add_argument("--s2-patience", type=int, default=8)
    parser.add_argument("--meta-dropout", type=float, default=0.5)
    parser.add_argument("--abstain-threshold", type=float, default=0.55)
    parser.add_argument("--unfreeze-blocks", type=int, default=4)
    parser.add_argument("--weight-decay", type=float, default=0.05)
    parser.add_argument("--drop-path-rate", type=float, default=0.2)
    parser.add_argument("--num-workers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=ROOT / "models/research/skindisnet-v4-twostage")
    args = parser.parse_args()

    is_dinov2 = "dinov2" in args.arch or "vit" in args.arch
    if args.img_size is not None:
        img_size = args.img_size
    elif "_384" in args.arch:
        img_size = 384
    elif is_dinov2:
        img_size = 280
    else:
        img_size = 288
    if "patch14" in args.arch and img_size % 14 != 0:
        raise ValueError(f"--img-size must be divisible by 14 for {args.arch}, got {img_size}")
    excluded_sources = parse_exclude_sources(args.exclude_sources)
    if args.s1_warmup_epochs < 0 or args.s1_finetune_epochs < 1 or args.s1_lr_warmup_epochs < 0:
        raise ValueError("--s1-finetune-epochs must be >= 1 and warmup epochs >= 0")
    if args.s2_warmup_epochs < 0 or args.s2_epochs < 1:
        raise ValueError("--s2-epochs must be >= 1 and --s2-warmup-epochs >= 0")
    if not 0.0 <= args.meta_dropout <= 1.0:
        raise ValueError("--meta-dropout must be in [0.0, 1.0]")
    if not (args.ema_decay == 0.0 or 0.0 < args.ema_decay < 1.0):
        raise ValueError("--ema-decay must be 0.0 or in (0.0, 1.0)")
    if args.mixup_alpha < 0.0:
        raise ValueError("--mixup-alpha must be >= 0.0")
    if not 0.0 <= args.abstain_threshold <= 1.0:
        raise ValueError("--abstain-threshold must be in [0.0, 1.0]")

    check_output_dir(args.output)
    seed_everything(args.seed)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    gpu_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "CPU"
    print(
        f"Device: {device} ({gpu_name}) | Arch: {args.arch} | img_size={img_size} | "
        f"s1_warmup={args.s1_warmup_epochs} s1_lr_warmup={args.s1_lr_warmup_epochs} s1_ft={args.s1_finetune_epochs} | "
        f"ema={args.ema_decay} mixup={args.mixup_alpha} gradual_aug={args.gradual_aug} | "
        f"s2_freeze_backbone={args.s2_freeze_backbone} s2_ft={args.s2_epochs} abstain={args.abstain_threshold}",
        flush=True,
    )

    curated_splits = load_curated_manifest(args.curated_dir, taxonomy=args.taxonomy, exclude_sources=excluded_sources)
    s1_train_rows, s1_capped_dropped = apply_stage1_class_cap(
        curated_splits["train"], max_per_class=args.s1_max_per_class, seed=args.seed
    )
    csv_path = args.metadata_csv or (args.skindisnet_manifest.parent / "raw/SkinDisNet_3/SkinDisNet_Metadata.csv")
    metadata_lookup, col_map = load_metadata_lookup(csv_path)
    sha_index = build_skindisnet_sha256_index(args.skindisnet_manifest, metadata_lookup)
    stage2_splits = join_skindisnet_splits(curated_splits, sha_index, taxonomy=args.taxonomy)
    encoded_meta, preprocessor_spec = fit_and_transform_metadata(stage2_splits)
    meta_dim = preprocessor_spec["meta_dim"]
    classes = list(get_taxonomy_classes(args.taxonomy))

    s1_source_counts = dict(sorted(Counter(r["source_dataset"] for r in s1_train_rows).items()))
    print(
        f"Stage 1 train={len(s1_train_rows)} {s1_source_counts} (s1_max_per_class={args.s1_max_per_class}) | "
        f"Stage 2 SkinDisNet train={len(stage2_splits['train'])} | "
        f"val={len(stage2_splits['val'])} (untouched) | test={len(stage2_splits['test'])} (untouched) | "
        f"meta_dim={meta_dim}",
        flush=True,
    )

    s1_model = SkinVisualNet(
        arch=args.arch,
        num_classes=len(classes),
        pretrained=True,
        drop_path_rate=args.drop_path_rate,
    )
    data_cfg = timm.data.resolve_model_data_config(s1_model.backbone)
    mean, std = tuple(data_cfg["mean"]), tuple(data_cfg["std"])
    s1_model = s1_model.to(device)

    s1_train_tf, eval_tf = build_transforms(img_size, mean, std, gradual_aug=args.gradual_aug)
    s2_train_tf, _ = build_transforms(img_size, mean, std, gradual_aug=False)
    pin = device.type == "cuda"
    criterion = nn.CrossEntropyLoss(label_smoothing=0.05)
    scaler, autocast_fn = make_amp(device)

    s1_train_ds = SkinImageDataset(s1_train_rows, classes, s1_train_tf)
    s1_val_ds = SkinImageDataset(curated_splits["val"], classes, eval_tf)
    s1_test_ds = SkinImageDataset(curated_splits["test"], classes, eval_tf)

    s1_train_labels = [classes.index(r["label"]) for r in s1_train_rows]
    s1_train_loader = make_balanced_loader(s1_train_ds, s1_train_labels, len(classes), args.batch_size, args.num_workers, pin)
    s1_val_loader = DataLoader(s1_val_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin)
    s1_test_loader = DataLoader(s1_test_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin)

    args.output.mkdir(parents=True, exist_ok=True)
    stage1_ckpt_path = args.output / "stage1_backbone.pt"
    stage2_ckpt_path = args.output / "weights.pt"
    preprocessor_path = args.output / "metadata_preprocessor.json"
    preprocessor_path.write_text(json.dumps(preprocessor_spec, indent=2), encoding="utf-8")

    history: list[dict] = []
    best_s1_val_bal = -1.0
    best_s1_epoch = 0

    def save_stage1_ckpt(model_ref: SkinVisualNet, epoch_idx: int, val_bal: float) -> None:
        torch.save(
            {
                "arch": str(args.arch),
                "img_size": int(img_size),
                "epoch": int(epoch_idx),
                "val_balanced_accuracy": float(val_bal),
                "backbone": model_ref.backbone.state_dict(),
                "head": model_ref.head.state_dict(),
            },
            stage1_ckpt_path,
        )

    if args.s1_warmup_epochs > 0:
        print(f"==> Stage 1 Warmup: Frozen backbone ({args.s1_warmup_epochs} epochs, lr={args.s1_warmup_lr})...", flush=True)
        for p in s1_model.backbone.parameters():
            p.requires_grad_(False)
        for p in s1_model.head.parameters():
            p.requires_grad_(True)
        s1_warmup_opt = torch.optim.AdamW(s1_model.head.parameters(), lr=args.s1_warmup_lr, weight_decay=args.weight_decay)
        for epoch in range(1, args.s1_warmup_epochs + 1):
            train_loss = run_visual_epoch(
                s1_model, s1_train_loader, criterion, s1_warmup_opt, scaler, autocast_fn, device, frozen_modules=[s1_model.backbone]
            )
            val_truth, val_logits = evaluate_visual_logits(s1_model, s1_val_loader, device, autocast_fn, tta=False)
            val_bal = float(balanced_accuracy_score(val_truth, val_logits.argmax(dim=1).tolist()))
            history.append({"stage": "stage1_warmup", "epoch": epoch, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
            if val_bal > best_s1_val_bal:
                best_s1_val_bal, best_s1_epoch = val_bal, epoch
                save_stage1_ckpt(s1_model, epoch, val_bal)
            print(f"[S1 Warmup {epoch}/{args.s1_warmup_epochs}] loss={train_loss:.4f} | val_bal_acc={val_bal * 100:.2f}%", flush=True)

    for p in s1_model.parameters():
        p.requires_grad_(True)
    s1_ema = ModelEMA(s1_model, decay=args.ema_decay) if args.ema_decay > 0.0 else None
    print(
        f"==> Stage 1 Fine-tune: {args.arch} across all curated sources "
        f"(up to {args.s1_finetune_epochs} epochs, lr_warmup={args.s1_lr_warmup_epochs}, "
        f"backbone_lr={args.s1_backbone_lr}, head_lr={args.s1_head_lr}, ema={args.ema_decay}, "
        f"mixup={args.mixup_alpha}, patience={args.s1_patience})...",
        flush=True,
    )
    s1_opt = torch.optim.AdamW(
        [
            {"params": list(s1_model.backbone.parameters()), "lr": args.s1_backbone_lr},
            {"params": list(s1_model.head.parameters()), "lr": args.s1_head_lr},
        ],
        weight_decay=args.weight_decay,
    )
    s1_sched = build_warmup_cosine_scheduler(
        s1_opt,
        total_epochs=args.s1_finetune_epochs,
        warmup_epochs=args.s1_lr_warmup_epochs,
        start_factor=0.1,
    )
    s1_stale = 0

    for step in range(1, args.s1_finetune_epochs + 1):
        global_epoch = args.s1_warmup_epochs + step
        train_loss = run_visual_epoch(
            s1_model,
            s1_train_loader,
            criterion,
            s1_opt,
            scaler,
            autocast_fn,
            device,
            mixup_alpha=args.mixup_alpha,
            ema=s1_ema,
        )
        s1_sched.step()
        eval_model = s1_ema.module if s1_ema is not None else s1_model
        val_truth, val_logits = evaluate_visual_logits(eval_model, s1_val_loader, device, autocast_fn, tta=False)
        val_bal = float(balanced_accuracy_score(val_truth, val_logits.argmax(dim=1).tolist()))
        history.append({"stage": "stage1_finetune", "epoch": global_epoch, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
        marker = ""
        if val_bal > best_s1_val_bal:
            best_s1_val_bal, best_s1_epoch, s1_stale = val_bal, global_epoch, 0
            save_stage1_ckpt(eval_model, global_epoch, val_bal)
            marker = " *best*"
        else:
            s1_stale += 1
        print(f"[S1 Finetune {step}/{args.s1_finetune_epochs}] loss={train_loss:.4f} | val_bal_acc={val_bal * 100:.2f}%{marker}", flush=True)
        if s1_stale >= args.s1_patience:
            print(f"Stage 1 early stopping after {s1_stale} epochs without val improvement.", flush=True)
            break

    s1_bundle = torch.load(stage1_ckpt_path, map_location=device, weights_only=True)
    s1_model.backbone.load_state_dict(s1_bundle["backbone"], strict=True)
    s1_model.head.load_state_dict(s1_bundle["head"], strict=True)
    s1_val_truth, s1_val_logits = evaluate_visual_logits(s1_model, s1_val_loader, device, autocast_fn, tta=True)
    s1_test_truth, s1_test_logits = evaluate_visual_logits(s1_model, s1_test_loader, device, autocast_fn, tta=True)
    s1_val_report = build_eval_report(s1_val_truth, s1_val_logits.argmax(dim=1).tolist(), classes)
    s1_test_report = build_eval_report(s1_test_truth, s1_test_logits.argmax(dim=1).tolist(), classes)
    print_eval_summary("STAGE 1 HELD-OUT TEST (Image-Only, 2-View TTA)", classes, s1_test_report)

    del s1_model
    del s1_ema
    if device.type == "cuda":
        torch.cuda.empty_cache()

    s2_train_ds = SkinMultimodalDataset(stage2_splits["train"], encoded_meta["train"], classes, s2_train_tf)
    s2_val_ds = SkinMultimodalDataset(stage2_splits["val"], encoded_meta["val"], classes, eval_tf)
    s2_test_ds = SkinMultimodalDataset(stage2_splits["test"], encoded_meta["test"], classes, eval_tf)

    s2_train_labels = [classes.index(r["label"]) for r in stage2_splits["train"]]
    s2_counts = torch.bincount(torch.tensor(s2_train_labels, dtype=torch.long), minlength=len(classes)).float()
    s2_class_priors = s2_counts / s2_counts.sum().clamp_min(1.0)
    s2_log_prior = torch.log(s2_class_priors.clamp_min(1e-12))

    s2_train_loader = make_balanced_loader(s2_train_ds, s2_train_labels, len(classes), args.batch_size, args.num_workers, pin)
    s2_val_loader = DataLoader(s2_val_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin)
    s2_test_loader = DataLoader(s2_test_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin)

    s2_model = SkinMultimodalNet(
        arch=args.arch,
        meta_dim=meta_dim,
        num_classes=len(classes),
        pretrained=False,
        drop_path_rate=args.drop_path_rate,
        meta_dropout=args.meta_dropout,
    )
    s2_model.backbone.load_state_dict(s1_bundle["backbone"], strict=True)
    s2_model = s2_model.to(device)

    head_params = list(s2_model.meta_mlp.parameters()) + list(s2_model.fusion_head.parameters())
    best_s2_val_bal = -1.0
    best_s2_epoch = 0
    best_s2_state: dict[str, torch.Tensor] | None = None

    if args.s2_freeze_backbone:
        for p in s2_model.backbone.parameters():
            p.requires_grad_(False)
        for p in head_params:
            p.requires_grad_(True)
        frozen_backbone_modules = [s2_model.backbone]
        s2_ema = ModelEMA(s2_model, decay=args.ema_decay) if args.ema_decay > 0.0 else None
        print(
            f"==> Stage 2 Multimodal Adaptation (Frozen Backbone): SkinDisNet train (n={len(stage2_splits['train'])}) "
            f"(up to {args.s2_epochs} epochs, head_lr={args.s2_head_lr}, ema={args.ema_decay}, patience={args.s2_patience})...",
            flush=True,
        )
        s2_opt = torch.optim.AdamW(head_params, lr=args.s2_head_lr, weight_decay=args.weight_decay)
        s2_sched = torch.optim.lr_scheduler.CosineAnnealingLR(s2_opt, T_max=args.s2_epochs, eta_min=1e-6)
        s2_stale = 0
        for step in range(1, args.s2_epochs + 1):
            train_loss = run_multimodal_epoch(
                s2_model, s2_train_loader, criterion, s2_opt, scaler, autocast_fn, device, frozen_modules=frozen_backbone_modules, ema=s2_ema
            )
            s2_sched.step()
            eval_model = s2_ema.module if s2_ema is not None else s2_model
            val_truth, val_logits = evaluate_multimodal_logits(eval_model, s2_val_loader, device, autocast_fn, tta=False)
            val_bal = float(balanced_accuracy_score(val_truth, val_logits.argmax(dim=1).tolist()))
            history.append({"stage": "stage2_frozen_backbone", "epoch": step, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
            marker = ""
            if val_bal > best_s2_val_bal:
                best_s2_val_bal, best_s2_epoch, s2_stale = val_bal, step, 0
                best_s2_state = {k: v.detach().cpu().clone() for k, v in eval_model.state_dict().items()}
                marker = " *best*"
            else:
                s2_stale += 1
            print(f"[S2 Frozen {step}/{args.s2_epochs}] loss={train_loss:.4f} | val_bal_acc={val_bal * 100:.2f}%{marker}", flush=True)
            if s2_stale >= args.s2_patience:
                print(f"Stage 2 early stopping after {s2_stale} epochs without val improvement.", flush=True)
                break
    else:
        if args.s2_warmup_epochs > 0:
            print(f"==> Stage 2 Warmup: Frozen Stage 1 backbone ({args.s2_warmup_epochs} epochs, lr={args.s2_warmup_lr})...", flush=True)
            for p in s2_model.backbone.parameters():
                p.requires_grad_(False)
            for p in head_params:
                p.requires_grad_(True)
            s2_warmup_opt = torch.optim.AdamW(head_params, lr=args.s2_warmup_lr, weight_decay=args.weight_decay)
            for epoch in range(1, args.s2_warmup_epochs + 1):
                train_loss = run_multimodal_epoch(
                    s2_model, s2_train_loader, criterion, s2_warmup_opt, scaler, autocast_fn, device, frozen_modules=[s2_model.backbone]
                )
                val_truth, val_logits = evaluate_multimodal_logits(s2_model, s2_val_loader, device, autocast_fn, tta=False)
                val_bal = float(balanced_accuracy_score(val_truth, val_logits.argmax(dim=1).tolist()))
                history.append({"stage": "stage2_warmup", "epoch": epoch, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
                if val_bal > best_s2_val_bal:
                    best_s2_val_bal, best_s2_epoch = val_bal, epoch
                    best_s2_state = {k: v.detach().cpu().clone() for k, v in s2_model.state_dict().items()}
                print(f"[S2 Warmup {epoch}/{args.s2_warmup_epochs}] loss={train_loss:.4f} | val_bal_acc={val_bal * 100:.2f}%", flush=True)

        unfrozen_backbone_params, frozen_backbone_modules = freeze_early_backbone_stages(
            s2_model.backbone, unfreeze_blocks=args.unfreeze_blocks
        )
        for p in head_params:
            p.requires_grad_(True)
        s2_ema = ModelEMA(s2_model, decay=args.ema_decay) if args.ema_decay > 0.0 else None

        print(
            f"==> Stage 2 Multimodal Adaptation (Partial Unfreeze): SkinDisNet train (n={len(stage2_splits['train'])}) "
            f"(up to {args.s2_epochs} epochs, backbone_lr={args.s2_backbone_lr}, head_lr={args.s2_head_lr}, "
            f"frozen_modules={len(frozen_backbone_modules)}, ema={args.ema_decay}, patience={args.s2_patience})...",
            flush=True,
        )
        s2_opt = torch.optim.AdamW(
            [
                {"params": unfrozen_backbone_params, "lr": args.s2_backbone_lr},
                {"params": head_params, "lr": args.s2_head_lr},
            ],
            weight_decay=args.weight_decay,
        )
        s2_sched = torch.optim.lr_scheduler.CosineAnnealingLR(s2_opt, T_max=args.s2_epochs, eta_min=1e-6)
        s2_stale = 0

        for step in range(1, args.s2_epochs + 1):
            global_epoch = args.s2_warmup_epochs + step
            train_loss = run_multimodal_epoch(
                s2_model, s2_train_loader, criterion, s2_opt, scaler, autocast_fn, device, frozen_modules=frozen_backbone_modules, ema=s2_ema
            )
            s2_sched.step()
            eval_model = s2_ema.module if s2_ema is not None else s2_model
            val_truth, val_logits = evaluate_multimodal_logits(eval_model, s2_val_loader, device, autocast_fn, tta=False)
            val_bal = float(balanced_accuracy_score(val_truth, val_logits.argmax(dim=1).tolist()))
            history.append({"stage": "stage2_finetune", "epoch": global_epoch, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
            marker = ""
            if val_bal > best_s2_val_bal:
                best_s2_val_bal, best_s2_epoch, s2_stale = val_bal, global_epoch, 0
                best_s2_state = {k: v.detach().cpu().clone() for k, v in eval_model.state_dict().items()}
                marker = " *best*"
            else:
                s2_stale += 1
            print(f"[S2 Finetune {step}/{args.s2_epochs}] loss={train_loss:.4f} | val_bal_acc={val_bal * 100:.2f}%{marker}", flush=True)
            if s2_stale >= args.s2_patience:
                print(f"Stage 2 early stopping after {s2_stale} epochs without val improvement.", flush=True)
                break

    assert best_s2_state is not None
    s2_model.load_state_dict(best_s2_state, strict=True)
    s2_val_truth, s2_val_logits = evaluate_multimodal_logits(s2_model, s2_val_loader, device, autocast_fn, tta=True, zero_metadata=False)
    s2_test_truth, s2_test_logits_real = evaluate_multimodal_logits(s2_model, s2_test_loader, device, autocast_fn, tta=True, zero_metadata=False)
    s2_test_truth_zero, s2_test_logits_zero = evaluate_multimodal_logits(s2_model, s2_test_loader, device, autocast_fn, tta=True, zero_metadata=True)

    tau_grid = (0.0, 0.25, 0.5, 0.75, 1.0)
    best_tau, tau_sweep = tune_logit_adjustment_tau(s2_val_truth, s2_val_logits, s2_log_prior, tau_grid=tau_grid)
    print(
        "Validation Logit Adjustment sweep: "
        + ", ".join(f"tau={row['tau']:.2f}->{row['val_balanced_accuracy'] * 100:.2f}%" for row in tau_sweep)
        + f" | selected tau={best_tau:.2f}",
        flush=True,
    )

    s2_val_logits_adj = s2_val_logits - best_tau * s2_log_prior
    s2_test_logits_real_adj = s2_test_logits_real - best_tau * s2_log_prior
    s2_test_logits_zero_adj = s2_test_logits_zero - best_tau * s2_log_prior

    cal_temp, val_nll_before, val_nll_after = fit_temperature(s2_val_logits_adj, s2_val_truth)
    val_ece_before = compute_ece(F.softmax(s2_val_logits_adj, dim=1), s2_val_truth, n_bins=10)
    val_ece_after = compute_ece(F.softmax(s2_val_logits_adj / cal_temp, dim=1), s2_val_truth, n_bins=10)

    test_real_probs_before = F.softmax(s2_test_logits_real_adj, dim=1)
    test_real_probs_after = F.softmax(s2_test_logits_real_adj / cal_temp, dim=1)
    test_real_ece_before = compute_ece(test_real_probs_before, s2_test_truth, n_bins=10)
    test_real_ece_after = compute_ece(test_real_probs_after, s2_test_truth, n_bins=10)
    test_real_abstention = evaluate_selective_abstention(
        test_real_probs_after, s2_test_truth, classes, threshold=args.abstain_threshold
    )

    test_zero_probs_before = F.softmax(s2_test_logits_zero_adj, dim=1)
    test_zero_probs_after = F.softmax(s2_test_logits_zero_adj / cal_temp, dim=1)
    test_zero_ece_before = compute_ece(test_zero_probs_before, s2_test_truth_zero, n_bins=10)
    test_zero_ece_after = compute_ece(test_zero_probs_after, s2_test_truth_zero, n_bins=10)
    test_zero_abstention = evaluate_selective_abstention(
        test_zero_probs_after, s2_test_truth_zero, classes, threshold=args.abstain_threshold
    )

    stage2_bundle = build_stage2_checkpoint_bundle(
        state_dict=best_s2_state,
        arch=args.arch,
        img_size=img_size,
        meta_dim=meta_dim,
        classes=classes,
        calibration_temperature=cal_temp,
        selected_tau=best_tau,
        abstain_threshold=args.abstain_threshold,
        log_prior=s2_log_prior,
        taxonomy=args.taxonomy,
    )
    torch.save(stage2_bundle, stage2_ckpt_path)

    save_split_logits(
        output_path=args.output / "val_logits.pt",
        split_name="val",
        taxonomy=args.taxonomy,
        classes=classes,
        arch=args.arch,
        img_size=img_size,
        logits=s2_val_logits,
        truth=s2_val_truth,
        sha256_list=[r["sha256"] for r in stage2_splits["val"]],
        log_prior=s2_log_prior,
    )
    save_split_logits(
        output_path=args.output / "test_logits.pt",
        split_name="test",
        taxonomy=args.taxonomy,
        classes=classes,
        arch=args.arch,
        img_size=img_size,
        logits=s2_test_logits_real,
        truth=s2_test_truth,
        sha256_list=[r["sha256"] for r in stage2_splits["test"]],
        log_prior=s2_log_prior,
    )

    s2_val_raw_report = build_eval_report(s2_val_truth, s2_val_logits.argmax(dim=1).tolist(), classes)
    s2_val_adj_report = build_eval_report(s2_val_truth, s2_val_logits_adj.argmax(dim=1).tolist(), classes)

    s2_test_real_raw = build_eval_report(s2_test_truth, s2_test_logits_real.argmax(dim=1).tolist(), classes)
    s2_test_real_adj = build_eval_report(s2_test_truth, s2_test_logits_real_adj.argmax(dim=1).tolist(), classes)
    s2_test_zero_raw = build_eval_report(s2_test_truth_zero, s2_test_logits_zero.argmax(dim=1).tolist(), classes)
    s2_test_zero_adj = build_eval_report(s2_test_truth_zero, s2_test_logits_zero_adj.argmax(dim=1).tolist(), classes)

    print_eval_summary("STAGE 2 HELD-OUT TEST (Real Metadata, Raw 2-View TTA)", classes, s2_test_real_raw)
    print_eval_summary(f"STAGE 2 HELD-OUT TEST (Real Metadata, Logit-Adjusted tau={best_tau:.2f})", classes, s2_test_real_adj)
    print_eval_summary("STAGE 2 HELD-OUT TEST ABLATION (Zeroed Metadata, Raw 2-View TTA)", classes, s2_test_zero_raw)
    print_eval_summary(f"STAGE 2 HELD-OUT TEST ABLATION (Zeroed Metadata, Logit-Adjusted tau={best_tau:.2f})", classes, s2_test_zero_adj)
    sel_acc_str = (
        f"{test_real_abstention['selective_accuracy'] * 100:.2f}%"
        if test_real_abstention["selective_accuracy"] is not None
        else "N/A"
    )
    print(
        f"Calibration (Val-fitted T={cal_temp:.4f}) | Val NLL: {val_nll_before:.4f} -> {val_nll_after:.4f} | "
        f"Val ECE: {val_ece_before:.4f} -> {val_ece_after:.4f} | "
        f"Test ECE: {test_real_ece_before:.4f} -> {test_real_ece_after:.4f} | "
        f"Abstain@{args.abstain_threshold:.2f}: coverage={test_real_abstention['coverage'] * 100:.2f}% "
        f"({test_real_abstention['accepted_count']}/{test_real_abstention['total']}), selective_acc={sel_acc_str}",
        flush=True,
    )

    (args.output / "training_history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")

    model_card = {
        "model_family": "skindisnet-v4-twostage",
        "taxonomy": args.taxonomy,
        "excluded_sources": sorted(excluded_sources),
        "clinical_approved": False,
        "commercial_release_allowed": False,
        "arch": args.arch,
        "img_size": img_size,
        "classes": classes,
        "meta_dim": meta_dim,
        "meta_dropout": args.meta_dropout,
        "ema_decay": args.ema_decay,
        "mixup_alpha": args.mixup_alpha,
        "gradual_aug": args.gradual_aug,
        "s1_lr_warmup_epochs": args.s1_lr_warmup_epochs,
        "s2_freeze_backbone": args.s2_freeze_backbone,
        "calibration_temperature": cal_temp,
        "abstain_threshold": args.abstain_threshold,
        "metadata_columns": col_map,
        "curated_dir": str(args.curated_dir),
        "skindisnet_manifest": str(args.skindisnet_manifest),
        "stage1_train_count": len(s1_train_rows),
        "stage1_train_sources": s1_source_counts,
        "s1_max_per_class": args.s1_max_per_class,
        "s1_capped_dropped_by_class": s1_capped_dropped,
        "stage2_train_count": len(stage2_splits["train"]),
        "val_count": len(stage2_splits["val"]),
        "test_count": len(stage2_splits["test"]),
        "stage1_best_epoch": best_s1_epoch,
        "stage1_best_val_balanced_accuracy": best_s1_val_bal,
        "stage2_best_epoch": best_s2_epoch,
        "stage2_best_val_balanced_accuracy": best_s2_val_bal,
        "logit_adjustment": {
            "tau_grid": list(tau_grid),
            "selected_tau": best_tau,
            "val_sweep": tau_sweep,
            "stage2_train_class_priors": {cls: float(s2_class_priors[i]) for i, cls in enumerate(classes)},
        },
        "calibration": {
            "fitted_on_split": "val",
            "calibration_temperature": cal_temp,
            "val_nll_before": val_nll_before,
            "val_nll_after": val_nll_after,
            "val_ece_before": val_ece_before,
            "val_ece_after": val_ece_after,
            "test_real_metadata_ece_before": test_real_ece_before,
            "test_real_metadata_ece_after": test_real_ece_after,
            "test_zeroed_metadata_ece_before": test_zero_ece_before,
            "test_zeroed_metadata_ece_after": test_zero_ece_after,
            "n_bins": 10,
        },
        "selective_abstention": {
            "test_real_metadata": test_real_abstention,
            "test_zeroed_metadata": test_zero_abstention,
        },
        "validation_reports": {
            "stage1_image_only_val": s1_val_report,
            "stage2_multimodal_real_metadata_val_raw": s2_val_raw_report,
            "stage2_multimodal_real_metadata_val_adjusted": s2_val_adj_report,
        },
        "held_out_test_reports": {
            "stage1_image_only_test": s1_test_report,
            "stage2_multimodal_real_metadata_test": {
                "raw": s2_test_real_raw,
                "logit_adjusted": s2_test_real_adj,
            },
            "stage2_multimodal_zeroed_metadata_test": {
                "raw": s2_test_zero_raw,
                "logit_adjusted": s2_test_zero_adj,
            },
        },
        "artifacts": {
            "stage1_backbone": "stage1_backbone.pt",
            "stage2_weights": "weights.pt",
            "val_logits": "val_logits.pt",
            "test_logits": "test_logits.pt",
            "metadata_preprocessor": "metadata_preprocessor.json",
            "training_history": "training_history.json",
            "model_card": "model_card.json",
        },
    }
    (args.output / "model_card.json").write_text(json.dumps(model_card, indent=2), encoding="utf-8")
    print(f"Saved two-stage artifacts to {args.output}", flush=True)


if __name__ == "__main__":
    main()
