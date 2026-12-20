import argparse
import csv
import hashlib
import json
import random
import re
import shutil
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
MAX_PIXELS = 25_000_000
MIN_SIDE = 128
MIN_ASPECT = 0.33
MAX_ASPECT = 3.0
MIN_CHANNEL_STD = 5.0
DEFAULT_HAMMING_RADIUS = 6

CANONICAL_CLASSES = (
    "Atopic Dermatitis (AD)",
    "Contact Dermatitis (CD)",
    "Eczema (EC)",
    "Scabies (SC)",
    "Seborrheic Dermatitis (SD)",
    "Tinea Corporis (TC)",
)

CLASS_ALIASES = {
    "ad": "Atopic Dermatitis (AD)",
    "atopic dermatitis": "Atopic Dermatitis (AD)",
    "atopic dermatitis (ad)": "Atopic Dermatitis (AD)",
    "cd": "Contact Dermatitis (CD)",
    "contact dermatitis": "Contact Dermatitis (CD)",
    "contact dermatitis (cd)": "Contact Dermatitis (CD)",
    "ec": "Eczema (EC)",
    "eczema": "Eczema (EC)",
    "eczema (ec)": "Eczema (EC)",
    "sc": "Scabies (SC)",
    "scabies": "Scabies (SC)",
    "scabies (sc)": "Scabies (SC)",
    "sd": "Seborrheic Dermatitis (SD)",
    "seborrheic dermatitis": "Seborrheic Dermatitis (SD)",
    "seborrheic dermatitis (sd)": "Seborrheic Dermatitis (SD)",
    "tc": "Tinea Corporis (TC)",
    "tinea": "Tinea Corporis (TC)",
    "tinea corporis": "Tinea Corporis (TC)",
    "tinea corporis (tc)": "Tinea Corporis (TC)",
    "ringworm": "Tinea Corporis (TC)",
}


@dataclass(frozen=True)
class RawSample:
    path: Path
    canonical_class: str
    source_dataset: str
    license_tag: str
    split: str | None = None


@dataclass(frozen=True)
class AuditedSample:
    sample: RawSample
    sha256: str
    dhash_int: int
    dhash_hex: str
    width: int
    height: int


def resolve_canonical_class(raw_name: str) -> str:
    key = " ".join(raw_name.strip().lower().split())
    if key in CLASS_ALIASES:
        return CLASS_ALIASES[key]
    raise ValueError(f"Unknown canonical skin class: {raw_name!r}")


def is_augmented_path(path: Path, base_dir: Path) -> bool:
    rel = path.resolve().relative_to(base_dir.resolve())
    return any("augment" in part.lower() for part in rel.parts)


def compute_dhash(rgb_image: Image.Image) -> int:
    gray = np.asarray(rgb_image.convert("L").resize((9, 8), Image.Resampling.LANCZOS), dtype=np.int16)
    diff = gray[:, 1:] > gray[:, :-1]
    bits = 0
    for flag in diff.reshape(-1):
        bits = (bits << 1) | int(bool(flag))
    return bits


class DHashIndex:
    def __init__(self) -> None:
        self._root: list | None = None

    def add(self, value: int) -> None:
        if self._root is None:
            self._root = [value, {}]
            return
        node = self._root
        while True:
            dist = (value ^ node[0]).bit_count()
            if dist == 0:
                return
            children = node[1]
            if dist not in children:
                children[dist] = [value, {}]
                return
            node = children[dist]

    def has_match(self, value: int, max_distance: int = DEFAULT_HAMMING_RADIUS) -> bool:
        if self._root is None:
            return False
        stack = [self._root]
        while stack:
            node = stack.pop()
            dist = (value ^ node[0]).bit_count()
            if dist <= max_distance:
                return True
            low = dist - max_distance
            high = dist + max_distance
            for edge, child in node[1].items():
                if low <= edge <= high:
                    stack.append(child)
        return False


def decode_and_check_quality(path: Path) -> tuple[Image.Image, str, int, int, int] | tuple[None, str]:
    try:
        raw_bytes = path.read_bytes()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        with Image.open(path) as img:
            if img.width * img.height > MAX_PIXELS:
                return None, "exceeds_pixel_budget"
            rgb = ImageOps.exif_transpose(img).convert("RGB")
    except Exception:
        return None, "unreadable_image"

    width, height = rgb.size
    if min(width, height) < MIN_SIDE:
        return None, "below_min_resolution"
    aspect = width / float(height)
    if aspect > MAX_ASPECT or aspect < MIN_ASPECT:
        return None, "extreme_aspect_ratio"
    arr = np.asarray(rgb, dtype=np.float32)
    if float(arr.std(axis=(0, 1)).max()) < MIN_CHANNEL_STD:
        return None, "near_monochrome"
    dhash_int = compute_dhash(rgb)
    return rgb, digest, dhash_int, width, height


def load_skindisnet_adapter(manifest_path: Path) -> tuple[list[RawSample], dict[str, int]]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    base_dir = manifest_path.parent.resolve()
    samples: list[RawSample] = []
    for row in manifest["records"]:
        split = row.get("split")
        if split not in {"train", "val", "test"}:
            raise ValueError(f"Invalid SkinDisNet split assignment: {split!r}")
        img_path = (base_dir / row["path"]).resolve()
        if not img_path.is_relative_to(base_dir) or not img_path.is_file():
            raise ValueError(f"Missing or unsafe SkinDisNet image path: {row.get('path')}")
        samples.append(
            RawSample(
                path=img_path,
                canonical_class=resolve_canonical_class(row["label"]),
                source_dataset="skindisnet",
                license_tag="CC BY-NC 4.0",
                split=split,
            )
        )
    return samples, {"augmented_rejected": 0, "ignored_class": 0}


def load_figshare_ringworm_scabies_adapter(root_dir: Path) -> tuple[list[RawSample], dict[str, int]]:
    samples: list[RawSample] = []
    stats = {"augmented_rejected": 0, "ignored_class": 0}
    for img_path in sorted(p for p in root_dir.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS):
        if is_augmented_path(img_path, root_dir):
            stats["augmented_rejected"] += 1
            continue
        folder = img_path.parent.name.lower()
        if "normal" in folder:
            stats["ignored_class"] += 1
            continue
        if "ringworm" in folder or "tinea" in folder:
            target_cls = "Tinea Corporis (TC)"
        elif "scabies" in folder:
            target_cls = "Scabies (SC)"
        else:
            stats["ignored_class"] += 1
            continue
        samples.append(RawSample(img_path.resolve(), target_cls, "figshare_ringworm_scabies", "CC BY 4.0"))
    return samples, stats


def load_mendeley_scabies_v2_adapter(root_dir: Path) -> tuple[list[RawSample], dict[str, int]]:
    samples: list[RawSample] = []
    stats = {"augmented_rejected": 0, "ignored_class": 0}
    resolved_root = root_dir.resolve()
    for img_path in sorted(p for p in resolved_root.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS):
        rel_parts = [part.lower() for part in img_path.relative_to(resolved_root).parts]
        if any("augment" in part for part in rel_parts):
            stats["augmented_rejected"] += 1
            continue
        if any("scab_original" in part for part in rel_parts):
            samples.append(RawSample(img_path, "Scabies (SC)", "mendeley_scabies_v2", "CC BY 4.0"))
        else:
            stats["ignored_class"] += 1
    return samples, stats


def load_mendeley_eczema_severity_adapter(root_dir: Path) -> tuple[list[RawSample], dict[str, int]]:
    samples: list[RawSample] = []
    stats = {"augmented_rejected": 0, "ignored_class": 0}
    for img_path in sorted(p for p in root_dir.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS):
        if is_augmented_path(img_path, root_dir):
            stats["augmented_rejected"] += 1
            continue
        rel_lower = "/".join(part.lower() for part in img_path.relative_to(root_dir).parts[:-1])
        if "acne" in rel_lower or "normal" in rel_lower:
            stats["ignored_class"] += 1
            continue
        if "eczema" in rel_lower or any(level in rel_lower for level in ("mild", "moderate", "severe")):
            samples.append(RawSample(img_path.resolve(), "Eczema (EC)", "mendeley_eczema_severity", "CC BY 4.0"))
        else:
            stats["ignored_class"] += 1
    return samples, stats


def load_hyperai_eczema_tinea_adapter(root_dir: Path) -> tuple[list[RawSample], dict[str, int]]:
    samples: list[RawSample] = []
    stats = {"augmented_rejected": 0, "ignored_class": 0}
    for img_path in sorted(p for p in root_dir.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS):
        if is_augmented_path(img_path, root_dir):
            stats["augmented_rejected"] += 1
            continue
        folder = img_path.parent.name.lower()
        if "eczema" in folder:
            target_cls = "Eczema (EC)"
        elif "tinea" in folder or "ringworm" in folder:
            target_cls = "Tinea Corporis (TC)"
        else:
            stats["ignored_class"] += 1
            continue
        samples.append(RawSample(img_path.resolve(), target_cls, "hyperai_eczema_tinea", "Research-Unverified"))
    return samples, stats


def load_roboflow_tinea_adapter(root_dir: Path) -> tuple[list[RawSample], dict[str, int]]:
    samples: list[RawSample] = []
    stats = {"augmented_rejected": 0, "ignored_class": 0}
    for img_path in sorted(p for p in root_dir.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS):
        if is_augmented_path(img_path, root_dir):
            stats["augmented_rejected"] += 1
            continue
        folder = img_path.parent.name.lower()
        if "tinea_corporis" in folder or "tinea corporis" in folder or "ringworm" in folder:
            samples.append(RawSample(img_path.resolve(), "Tinea Corporis (TC)", "roboflow_tinea", "CC BY 4.0"))
        else:
            stats["ignored_class"] += 1
    return samples, stats


def parse_extra_class_spec(spec: str) -> tuple[str, str, str, Path]:
    parts = spec.split(":", 3)
    if len(parts) != 4 or any(not p.strip() for p in parts):
        raise ValueError(f"Expected CLASS:SOURCE_NAME:LICENSE:PATH, got {spec!r}")
    canonical_class = resolve_canonical_class(parts[0])
    source_name = parts[1].strip()
    license_tag = parts[2].strip()
    folder_path = Path(parts[3].strip())
    return canonical_class, source_name, license_tag, folder_path


def load_generic_class_folder_adapter(spec: str) -> tuple[list[RawSample], dict[str, int]]:
    canonical_class, source_name, license_tag, folder_path = parse_extra_class_spec(spec)
    if not folder_path.is_dir():
        raise FileNotFoundError(f"Extra class folder does not exist: {folder_path}")
    samples: list[RawSample] = []
    stats = {"augmented_rejected": 0, "ignored_class": 0}
    for img_path in sorted(p for p in folder_path.rglob("*") if p.is_file() and p.suffix.lower() in IMAGE_EXTS):
        if is_augmented_path(img_path, folder_path):
            stats["augmented_rejected"] += 1
            continue
        samples.append(RawSample(img_path.resolve(), canonical_class, source_name, license_tag))
    return samples, stats


SOURCE_ADAPTERS = {
    "skindisnet": load_skindisnet_adapter,
    "figshare_ringworm_scabies": load_figshare_ringworm_scabies_adapter,
    "mendeley_scabies_v2": load_mendeley_scabies_v2_adapter,
    "mendeley_eczema_severity": load_mendeley_eczema_severity_adapter,
    "hyperai_eczema_tinea": load_hyperai_eczema_tinea_adapter,
    "roboflow_tinea": load_roboflow_tinea_adapter,
    "generic_class_folder": load_generic_class_folder_adapter,
}


def apply_round_robin_cap(
    accepted_external: list[AuditedSample],
    max_per_class: int | None,
    seed: int,
) -> tuple[list[AuditedSample], int]:
    if max_per_class is None:
        return accepted_external, 0
    if max_per_class < 0:
        raise ValueError("--max-external-per-class must be >= 0")

    by_class_source: dict[str, dict[str, list[AuditedSample]]] = defaultdict(lambda: defaultdict(list))
    for item in accepted_external:
        by_class_source[item.sample.canonical_class][item.sample.source_dataset].append(item)

    rng = random.Random(seed)
    kept: list[AuditedSample] = []
    capped_skipped = 0

    for cls in sorted(by_class_source):
        source_map = by_class_source[cls]
        source_names = sorted(source_map)
        queues: dict[str, list[AuditedSample]] = {}
        for src in source_names:
            bucket = list(source_map[src])
            rng.shuffle(bucket)
            queues[src] = bucket

        selected_for_cls: list[AuditedSample] = []
        cursor = 0
        while len(selected_for_cls) < max_per_class:
            progressed = False
            for offset in range(len(source_names)):
                src = source_names[(cursor + offset) % len(source_names)]
                if queues[src]:
                    selected_for_cls.append(queues[src].pop(0))
                    cursor = (cursor + offset + 1) % len(source_names)
                    progressed = True
                    if len(selected_for_cls) >= max_per_class:
                        break
            if not progressed:
                break

        remaining = sum(len(q) for q in queues.values())
        capped_skipped += remaining
        kept.extend(selected_for_cls)

    return kept, capped_skipped


def has_non_commercial_license(license_tag: str) -> bool:
    lower = license_tag.lower()
    return ("by-nc" in lower) or ("non-commercial" in lower) or ("noncommercial" in lower) or ("unverified" in lower)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "mediscan-skin-6class"


def export_image(src_path: Path, dest_path: Path, fmt: str) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as img:
        rgb = ImageOps.exif_transpose(img).convert("RGB")
        if fmt == "jpg":
            rgb.save(dest_path, format="JPEG", quality=95, optimize=True)
        else:
            rgb.save(dest_path, format="PNG")


def format_kaggle_title(dataset_name: str, min_len: int = 6, max_len: int = 50) -> str:
    clean_name = " ".join(dataset_name.strip().split())
    prefix = "MediScan Skin 6-Class"
    if not clean_name:
        title = prefix
    else:
        candidate = f"{prefix} ({clean_name})"
        if len(candidate) <= max_len:
            title = candidate
        else:
            avail = max_len - len(prefix) - 3
            if avail >= 3:
                title = f"{prefix} ({clean_name[:avail].rstrip('_- ')})"
            else:
                title = prefix[:max_len]
    if len(title) > max_len:
        title = title[:max_len].rstrip()
    if len(title) < min_len:
        title = "MediScan Skin Dataset"[:max_len]
    return title


def curate_dataset(
    skindisnet_manifest: Path,
    output_dir: Path,
    external_dirs: dict[str, Path] | None = None,
    extra_class_specs: list[str] | None = None,
    max_external_per_class: int | None = None,
    hamming_radius: int = DEFAULT_HAMMING_RADIUS,
    seed: int = 42,
    image_format: str = "jpg",
    kaggle_username: str = "your-kaggle-username",
    force: bool = False,
) -> dict:
    if output_dir.exists() and not force:
        raise FileExistsError(f"Output directory already exists: {output_dir}. Pass --force to replace it.")

    skindisnet_samples, _ = SOURCE_ADAPTERS["skindisnet"](skindisnet_manifest)

    protected_sha256: set[str] = set()
    protected_dhash = DHashIndex()
    train_sha256: set[str] = set()
    train_dhash = DHashIndex()

    final_splits: dict[str, list[AuditedSample]] = {"train": [], "val": [], "test": []}

    for sample in skindisnet_samples:
        if sample.split not in {"val", "test"}:
            continue
        raw_bytes = sample.path.read_bytes()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        with Image.open(sample.path) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            width, height = rgb.size
            orig_dhash = compute_dhash(rgb)
            mirror_dhash = compute_dhash(ImageOps.mirror(rgb))
        protected_sha256.add(digest)
        protected_dhash.add(orig_dhash)
        protected_dhash.add(mirror_dhash)
        final_splits[sample.split].append(
            AuditedSample(sample, digest, orig_dhash, f"{orig_dhash:016x}", width, height)
        )

    for sample in skindisnet_samples:
        if sample.split != "train":
            continue
        raw_bytes = sample.path.read_bytes()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        with Image.open(sample.path) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            width, height = rgb.size
            orig_dhash = compute_dhash(rgb)
        train_sha256.add(digest)
        train_dhash.add(orig_dhash)
        final_splits["train"].append(
            AuditedSample(sample, digest, orig_dhash, f"{orig_dhash:016x}", width, height)
        )

    external_raw: list[RawSample] = []
    augmented_rejected = 0
    ignored_class = 0
    for adapter_name, folder in sorted((external_dirs or {}).items()):
        if not folder.exists():
            continue
        loaded, stats = SOURCE_ADAPTERS[adapter_name](folder)
        external_raw.extend(loaded)
        augmented_rejected += stats.get("augmented_rejected", 0)
        ignored_class += stats.get("ignored_class", 0)

    for spec in extra_class_specs or []:
        loaded, stats = SOURCE_ADAPTERS["generic_class_folder"](spec)
        external_raw.extend(loaded)
        augmented_rejected += stats.get("augmented_rejected", 0)
        ignored_class += stats.get("ignored_class", 0)

    leakage_blocked = 0
    duplicates_removed = 0
    quality_rejected = 0
    quality_reasons: Counter = Counter()
    accepted_external: list[AuditedSample] = []

    for sample in external_raw:
        decoded = decode_and_check_quality(sample.path)
        if decoded[0] is None:
            quality_rejected += 1
            quality_reasons[decoded[1]] += 1
            continue
        _, digest, dhash_int, width, height = decoded
        if digest in protected_sha256 or protected_dhash.has_match(dhash_int, max_distance=hamming_radius):
            leakage_blocked += 1
            continue
        if digest in train_sha256 or train_dhash.has_match(dhash_int, max_distance=hamming_radius):
            duplicates_removed += 1
            continue
        train_sha256.add(digest)
        train_dhash.add(dhash_int)
        accepted_external.append(
            AuditedSample(sample, digest, dhash_int, f"{dhash_int:016x}", width, height)
        )

    selected_external, capped_skipped = apply_round_robin_cap(accepted_external, max_external_per_class, seed)
    final_splits["train"].extend(selected_external)

    if output_dir.exists() and force:
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    ext = "jpg" if image_format == "jpg" else "png"
    manifest_rows: list[dict] = []
    counts_by_split: dict[str, Counter] = {"train": Counter(), "val": Counter(), "test": Counter()}
    counts_by_class_source: dict[str, Counter] = {cls: Counter() for cls in CANONICAL_CLASSES}
    included_licenses: dict[str, str] = {}

    for split_name in ("train", "val", "test"):
        for item in final_splits[split_name]:
            cls = item.sample.canonical_class
            src = item.sample.source_dataset
            lic = item.sample.license_tag
            filename = f"{slugify(src)}_{item.sha256[:16]}.{ext}"
            rel_path = Path(split_name) / cls / filename
            dest_path = output_dir / rel_path
            export_image(item.sample.path, dest_path, image_format)

            counts_by_split[split_name][cls] += 1
            counts_by_class_source[cls][src] += 1
            included_licenses[src] = lic
            manifest_rows.append({
                "image_relpath": rel_path.as_posix(),
                "split": split_name,
                "canonical_class": cls,
                "source_dataset": src,
                "license_tag": lic,
                "sha256": item.sha256,
                "dhash": item.dhash_hex,
                "width": item.width,
                "height": item.height,
            })

    manifest_csv = output_dir / "manifest.csv"
    fieldnames = [
        "image_relpath",
        "split",
        "canonical_class",
        "source_dataset",
        "license_tag",
        "sha256",
        "dhash",
        "width",
        "height",
    ]
    with manifest_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(manifest_rows)

    train_counts = [counts_by_split["train"][cls] for cls in CANONICAL_CLASSES if counts_by_split["train"][cls] > 0]
    imbalance_ratio = round(max(train_counts) / min(train_counts), 4) if train_counts else None

    non_commercial_sources = {
        src: lic for src, lic in sorted(included_licenses.items()) if has_non_commercial_license(lic)
    }
    license_warning = (
        "NON-COMMERCIAL / UNVERIFIED SOURCES INCLUDED ("
        + ", ".join(f"{src}: {lic}" for src, lic in non_commercial_sources.items())
        + "). Keep this Kaggle dataset PRIVATE and do not publish or deploy commercially without cleared rights."
        if non_commercial_sources
        else None
    )

    report = {
        "dataset_name": output_dir.name,
        "clinical_approved": False,
        "commercial_release_allowed": False,
        "hamming_radius": hamming_radius,
        "mirror_aware_firewall": True,
        "max_external_per_class": max_external_per_class,
        "seed": seed,
        "split_totals": {s: len(final_splits[s]) for s in ("train", "val", "test")},
        "per_class_split_counts": {
            cls: {s: int(counts_by_split[s][cls]) for s in ("train", "val", "test")} for cls in CANONICAL_CLASSES
        },
        "per_class_source_counts": {
            cls: dict(sorted(counts_by_class_source[cls].items())) for cls in CANONICAL_CLASSES
        },
        "train_class_imbalance_ratio": imbalance_ratio,
        "leakage_blocked": leakage_blocked,
        "duplicates_removed": duplicates_removed,
        "quality_rejected": quality_rejected,
        "quality_rejection_reasons": dict(sorted(quality_reasons.items())),
        "augmented_rejected": augmented_rejected,
        "ignored_class_skipped": ignored_class,
        "capped_skipped": capped_skipped,
        "included_source_licenses": dict(sorted(included_licenses.items())),
        "non_commercial_sources": non_commercial_sources,
        "license_warning": license_warning,
    }
    (output_dir / "curation_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    dataset_slug = slugify(output_dir.name)
    kaggle_meta = {
        "title": format_kaggle_title(output_dir.name),
        "id": f"{kaggle_username}/{dataset_slug}",
        "licenses": [{"name": "other" if non_commercial_sources else "CC-BY-4.0"}],
        "isPrivate": True,
        "description": (
            "Leak-checked 6-class skin research dataset with untouched SkinDisNet patient-disjoint val/test splits. "
            "Kept private by default pending license verification; clinical_approved=false."
        ),
    }
    (output_dir / "dataset-metadata.json").write_text(json.dumps(kaggle_meta, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Curate, deduplicate, and export a 6-class skin Kaggle dataset bundle")
    parser.add_argument(
        "--skindisnet-manifest",
        type=Path,
        default=ROOT / "datasets/kaggle/skindisnet_3_v1/research_patient_manifest.json",
    )
    parser.add_argument("--figshare-ringworm-scabies", type=Path, default=None)
    parser.add_argument("--mendeley-scabies-v2", type=Path, default=None)
    parser.add_argument("--mendeley-eczema-severity", type=Path, default=None)
    parser.add_argument("--hyperai-eczema-tinea", type=Path, default=None)
    parser.add_argument("--roboflow-tinea", type=Path, default=None)
    parser.add_argument("--extra-class-dir", action="append", default=[])
    parser.add_argument("--max-external-per-class", type=int, default=None)
    parser.add_argument("--hamming-radius", type=int, default=DEFAULT_HAMMING_RADIUS)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--format", choices=("jpg", "png"), default="jpg")
    parser.add_argument("--kaggle-username", type=str, default="your-kaggle-username")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "datasets/curated/mediscan_skin_6class_v1")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    external_dirs: dict[str, Path] = {}
    for key, path_val in (
        ("figshare_ringworm_scabies", args.figshare_ringworm_scabies),
        ("mendeley_scabies_v2", args.mendeley_scabies_v2),
        ("mendeley_eczema_severity", args.mendeley_eczema_severity),
        ("hyperai_eczema_tinea", args.hyperai_eczema_tinea),
        ("roboflow_tinea", args.roboflow_tinea),
    ):
        if path_val is not None:
            external_dirs[key] = path_val

    report = curate_dataset(
        skindisnet_manifest=args.skindisnet_manifest,
        output_dir=args.output_dir,
        external_dirs=external_dirs,
        extra_class_specs=args.extra_class_dir,
        max_external_per_class=args.max_external_per_class,
        hamming_radius=args.hamming_radius,
        seed=args.seed,
        image_format=args.format,
        kaggle_username=args.kaggle_username,
        force=args.force,
    )
    print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    main()
