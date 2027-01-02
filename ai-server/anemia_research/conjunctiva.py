"""Peruvian conjunctiva segmentation data qualification, aligned masks and patient-grouped splits.

Research-only. Never produces Hb estimates, anaemia labels or clinical advice.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from PIL import Image, ImageDraw

MIN_MASK_FRACTION = 0.001
MAX_MASK_FRACTION = 0.60
MIN_LARGEST_COMPONENT = 0.80
SPLIT_NAMES = ("train", "validation", "test")


class ConjunctivaDataError(ValueError):
    """Raised for invalid, misaligned or conflicting image/annotation records."""


def sha256_bytes(raw: bytes | str) -> str:
    return hashlib.sha256(raw.encode("utf-8") if isinstance(raw, str) else raw).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class PeruTables:
    images: list[dict[str, str]]
    visits: list[dict[str, str]]
    coco: dict[str, Any]
    coco_images: dict[int, dict[str, Any]]
    annotations: dict[int, dict[str, Any]]
    conflicts: dict[str, list[dict[str, str]]]

    @property
    def visit_keys(self) -> set[tuple[str, str, str]]:
        return {
            (v["patient_id"], v["visit_number"], v["visit_date"])
            for v in self.visits
        }


def load_tables(meta_dir: Path) -> PeruTables:
    def read_csv(name: str) -> list[dict[str, str]]:
        with (meta_dir / name).open("r", encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    images = read_csv("images_metadata.csv")
    visits = read_csv("patients_clinical_data.csv")
    coco = json.loads((meta_dir / "conjunctiva_segmentation_coco.json").read_text(encoding="utf-8"))
    coco_images = {int(x["id"]): x for x in coco["images"]}
    annotations = {int(a["image_id"]): a for a in coco["annotations"]}
    by_hash: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in images:
        by_hash[row["sha256"].lower()].append(row)
    conflicts = {h: rows for h, rows in by_hash.items() if len(rows) > 1}
    return PeruTables(images, visits, coco, coco_images, annotations, conflicts)


def conflict_records(tables: PeruTables) -> list[dict[str, Any]]:
    """Every declared duplicate-hash group, with its conflicting clinical fields."""
    out = []
    for digest, rows in sorted(tables.conflicts.items()):
        out.append({
            "sha256": digest,
            "records": [
                {
                    "file_name": r["file_name"],
                    "patient_id": r["patient_id"],
                    "visit_number": r["visit_number"],
                    "visit_date": r["visit_date"],
                    "hemoglobina_gdl": r["hemoglobina_gdl"],
                    "has_segmentation": r["has_segmentation"],
                }
                for r in rows
            ],
            "different_visits": len({r["visit_number"] for r in rows}) > 1,
            "different_hb": len({float(r["hemoglobina_gdl"]) for r in rows}) > 1,
            "action": "quarantine from Hb modelling and exclude from segmentation splits",
        })
    return out


def verify_record(
    row: dict[str, str],
    raw: bytes,
    tables: PeruTables,
    *,
    check_annotation: bool = True,
) -> dict[str, Any]:
    """Validate a PNG against published metadata, visit table and COCO annotations."""
    name = Path(row["file_name"]).name
    if sha256_bytes(raw) != row["sha256"].lower():
        raise ConjunctivaDataError(f"SHA-256 mismatch for {name}")
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            orientation = probe.getexif().get(274, 1)
            if orientation not in (1, None):
                raise ConjunctivaDataError(
                    f"non-identity EXIF orientation {orientation} would break polygon alignment: {name}"
                )
            width, height = probe.size
            probe.load()
    except ConjunctivaDataError:
        raise
    except Exception as exc:
        raise ConjunctivaDataError(f"cannot decode {name}: {exc}") from exc
    if (width, height) != (int(row["width"]), int(row["height"])):
        raise ConjunctivaDataError(f"dimensions mismatch for {name}")

    visit_key = (row["patient_id"], row["visit_number"], row["visit_date"])
    if visit_key not in tables.visit_keys:
        raise ConjunctivaDataError(f"image-to-visit mapping missing for {name}")
    visit = next(
        v for v in tables.visits
        if (v["patient_id"], v["visit_number"], v["visit_date"]) == visit_key
    )
    if abs(float(visit["hemoglobina_gdl"]) - float(row["hemoglobina_gdl"])) > 1e-6:
        raise ConjunctivaDataError(f"Hb mismatch between image and visit tables for {name}")
    if float(row["hemoglobina_gdl"]) <= 0:
        raise ConjunctivaDataError(f"non-positive Hb for {name}")

    declared = row["has_segmentation"].strip().lower() in ("1", "true", "yes")
    cimg = tables.coco_images.get(int(row["image_id"]))
    ann = tables.annotations.get(int(row["image_id"]))
    if declared != (cimg is not None and ann is not None):
        raise ConjunctivaDataError(f"segmentation flag / COCO mismatch for {name}")
    if cimg is not None:
        if Path(cimg["file_name"]).name != name:
            raise ConjunctivaDataError(f"COCO filename mismatch for {name}")
        if (cimg["width"], cimg["height"]) != (width, height):
            raise ConjunctivaDataError(f"COCO dimensions mismatch for {name}")
    if ann is not None:
        if ann["category_id"] != 1:
            raise ConjunctivaDataError(f"unexpected COCO category for {name}")
        if check_annotation:
            validate_polygons(ann, width, height, name)
    return {
        "file_name": name,
        "image_id": int(row["image_id"]),
        "patient_id": row["patient_id"],
        "visit_number": int(row["visit_number"]),
        "visit_date": row["visit_date"],
        "width": width,
        "height": height,
        "sha256": row["sha256"].lower(),
        "hemoglobina_gdl": float(row["hemoglobina_gdl"]),
        "has_segmentation": declared,
        "polygon_count": sum(len(p) // 2 for p in ann["segmentation"]) if ann else 0,
        "coco_bbox": list(ann["bbox"]) if ann else None,
        "coco_area": float(ann["area"]) if ann else None,
    }


def validate_polygons(ann: dict[str, Any], width: int, height: int, name: str) -> None:
    polys = ann.get("segmentation")
    if not isinstance(polys, list) or not polys:
        raise ConjunctivaDataError(f"empty COCO segmentation for {name}")
    for poly in polys:
        if len(poly) < 6 or len(poly) % 2:
            raise ConjunctivaDataError(f"invalid polygon vertex count for {name}")
        for j, value in enumerate(poly):
            limit = width if j % 2 == 0 else height
            if not (0 <= float(value) <= limit):
                raise ConjunctivaDataError(f"polygon coordinate out of bounds for {name}")
    x, y, w, h = map(float, ann["bbox"])
    if not (0 <= x and 0 <= y and x + w <= width and y + h <= height and w > 0 and h > 0):
        raise ConjunctivaDataError(f"invalid COCO bbox for {name}")
    if float(ann["area"]) <= 0:
        raise ConjunctivaDataError(f"invalid COCO area for {name}")


def rasterize_polygons(size: tuple[int, int], polygons: Iterable[list[float]]) -> np.ndarray:
    """Rasterize COCO polygons into an aligned uint8 L mask of `size` (width, height)."""
    width, height = size
    if width <= 0 or height <= 0:
        raise ConjunctivaDataError("invalid mask size")
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)
    count = 0
    for poly in polygons:
        if len(poly) < 6 or len(poly) % 2:
            raise ConjunctivaDataError("invalid polygon")
        coords = [(float(poly[i]), float(poly[i + 1])) for i in range(0, len(poly), 2)]
        draw.polygon(coords, fill=255)
        count += 1
    if not count:
        raise ConjunctivaDataError("no polygons to rasterize")
    return np.asarray(mask, dtype=np.uint8)


def largest_component_fraction(binary: np.ndarray) -> float:
    """Fraction of foreground belonging to the largest 4-connected component."""
    try:
        import cv2
    except ImportError:
        # Fallback BFS over foreground pixels (only used on downscaled masks).
        h, w = binary.shape
        seen = np.zeros_like(binary, dtype=bool)
        best = 0
        for y in range(h):
            for x in range(w):
                if binary[y, x] and not seen[y, x]:
                    stack = [(y, x)]
                    seen[y, x] = True
                    n = 0
                    while stack:
                        cy, cx = stack.pop()
                        n += 1
                        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            ny, nx = cy + dy, cx + dx
                            if 0 <= ny < h and 0 <= nx < w and binary[ny, nx] and not seen[ny, nx]:
                                seen[ny, nx] = True
                                stack.append((ny, nx))
                    best = max(best, n)
        total = int(binary.sum())
        return best / total if total else 0.0
    count, _, stats, _ = cv2.connectedComponentsWithStats(binary.astype(np.uint8), 4)
    if count <= 1:
        return 0.0
    total = int(binary.sum())
    return float(stats[1:, cv2.CC_STAT_AREA].max()) / total if total else 0.0


def mask_stats(mask: np.ndarray) -> dict[str, float]:
    binary = mask > 127
    total = int(binary.size)
    area = int(binary.sum())
    return {
        "foreground_fraction": area / total if total else 0.0,
        "largest_component_fraction": largest_component_fraction(binary),
        "foreground_pixels": area,
    }


def validate_mask(mask: np.ndarray, *, min_fraction: float = MIN_MASK_FRACTION,
                  max_fraction: float = MAX_MASK_FRACTION) -> dict[str, float]:
    if mask.ndim != 2:
        raise ConjunctivaDataError("mask must be 2D")
    stats = mask_stats(mask)
    if not (min_fraction <= stats["foreground_fraction"] <= max_fraction):
        raise ConjunctivaDataError(
            f"mask foreground fraction {stats['foreground_fraction']:.5f} outside "
            f"[{min_fraction}, {max_fraction}]"
        )
    if stats["largest_component_fraction"] < MIN_LARGEST_COMPONENT:
        raise ConjunctivaDataError(
            f"mask largest component fraction {stats['largest_component_fraction']:.3f} too small"
        )
    return stats


def aligned_resize(image: Image.Image, mask: np.ndarray, size: int) -> tuple[Image.Image, np.ndarray]:
    """Resize an RGB image and its binary mask with identical geometry."""
    if image.size != (mask.shape[1], mask.shape[0]):
        raise ConjunctivaDataError("image and mask dimensions disagree")
    rgb = image.convert("RGB")
    resized = rgb.resize((size, size), Image.Resampling.BICUBIC)
    mask_img = Image.fromarray(np.where(mask > 127, 255, 0).astype(np.uint8), mode="L")
    resized_mask = mask_img.resize((size, size), Image.Resampling.NEAREST)
    return resized, (np.asarray(resized_mask) > 127).astype(np.uint8)


def patient_grouped_split(
    rows: Iterable[dict[str, Any]],
    *,
    seed: int = 42,
    fractions: tuple[float, float, float] = (0.65, 0.20, 0.15),
) -> dict[str, Any]:
    """Deterministic patient-grouped split; no patient or image hash may cross partitions."""
    items = list(rows)
    if not items:
        raise ConjunctivaDataError("empty split population")
    by_digest: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in items:
        by_digest[row["sha256"].lower()].append(row)
    for digest, group in by_digest.items():
        if len(group) > 1:
            raise ConjunctivaDataError(
                f"duplicate or conflicting image hash must be quarantined, not split: {digest}"
            )

    patients = sorted({r["patient_id"] for r in items})
    order = sorted(
        patients,
        key=lambda pid: (hashlib.sha256(f"{seed}:{pid}".encode("utf-8")).hexdigest(), pid),
    )
    by_patient: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in items:
        by_patient[row["patient_id"]].append(row)
    for pid in by_patient:
        by_patient[pid].sort(key=lambda r: r["file_name"])

    total = len(items)
    targets = [total * f for f in fractions]
    splits: dict[str, list[dict[str, Any]]] = {name: [] for name in SPLIT_NAMES}
    assigned_patients: dict[str, list[str]] = {name: [] for name in SPLIT_NAMES}

    def nearest_partition(counts: list[int]) -> int:
        # Assign the next patient group to the partition furthest below its target.
        return max(range(3), key=lambda i: (targets[i] - counts[i], -i))

    for pos, pid in enumerate(order):
        counts = [len(splits[name]) for name in SPLIT_NAMES]
        idx = pos if pos < len(SPLIT_NAMES) else nearest_partition(counts)
        name = SPLIT_NAMES[idx]
        splits[name].extend(by_patient[pid])
        assigned_patients[name].append(pid)

    for name in SPLIT_NAMES:
        splits[name].sort(key=lambda r: r["file_name"])
    hashes = {name: sha256_bytes(canonical_json([
        {k: r[k] for k in ("file_name", "patient_id", "sha256")} for r in splits[name]
    ])) for name in SPLIT_NAMES}
    used = {r["file_name"] for name in SPLIT_NAMES for r in splits[name]}
    if used != {r["file_name"] for r in items}:
        raise ConjunctivaDataError("split lost or duplicated records")
    for name in SPLIT_NAMES:
        pids = {r["patient_id"] for r in splits[name]}
        if pids & {r["patient_id"] for other in SPLIT_NAMES if other != name for r in splits[other]}:
            raise ConjunctivaDataError(f"patient leakage in {name}")
    return {
        "seed": seed,
        "fractions": list(fractions),
        "splits": splits,
        "patient_counts": {name: len(assigned_patients[name]) for name in SPLIT_NAMES},
        "image_counts": {name: len(splits[name]) for name in SPLIT_NAMES},
        "hashes": hashes,
    }


def load_split_manifest(path: Path) -> dict[str, Any]:
    expected = (path.parent / "splits.sha256").read_text(encoding="utf-8").split()[0]
    if sha256_file(path) != expected:
        raise ConjunctivaDataError("split manifest hash mismatch")
    return json.loads(path.read_text(encoding="utf-8"))


def protected_identity_seal(manifest: dict[str, Any], *, manifest_sha256: str | None = None) -> dict[str, Any]:
    """Metadata-only identity seal for a reserved partition; never reads image pixels."""
    test = manifest["splits"]["test"]
    seal = {
        "image_count": len(test),
        "patient_ids": sorted({r["patient_id"] for r in test}),
        "file_names": sorted(r["file_name"] for r in test),
        "hashes": sorted(r["sha256"].lower() for r in test),
        "image_ids": sorted(int(r["image_id"]) for r in test if "image_id" in r),
        "partition_hash": manifest["hashes"]["test"],
    }
    if manifest_sha256:
        seal["manifest_sha256"] = manifest_sha256
    return seal


def partition_records_hash(records: list[dict[str, Any]]) -> str:
    return sha256_bytes(canonical_json([
        {k: r[k] for k in ("file_name", "patient_id", "sha256")}
        for r in sorted(records, key=lambda x: x["file_name"])
    ]))


def expanded_patient_grouped_split(
    original_manifest: dict[str, Any],
    eligible_records: list[dict[str, Any]],
    *,
    seed: int = 42,
    new_val_fraction: float = 0.20,
) -> dict[str, Any]:
    """Preserve original train/validation/test assignments and add new patients deterministically.

    The original reserved test records are copied verbatim and never used for development.
    New records of original train or validation patients stay with that patient's partition.
    Previously unseen patients are split whole-patient by a seeded SHA-256 ordering targeting
    `new_val_fraction` of the new patient groups to validation.
    """
    if not (0.0 < new_val_fraction < 1.0):
        raise ConjunctivaDataError("new validation fraction must be between 0 and 1")
    original_splits = original_manifest["splits"]
    for name in SPLIT_NAMES:
        if partition_records_hash(original_splits[name]) != original_manifest["hashes"][name]:
            raise ConjunctivaDataError(f"original {name} partition hash mismatch")

    test_patients = {r["patient_id"] for r in original_splits["test"]}
    test_file_names = {r["file_name"] for r in original_splits["test"]}
    test_hashes = {r["sha256"].lower() for r in original_splits["test"]}
    train_patients = {r["patient_id"] for r in original_splits["train"]}
    validation_patients = {r["patient_id"] for r in original_splits["validation"]}
    if train_patients & validation_patients or train_patients & test_patients or validation_patients & test_patients:
        raise ConjunctivaDataError("original split has patient leakage")

    original_by_name = {
        r["file_name"]: (name, r)
        for name in SPLIT_NAMES for r in original_splits[name]
    }
    by_name: dict[str, dict[str, Any]] = {}
    by_hash: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in eligible_records:
        name = row["file_name"]
        digest = row["sha256"].lower()
        if name in by_name:
            raise ConjunctivaDataError(f"duplicate record file name: {name}")
        if name not in original_by_name:
            if row["patient_id"] in test_patients:
                raise ConjunctivaDataError(
                    f"reserved test patient must not enter development: {row['patient_id']}"
                )
            if digest in test_hashes:
                raise ConjunctivaDataError(f"exact hash matches reserved test image: {name}")
        by_name[name] = row
        by_hash[digest].append(row)
    for digest, group in by_hash.items():
        if len(group) > 1:
            raise ConjunctivaDataError(f"duplicate or conflicting image hash: {digest}")
    for name, (name_split, orig_row) in original_by_name.items():
        if name not in by_name:
            if name_split == "test":
                continue  # sealed test records are retained from the original manifest only
            raise ConjunctivaDataError(f"original {name_split} record missing from eligible pool: {name}")
        if by_name[name]["patient_id"] != orig_row["patient_id"] or by_name[name]["sha256"].lower() != orig_row["sha256"].lower():
            raise ConjunctivaDataError(f"original record changed: {name}")

    splits: dict[str, list[dict[str, Any]]] = {
        "train": list(original_splits["train"]),
        "validation": list(original_splits["validation"]),
        "test": list(original_splits["test"]),
    }
    used_names = set(original_by_name)
    new_records = [r for r in eligible_records if r["file_name"] not in original_by_name]
    new_patients = sorted({
        r["patient_id"] for r in new_records
        if r["patient_id"] not in train_patients
        and r["patient_id"] not in validation_patients
    })
    target_new_val = 0 if len(new_patients) < 2 else max(1, round(new_val_fraction * len(new_patients)))
    ordered_new_patients = sorted(
        new_patients,
        key=lambda pid: (hashlib.sha256(f"{seed}:phase3b-new-patient-v1:{pid}".encode("utf-8")).hexdigest(), pid),
    )
    new_val_patients = set(ordered_new_patients[:target_new_val])
    assignment_origin: dict[str, dict[str, Any]] = {}
    for name in SPLIT_NAMES:
        for r in original_splits[name]:
            assignment_origin[r["file_name"]] = {
                "origin": f"original_{name}", "original_partition": name,
            }
    for row in sorted(new_records, key=lambda r: r["file_name"]):
        pid = row["patient_id"]
        if pid in train_patients:
            target = "train"
            origin = "new_record_original_train_patient"
        elif pid in validation_patients:
            target = "validation"
            origin = "new_record_original_validation_patient"
        else:
            target = "validation" if pid in new_val_patients else "train"
            origin = "new_patient_hash_assigned"
        splits[target].append(row)
        used_names.add(row["file_name"])
        assignment_origin[row["file_name"]] = {
            "origin": origin,
            "original_partition": None,
        }
    for name in SPLIT_NAMES:
        splits[name].sort(key=lambda r: r["file_name"])
    expected_names = set(by_name) | set(original_by_name)
    if used_names != expected_names:
        raise ConjunctivaDataError("expanded split lost or duplicated records")
    if partition_records_hash(splits["test"]) != original_manifest["hashes"]["test"]:
        raise ConjunctivaDataError("reserved test assignment changed")
    for name in ("train", "validation"):
        original_names = {r["file_name"] for r in original_splits[name]}
        if not original_names.issubset({r["file_name"] for r in splits[name]}):
            raise ConjunctivaDataError(f"original {name} assignment changed")
    for name in SPLIT_NAMES:
        pids = {r["patient_id"] for r in splits[name]}
        for other in SPLIT_NAMES:
            if other != name and pids & {r["patient_id"] for r in splits[other]}:
                raise ConjunctivaDataError(f"patient leakage between {name} and {other}")
    hashes = {name: partition_records_hash(splits[name]) for name in SPLIT_NAMES}
    all_patients = {r["patient_id"] for name in SPLIT_NAMES for r in splits[name]}
    total = len(eligible_records)
    return {
        "seed": seed,
        "fractions": [round(len(splits[n]) / total, 6) for n in SPLIT_NAMES],
        "splits": splits,
        "patient_counts": {
            name: len({r["patient_id"] for r in splits[name]}) for name in SPLIT_NAMES
        },
        "image_counts": {name: len(splits[name]) for name in SPLIT_NAMES},
        "hashes": hashes,
        "protocol": {
            "name": "phase3b-preserve-original-split-v1",
            "original_split_hashes": dict(original_manifest["hashes"]),
            "original_test_identity_seal": protected_identity_seal(original_manifest),
            "original_patient_counts": dict(original_manifest["patient_counts"]),
            "preserved_train_patients": len(train_patients),
            "preserved_validation_patients": len(validation_patients),
            "preserved_test_patients": len(test_patients),
            "new_patient_assignment": {
                "seed": seed,
                "namespace": "phase3b-new-patient-v1",
                "target_validation_fraction": new_val_fraction,
                "new_patients_total": len(new_patients),
                "new_validation_patients": sorted(new_val_patients),
                "rule": "sort unseen patient IDs by SHA-256('<seed>:phase3b-new-patient-v1:<patient_id>'); "
                        "first max(1, round(fraction*n)) when n>=2 go to validation, remainder to train",
            },
            "new_records_from_preserved_train_patients": sum(
                v["origin"] == "new_record_original_train_patient" for v in assignment_origin.values()
            ),
            "new_records_from_preserved_validation_patients": sum(
                v["origin"] == "new_record_original_validation_patient" for v in assignment_origin.values()
            ),
            "new_records_from_new_patients": sum(
                v["origin"] == "new_patient_hash_assigned" for v in assignment_origin.values()
            ),
            "assignment_origin": dict(sorted(assignment_origin.items())),
            "total_patients": len(all_patients),
            "reserved_test_file_names": sorted(test_file_names),
        },
    }


def write_split_manifest(out_dir: Path, split: dict[str, Any], records: dict[str, dict[str, Any]]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=False)
    payload = {
        "seed": split["seed"],
        "fractions": split["fractions"],
        "patient_counts": split["patient_counts"],
        "image_counts": split["image_counts"],
        "hashes": split["hashes"],
        "splits": {
            name: [records[r["file_name"]] for r in split["splits"][name]]
            for name in SPLIT_NAMES
        },
    }
    if "protocol" in split:
        payload["protocol"] = split["protocol"]
    path = out_dir / "splits.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    (out_dir / "splits.sha256").write_text(
        sha256_file(path) + "  splits.json\n", encoding="utf-8"
    )
    return path


def image_phash_and_pixel_hash(image: Image.Image) -> tuple[str, str]:
    """64-bit DCT perceptual hash and decoded-pixel SHA-256 using the Phase 2 convention."""
    rgb = image.convert("RGB")
    pixel_sha = sha256_bytes(f"{rgb.width}x{rgb.height}:".encode("utf-8") + rgb.tobytes())
    gray = np.asarray(rgb.convert("L").resize((32, 32)), dtype=np.float32)
    try:
        import cv2
        dct = cv2.dct(gray)[:8, :8].flatten()
    except ImportError:
        # Pragmatic fallback: low-frequency block means (tests only).
        dct = gray.reshape(8, 4, 8, 4).mean(axis=(1, 3)).flatten()
    threshold = np.median(dct[1:])
    bits = 0
    for value in dct:
        bits = (bits << 1) | int(value > threshold)
    return f"{bits:016x}", pixel_sha


def near_duplicate_candidates(
    records: list[dict[str, Any]],
    fingerprints: dict[str, dict[str, str]],
    *,
    radius: int = 4,
) -> dict[str, Any]:
    """Compare every pair; candidates are review flags, not proof of patient identity."""
    exact_by_sha: dict[str, list[str]] = defaultdict(list)
    exact_by_pixel: dict[str, list[str]] = defaultdict(list)
    for r in records:
        name = r["file_name"]
        fp = fingerprints[name]
        exact_by_sha[r["sha256"].lower()].append(name)
        exact_by_pixel[fp["pixel_sha256"]].append(name)
    exact_raw_duplicates = [sorted(v) for v in exact_by_sha.values() if len(v) > 1]
    exact_pixel_duplicates = [sorted(v) for v in exact_by_pixel.values() if len(v) > 1]
    pairs = []
    by_name = {r["file_name"]: r for r in records}
    names = sorted(fingerprints)
    for i, left in enumerate(names):
        a = int(fingerprints[left]["phash"], 16)
        for right in names[i + 1:]:
            b = int(fingerprints[right]["phash"], 16)
            distance = (a ^ b).bit_count()
            if distance <= radius:
                la = by_name[left]
                rb = by_name[right]
                pairs.append({
                    "left": left,
                    "right": right,
                    "left_patient_id": la["patient_id"],
                    "right_patient_id": rb["patient_id"],
                    "same_patient_id": la["patient_id"] == rb["patient_id"],
                    "left_split": la.get("split"),
                    "right_split": rb.get("split"),
                    "hamming_distance": distance,
                    "exact_raw_duplicate": la["sha256"].lower() == rb["sha256"].lower(),
                    "exact_pixel_duplicate": fingerprints[left]["pixel_sha256"] == fingerprints[right]["pixel_sha256"],
                    "action": "flagged_for_review_not_auto_excluded_not_identity_proof",
                })
    pairs.sort(key=lambda p: (p["hamming_distance"], p["left"], p["right"]))
    return {
        "radius": radius,
        "hash_algorithm": "64-bit DCT pHash (32x32 grayscale, top-left 8x8 DCT, median threshold)",
        "images_compared": len(names),
        "exact_raw_duplicate_groups": exact_raw_duplicates,
        "exact_pixel_duplicate_groups": exact_pixel_duplicates,
        "near_duplicate_pair_count": len(pairs),
        "cross_split_near_duplicate_pairs": [
            p for p in pairs if p["left_split"] and p["right_split"] and p["left_split"] != p["right_split"]
        ],
        "near_duplicate_pairs": pairs,
        "identity_policy": "perceptual similarity flags candidates only; never merges patient identity or automatically excludes records",
    }
