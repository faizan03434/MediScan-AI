"""Portable split CSV loading, path resolution, transforms, and dataset."""
from __future__ import annotations

import csv
import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import torch
from PIL import Image, ImageOps
from torch.utils.data import Dataset
from torchvision import transforms
from torchvision.transforms import InterpolationMode

from .config import (
    CLASS_NAMES,
    CLASS_TO_INDEX,
    IMAGENET_MEAN,
    IMAGENET_STD,
    IMAGE_SIZE,
    RESIZE_SHORT_SIDE,
    TRAIN_AUGMENTATION_SPEC,
)
from .errors import DatasetError

REQUIRED_SPLIT_COLUMNS = (
    "relative_path",
    "proposed_class",
    "partition",
    "sha256",
    "label_status",
)
ALLOWED_SOURCE_PARTITIONS = ("train", "validation")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class SplitRecord:
    row_number: int
    relative_path: str
    label: str
    label_index: int
    image_path: Path
    partition: str
    sha256: str
    label_status: str


@dataclass(frozen=True)
class SplitData:
    csv_path: Path
    partition: str
    header: tuple[str, ...]
    records: tuple[SplitRecord, ...]
    class_counts: dict[str, int]
    label_status: str

    def __len__(self) -> int:
        return len(self.records)


def validate_relative_path(relative_path: str) -> tuple[str, ...]:
    if not isinstance(relative_path, str) or not relative_path:
        raise DatasetError("relative_path must be a non-empty string.")
    if relative_path != relative_path.strip():
        raise DatasetError(f"relative_path has leading/trailing whitespace: {relative_path!r}")
    if "\\" in relative_path:
        raise DatasetError(
            f"relative_path must use forward slashes for portability: {relative_path!r}"
        )
    if relative_path.startswith("/") or DRIVE_PREFIX_RE.match(relative_path):
        raise DatasetError(f"relative_path must be relative, not absolute: {relative_path!r}")
    parts = relative_path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise DatasetError(f"relative_path contains unsafe segment: {relative_path!r}")
    return tuple(parts)


def resolve_image_path(
    relative_path: str,
    data_root: Path,
    *,
    must_exist: bool = True,
) -> Path:
    """Resolve a manifest relative_path under a portable data root.

    The manifest relative paths start with ``IMG_CLASSES/...``. Data roots may
    either be the ``IMG_CLASSES`` directory itself (the duplicate leading
    ``IMG_CLASSES`` is stripped) or a parent directory containing
    ``IMG_CLASSES/...``.
    """
    root = Path(data_root)
    if not root.is_dir():
        raise DatasetError(f"Data root is not an existing directory: {root}")
    root_resolved = root.resolve()
    parts = validate_relative_path(relative_path)
    if (
        root_resolved.name.casefold() == "img_classes"
        and parts
        and parts[0].casefold() == "img_classes"
    ):
        parts = parts[1:]
    if not parts:
        raise DatasetError(f"relative_path resolves to the data root itself: {relative_path!r}")
    candidate = root_resolved.joinpath(*parts).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise DatasetError(
            f"relative_path escapes data root: {relative_path!r} -> {candidate}"
        ) from exc
    if must_exist and not candidate.is_file():
        raise DatasetError(
            f"Source image not found for relative_path={relative_path!r} "
            f"under data_root={root_resolved}: {candidate}"
        )
    return candidate


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise DatasetError(f"Cannot read image file {path}: {exc}") from exc
    return digest.hexdigest()


def _load_csv_rows(csv_path: Path) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    if not Path(csv_path).is_file():
        raise DatasetError(f"Split CSV not found: {csv_path}")
    try:
        with Path(csv_path).open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            header = list(reader.fieldnames or [])
            if not header:
                raise DatasetError(f"Split CSV has no header: {csv_path}")
            if len(set(header)) != len(header):
                raise DatasetError(f"Split CSV has duplicate column names: {csv_path}")
            missing = [c for c in REQUIRED_SPLIT_COLUMNS if c not in header]
            if missing:
                raise DatasetError(
                    f"Split CSV {csv_path} is missing required column(s): {missing}"
                )
            rows: list[tuple[int, dict[str, str]]] = []
            for line_number, row in enumerate(reader, start=2):
                if None in row:
                    raise DatasetError(
                        f"Split CSV {csv_path} row {line_number} has extra unnamed field(s)."
                    )
                if any(value is None for value in row.values()):
                    raise DatasetError(
                        f"Split CSV {csv_path} row {line_number} has too few fields."
                    )
                rows.append((line_number, dict(row)))
    except UnicodeDecodeError as exc:
        raise DatasetError(f"Split CSV is not valid UTF-8: {csv_path}: {exc}") from exc
    except OSError as exc:
        raise DatasetError(f"Cannot read split CSV {csv_path}: {exc}") from exc
    if not rows:
        raise DatasetError(f"Split CSV has no data rows: {csv_path}")
    return header, rows


def load_split_csv(
    csv_path: Path,
    data_root: Path,
    expected_partition: str,
    *,
    require_all_classes: bool = True,
) -> SplitData:
    """Load and validate one non-test split CSV using the real 27-column schema."""
    if expected_partition not in ALLOWED_SOURCE_PARTITIONS:
        raise DatasetError(
            f"Only train/validation splits may be loaded; refusing partition {expected_partition!r}. "
            "The test partition is held out from training and model selection."
        )
    path = Path(csv_path)
    if path.name.casefold() == "test.csv":
        raise DatasetError(
            f"Refusing to load '{path.name}' ({path}); the test partition is held out "
            "from training, early stopping, and model selection."
        )
    header, raw_rows = _load_csv_rows(path)
    data_root = Path(data_root)
    if not data_root.is_dir():
        raise DatasetError(f"Data root is not an existing directory: {data_root}")

    records: list[SplitRecord] = []
    seen_relative: dict[str, int] = {}
    seen_hashes: dict[str, int] = {}
    label_statuses: set[str] = set()
    class_counter: Counter[str] = Counter()

    for line_number, row in raw_rows:
        partition = row["partition"].strip()
        if partition == "test":
            raise DatasetError(
                f"Refusing test-partition row in {path} at line {line_number}; "
                "test data must remain inaccessible to training."
            )
        if partition != expected_partition:
            raise DatasetError(
                f"{path} line {line_number}: expected partition {expected_partition!r}, "
                f"found {row['partition']!r}."
            )
        label = row["proposed_class"]
        if label not in CLASS_TO_INDEX:
            raise DatasetError(
                f"{path} line {line_number}: invalid proposed_class {label!r}; "
                f"expected one of {list(CLASS_NAMES)}."
            )
        relative_path = row["relative_path"]
        if relative_path in seen_relative:
            raise DatasetError(
                f"{path} line {line_number}: duplicate relative_path {relative_path!r} "
                f"(previously line {seen_relative[relative_path]})."
            )
        seen_relative[relative_path] = line_number
        sha256 = row["sha256"].strip()
        if not SHA256_RE.fullmatch(sha256):
            raise DatasetError(
                f"{path} line {line_number}: sha256 must be 64 lowercase hex characters, "
                f"got {row['sha256']!r}."
            )
        if sha256 in seen_hashes:
            raise DatasetError(
                f"{path} line {line_number}: duplicate sha256 {sha256} "
                f"(previously line {seen_hashes[sha256]})."
            )
        seen_hashes[sha256] = line_number
        label_status = row["label_status"].strip()
        if not label_status:
            raise DatasetError(f"{path} line {line_number}: blank label_status.")
        label_statuses.add(label_status)
        image_path = resolve_image_path(relative_path, data_root, must_exist=True)
        actual_sha256 = _sha256_file(image_path)
        if actual_sha256 != sha256:
            raise DatasetError(
                f"{path} line {line_number}: image bytes SHA-256 {actual_sha256} does not "
                f"match manifest sha256 {sha256} for {relative_path!r}."
            )
        record = SplitRecord(
            row_number=line_number,
            relative_path=relative_path,
            label=label,
            label_index=CLASS_TO_INDEX[label],
            image_path=image_path,
            partition=partition,
            sha256=sha256,
            label_status=label_status,
        )
        records.append(record)
        class_counter[label] += 1

    if len(label_statuses) != 1:
        raise DatasetError(
            f"{path} must have one consistent label_status value; got {sorted(label_statuses)}"
        )
    class_counts = {name: int(class_counter.get(name, 0)) for name in CLASS_NAMES}
    if require_all_classes:
        missing = [name for name in CLASS_NAMES if class_counts[name] == 0]
        if missing:
            raise DatasetError(f"{path} is missing class(es): {missing}")

    return SplitData(
        csv_path=path,
        partition=expected_partition,
        header=tuple(header),
        records=tuple(records),
        class_counts=class_counts,
        label_status=next(iter(label_statuses)),
    )


def validate_no_overlap(train_data: SplitData, validation_data: SplitData) -> None:
    """Fail closed on any identity/hash/path overlap between train and validation."""
    checks = (
        (
            "relative_path",
            {r.relative_path for r in train_data.records}
            & {r.relative_path for r in validation_data.records},
        ),
        (
            "sha256",
            {r.sha256 for r in train_data.records}
            & {r.sha256 for r in validation_data.records},
        ),
        (
            "resolved image path",
            {r.image_path for r in train_data.records}
            & {r.image_path for r in validation_data.records},
        ),
    )
    for label, overlap in checks:
        if overlap:
            sample = sorted(str(item) for item in overlap)[:3]
            raise DatasetError(
                f"Train/validation leakage detected on {label}: {len(overlap)} overlapping "
                f"value(s), e.g. {sample}"
            )


def load_rgb_image(path: Path) -> Image.Image:
    try:
        with Image.open(path) as image:
            oriented = ImageOps.exif_transpose(image)
            return oriented.convert("RGB")
    except Exception as exc:
        raise DatasetError(f"Failed to read image {path}: {exc}") from exc


def build_train_transform() -> transforms.Compose:
    """Training-only modest augmentation; deterministic resize/center-crop base."""
    aug = TRAIN_AUGMENTATION_SPEC
    rotation = aug["random_rotation"]
    flip = aug["random_horizontal_flip"]
    jitter = aug["color_jitter"]
    return transforms.Compose(
        [
            transforms.Resize(
                RESIZE_SHORT_SIDE,
                interpolation=InterpolationMode.BICUBIC,
                antialias=True,
            ),
            transforms.RandomRotation(
                degrees=rotation["degrees"],
                interpolation=InterpolationMode.BILINEAR,
                fill=rotation["fill"],
            ),
            transforms.CenterCrop(IMAGE_SIZE),
            transforms.RandomHorizontalFlip(p=flip["p"]),
            transforms.ColorJitter(
                brightness=jitter["brightness"],
                contrast=jitter["contrast"],
                saturation=jitter["saturation"],
                hue=jitter["hue"],
            ),
            transforms.ToTensor(),
            transforms.Normalize(mean=IMAGENET_MEAN, std=IMAGENET_STD),
        ]
    )


def build_validation_transform() -> transforms.Compose:
    """Deterministic validation transform only: resize/crop + normalization."""
    return transforms.Compose(
        [
            transforms.Resize(
                RESIZE_SHORT_SIDE,
                interpolation=InterpolationMode.BICUBIC,
                antialias=True,
            ),
            transforms.CenterCrop(IMAGE_SIZE),
            transforms.ToTensor(),
            transforms.Normalize(mean=IMAGENET_MEAN, std=IMAGENET_STD),
        ]
    )


class FiveClassImageDataset(Dataset):
    """Dataset returning a normalized 3x300x300 tensor and 0-based label index."""

    def __init__(
        self,
        records: Iterable[SplitRecord],
        transform: Any,
    ) -> None:
        self.records = tuple(records)
        if not self.records:
            raise DatasetError("Cannot create a dataset with zero records.")
        self.transform = transform

    def __len__(self) -> int:
        return len(self.records)

    def __getitem__(self, index: int) -> tuple[torch.Tensor, int]:
        record = self.records[index]
        rgb = load_rgb_image(record.image_path)
        try:
            tensor = self.transform(rgb)
        except Exception as exc:
            raise DatasetError(
                f"Transform failed for image {record.image_path}: {exc}"
            ) from exc
        if not isinstance(tensor, torch.Tensor):
            raise DatasetError(
                f"Transform returned {type(tensor).__name__}, expected torch.Tensor."
            )
        return tensor, record.label_index


def stratified_sample_indices(split_data: SplitData, per_class: int = 2) -> list[int]:
    """Choose deterministic first-N records per class in exact class order."""
    if per_class < 1:
        raise DatasetError("per_class must be >= 1.")
    by_class: dict[str, list[int]] = {name: [] for name in CLASS_NAMES}
    for index, record in enumerate(split_data.records):
        by_class[record.label].append(index)
    selected: list[int] = []
    for name in CLASS_NAMES:
        selected.extend(by_class[name][:per_class])
    if not selected:
        raise DatasetError("No records selected for smoke test.")
    return selected


def describe_data_summary(split_data: SplitData) -> dict[str, Any]:
    return {
        "csv_path": str(split_data.csv_path),
        "rows": len(split_data.records),
        "class_counts": dict(split_data.class_counts),
        "label_status": split_data.label_status,
        "columns": list(split_data.header),
    }
