"""Fail-closed readiness audit for five-stage wound healing classification data.

This module does not train, download, load a classifier or enable patient-facing
stage inference. It audits local candidate data and an optional explicit
manifest, reporting missing classes, unmapped labels, duplicates/leakage and
patient/visit split separation. "Healing" is never interpreted as "Healed".
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from PIL import Image

STAGES = ("Fresh", "Granulating", "Infected", "Chronic", "Healed")
ALIASES = {
    "fresh": "Fresh",
    "acute": "Fresh",
    "granulating": "Granulating",
    "granulation": "Granulating",
    "infected": "Infected",
    "chronic": "Chronic",
    "non-healing": "Chronic",
    "non healing": "Chronic",
    "healed": "Healed",
}
SPLITS = {"train": "train", "val": "val", "validation": "val", "test": "test"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}
GENERIC_DIRECTORIES = {"data", "dataset", "datasets", "images", "imgs", "raw"}
LIMITATIONS = [
    "Readiness metadata is declarative; label validity and patient identity "
    "still require clinical and governance review.",
    "No model is trained, no checkpoint is produced and no stage inference "
    "is enabled by this audit.",
    "Passing this gate does not establish licence clearance, clinical "
    "validation or diagnostic accuracy.",
]


def _key(value: str) -> str:
    return " ".join(value.strip().casefold().replace("_", "-").split())


def _has_identifier(value: Any) -> bool:
    # A literal placeholder does not establish a patient or visit group.
    return isinstance(value, str) and _key(value).replace(" ", "-") not in {
        "",
        "unknown",
        "unassigned",
        "not-reviewed",
        "not-available",
        "not-available-locally",
        "none",
        "null",
        "na",
        "n/a",
        "tbd",
        "pending",
    }


def canonical_stage(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return ALIASES.get(_key(value))


def _scan(root: Path, root_resolved: Path) -> dict[str, Any]:
    files = sorted(
        path
        for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
    )
    items: list[dict[str, Any]] = []
    invalid: list[str] = []
    ambiguous: list[str] = []
    unmapped_directories: set[str] = set()
    healing_directories: set[str] = set()
    for path in files:
        relative = path.relative_to(root).as_posix()
        try:
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(root_resolved):
                raise ValueError("image resolves outside dataset root")
            with Image.open(resolved) as image:
                rgb = image.convert("RGB")
                if rgb.width < 1 or rgb.height < 1:
                    raise ValueError("empty image")
                pixel_sha = hashlib.sha256(
                    str(rgb.size).encode("ascii") + rgb.tobytes()
                ).hexdigest()
        except Exception:
            invalid.append(relative)
            continue
        parts = path.relative_to(root).parts[:-1]
        stages = {canonical_stage(part) for part in parts}
        stages.discard(None)
        splits = {
            SPLITS[part.casefold()] for part in parts if part.casefold() in SPLITS
        }
        if len(stages) > 1 or len(splits) > 1:
            ambiguous.append(relative)
            continue
        folder_stage = next(iter(stages), None)
        folder_split = next(iter(splits), None)
        if folder_stage is None:
            candidate_parts = [
                part
                for part in parts
                if part.casefold() not in SPLITS
                and part.casefold() not in GENERIC_DIRECTORIES
            ]
            unmapped_directories.add(
                "/".join(candidate_parts) if candidate_parts else "<root>"
            )
        for part in parts:
            if _key(part) == "healing":
                healing_directories.add(part)
        items.append(
            dict(
                path=relative,
                pixel_sha256=pixel_sha,
                folder_stage=folder_stage,
                folder_split=folder_split,
            )
        )
    return dict(
        items=items,
        invalid_images=invalid,
        ambiguous_paths=ambiguous,
        unmapped_directories=sorted(unmapped_directories),
        healing_directories=sorted(healing_directories),
    )


def _read_manifest(
    manifest_path: Path, items_by_path: dict[str, dict[str, Any]], blockers: set[str]
) -> dict[str, Any]:
    try:
        raw = manifest_path.read_bytes()
        payload = json.loads(raw.decode("utf-8"))
        digest = hashlib.sha256(raw).hexdigest()
    except Exception:
        blockers.add("manifest_unreadable")
        return dict(
            provided=True,
            sha256=None,
            valid=False,
            label_provenance=None,
            patient_identity_verified=False,
            stage_definitions=None,
            row_count=0,
            rows={},
            recovery=None,
        )
    info: dict[str, Any] = dict(
        provided=True,
        sha256=digest,
        valid=True,
        label_provenance=None,
        patient_identity_verified=False,
        stage_definitions=None,
        row_count=0,
        rows={},
        recovery=None,
    )
    if not isinstance(payload, dict):
        blockers.add("manifest_invalid_structure")
        info["valid"] = False
        return info
    provenance = payload.get("label_provenance")
    if isinstance(provenance, str) and provenance.strip():
        info["label_provenance"] = provenance
    else:
        blockers.add("label_provenance_missing")
    verified = payload.get("patient_identity_verified")
    info["patient_identity_verified"] = verified is True
    if verified is not True:
        blockers.add("patient_identity_unverified")
    definitions = payload.get("stage_definitions")
    if (
        isinstance(definitions, dict)
        and set(definitions) == set(STAGES)
        and all(
            isinstance(value, str) and value.strip() for value in definitions.values()
        )
    ):
        info["stage_definitions"] = definitions
    else:
        blockers.add("stage_definitions_incomplete")
    rows = payload.get("rows")
    if not isinstance(rows, list):
        blockers.add("manifest_invalid_rows")
        info["valid"] = False
        return info
    info["row_count"] = len(rows)
    seen_paths: set[str] = set()
    missing_files: list[str] = []
    invalid_rows = 0
    invalid_stages = 0
    invalid_splits = 0
    invalid_identities = 0
    for row in rows:
        if not isinstance(row, dict):
            invalid_rows += 1
            continue
        raw_path = row.get("image_path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            invalid_rows += 1
            continue
        normalised = raw_path.strip().replace("\\", "/")
        candidate = Path(normalised)
        if candidate.is_absolute() or ".." in candidate.parts or not normalised:
            invalid_rows += 1
            continue
        relative = candidate.as_posix()
        if relative in seen_paths:
            invalid_rows += 1
            blockers.add("duplicate_manifest_paths")
            continue
        seen_paths.add(relative)
        if relative not in items_by_path:
            missing_files.append(relative)
            continue
        raw_stage = row.get("stage")
        if isinstance(raw_stage, str) and _key(raw_stage) == "healing":
            blockers.add("healing_is_not_healed")
        stage = canonical_stage(raw_stage)
        if stage is None:
            invalid_stages += 1
            blockers.add("unmapped_manifest_stage")
        split_raw = row.get("split")
        split = (
            SPLITS.get(split_raw.strip().casefold())
            if isinstance(split_raw, str)
            else None
        )
        if split is None:
            invalid_splits += 1
            blockers.add("invalid_manifest_split")
        patient = row.get("patient_id")
        visit = row.get("visit_id")
        patient_ok = _has_identifier(patient)
        visit_ok = _has_identifier(visit)
        if not (patient_ok and visit_ok):
            invalid_identities += 1
            blockers.add("manifest_identity_missing")
        if stage is not None and split is not None and patient_ok and visit_ok:
            info["rows"][relative] = dict(
                stage=stage,
                split=split,
                patient_id=patient.strip(),
                visit_id=visit.strip(),
            )
    missing_from_manifest = sorted(set(items_by_path) - seen_paths)
    if invalid_rows:
        blockers.add("invalid_manifest_rows")
    if missing_files:
        blockers.add("manifest_rows_missing_file")
    if missing_from_manifest:
        blockers.add("images_missing_from_manifest")
    info["valid"] = not any(
        (
            invalid_rows,
            invalid_stages,
            invalid_splits,
            invalid_identities,
            missing_files,
            missing_from_manifest,
            not info["label_provenance"],
            not info["patient_identity_verified"],
            not info["stage_definitions"],
        )
    )
    info.update(
        missing_manifest_files=missing_files,
        images_missing_from_manifest=missing_from_manifest,
        duplicate_or_invalid_rows=invalid_rows,
        invalid_stage_rows=invalid_stages,
        invalid_split_rows=invalid_splits,
        invalid_identity_rows=invalid_identities,
    )
    return info


def _duplicate_groups(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        grouped[item["pixel_sha256"]].append(item)
    groups = []
    for group in grouped.values():
        if len(group) < 2:
            continue
        stages = sorted({item["stage"] for item in group if item["stage"]})
        splits = sorted({item["split"] for item in group if item["split"]})
        kinds = []
        if len(stages) > 1:
            kinds.append("cross_class")
        if len(splits) > 1:
            kinds.append("cross_split")
        if not kinds:
            kinds.append("within_class_split")
        groups.append(
            dict(
                kind="+".join(kinds),
                paths=sorted(item["path"] for item in group),
                stages=stages,
                splits=splits,
            )
        )
    return groups


def audit_dataset(
    dataset: Path | str, manifest_path: Path | str | None = None
) -> dict[str, Any]:
    root = Path(dataset)
    blockers: set[str] = set()
    report: dict[str, Any] = dict(
        schema_version="1.0",
        task="wound_healing_stage_classification",
        intended_classes=list(STAGES),
        dataset_exists=root.is_dir(),
        image_files=0,
        decoded_images=0,
        invalid_images=[],
        ambiguous_paths=[],
        unmapped_stage_directories=[],
        healing_label_directories=[],
        counts_all={stage: 0 for stage in STAGES},
        counts_by_split={
            split: {stage: 0 for stage in STAGES} for split in ("train", "val", "test")
        },
        unassigned_split_images=0,
        duplicate_groups=[],
        duplicate_summary={
            "exact_groups": 0,
            "cross_class_groups": 0,
            "cross_split_groups": 0,
            "within_class_split_groups": 0,
        },
        manifest=dict(provided=manifest_path is not None),
        identity_checks={
            "patients": 0,
            "visits": 0,
            "patient_cross_split_count": 0,
            "visit_cross_split_count": 0,
            "visit_multiple_patient_count": 0,
        },
        blockers=[],
        training_ready=False,
        clinical_ready=False,
        five_stage_model_trained=False,
        stage_inference_enabled=False,
        limitations=list(LIMITATIONS),
    )
    if not root.is_dir():
        blockers.add("dataset_directory_missing")
        report["blockers"] = sorted(blockers)
        return report
    root_resolved = root.resolve()
    scanned = _scan(root, root_resolved)
    items = scanned["items"]
    report["image_files"] = (
        len(items) + len(scanned["invalid_images"]) + len(scanned["ambiguous_paths"])
    )
    report["decoded_images"] = len(items) + len(scanned["ambiguous_paths"])
    report["invalid_images"] = scanned["invalid_images"]
    report["ambiguous_paths"] = scanned["ambiguous_paths"]
    report["healing_label_directories"] = scanned["healing_directories"]
    if scanned["invalid_images"]:
        blockers.add("invalid_images")
    if scanned["ambiguous_paths"]:
        blockers.add("ambiguous_label_paths")
    if scanned["healing_directories"]:
        blockers.add("healing_is_not_healed")

    items_by_path = {item["path"]: item for item in items}
    manifest_info: dict[str, Any] | None = None
    if manifest_path is not None:
        manifest_info = _read_manifest(Path(manifest_path), items_by_path, blockers)
        rows = manifest_info.pop("rows", {})
        for item in items:
            # The manifest is authoritative: never fall back to folder names
            # for images that are missing or have an invalid manifest row.
            item.update(
                root_stage=item["folder_stage"],
                stage=None,
                split=None,
                patient_id=None,
                visit_id=None,
            )
            row = rows.get(item["path"])
            if row is None:
                continue
            if (
                item["folder_stage"] is not None
                and item["folder_stage"] != row["stage"]
            ):
                blockers.add("manifest_folder_label_mismatch")
            if (
                item["folder_split"] is not None
                and item["folder_split"] != row["split"]
            ):
                blockers.add("manifest_folder_split_mismatch")
            item["stage"] = row["stage"]
            item["split"] = row["split"]
            item["patient_id"] = row["patient_id"]
            item["visit_id"] = row["visit_id"]
        manifest_info["matched_rows"] = len(rows)
        report["manifest"] = manifest_info
    else:
        for item in items:
            item["stage"] = item["folder_stage"]
            item["split"] = item["folder_split"]
            item["patient_id"] = None
            item["visit_id"] = None
        report["unmapped_stage_directories"] = scanned["unmapped_directories"]
        if scanned["unmapped_directories"]:
            blockers.add("unmapped_stage_labels")
        blockers.update(
            {
                "patient_identity_unverified",
                "label_provenance_missing",
                "stage_definitions_missing",
            }
        )

    unlabeled = sum(item["stage"] is None for item in items)
    if unlabeled and manifest_path is not None:
        blockers.add("unmapped_stage_labels")
    for item in items:
        stage = item.get("stage")
        split = item.get("split")
        if stage in STAGES:
            report["counts_all"][stage] += 1
            if split in report["counts_by_split"]:
                report["counts_by_split"][split][stage] += 1
            else:
                report["unassigned_split_images"] += 1
        else:
            report["unassigned_split_images"] += 1
    missing_overall = [stage for stage in STAGES if report["counts_all"][stage] == 0]
    missing_by_split = {
        split: [
            stage for stage in STAGES if report["counts_by_split"][split][stage] == 0
        ]
        for split in ("train", "val", "test")
    }
    report["missing_classes_overall"] = missing_overall
    report["missing_classes_by_split"] = missing_by_split
    if missing_overall:
        blockers.add("missing_stage_classes")
    if any(missing_by_split.values()):
        blockers.add("incomplete_split_class_coverage")

    duplicate_groups = _duplicate_groups(items)
    report["duplicate_groups"] = duplicate_groups
    report["duplicate_summary"] = {
        "exact_groups": len(duplicate_groups),
        "cross_class_groups": sum(
            "cross_class" in group["kind"] for group in duplicate_groups
        ),
        "cross_split_groups": sum(
            "cross_split" in group["kind"] for group in duplicate_groups
        ),
        "within_class_split_groups": sum(
            group["kind"] == "within_class_split" for group in duplicate_groups
        ),
    }
    if duplicate_groups:
        blockers.add("exact_duplicate_images")
    if report["duplicate_summary"]["cross_class_groups"]:
        blockers.add("cross_class_duplicate_images")
    if report["duplicate_summary"]["cross_split_groups"]:
        blockers.add("cross_split_duplicate_images")

    if manifest_path is not None:
        by_patient: dict[str, set[str]] = defaultdict(set)
        by_visit: dict[str, set[str]] = defaultdict(set)
        visit_patients: dict[str, set[str]] = defaultdict(set)
        for item in items:
            patient = item.get("patient_id")
            visit = item.get("visit_id")
            split = item.get("split")
            if patient and split:
                by_patient[patient].add(split)
            if visit and split:
                by_visit[visit].add(split)
            if visit and patient:
                visit_patients[visit].add(patient)
        patient_leaks = sum(len(splits) > 1 for splits in by_patient.values())
        visit_leaks = sum(len(splits) > 1 for splits in by_visit.values())
        visit_conflicts = sum(len(patients) > 1 for patients in visit_patients.values())
        report["identity_checks"] = dict(
            patients=len(by_patient),
            visits=len(by_visit),
            patient_cross_split_count=patient_leaks,
            visit_cross_split_count=visit_leaks,
            visit_multiple_patient_count=visit_conflicts,
        )
        if patient_leaks:
            blockers.add("patient_crosses_splits")
        if visit_leaks:
            blockers.add("visit_crosses_splits")
        if visit_conflicts:
            blockers.add("visit_multiple_patients")

    report["blockers"] = sorted(blockers)
    report["training_ready"] = not blockers
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Audit five-stage wound healing dataset readiness"
    )
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = audit_dataset(args.dataset, args.manifest)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.output is not None:
        if args.output.exists():
            raise SystemExit("Refusing to overwrite existing readiness report")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as dest:
            dest.write(text + "\n")
    # Never copy filenames, free text or record identifiers to console logs.
    public = (
        "task",
        "image_files",
        "decoded_images",
        "counts_by_split",
        "identity_checks",
        "duplicate_summary",
        "blockers",
        "training_ready",
        "clinical_ready",
        "five_stage_model_trained",
        "stage_inference_enabled",
    )
    print(json.dumps({key: report[key] for key in public}, sort_keys=True))


if __name__ == "__main__":
    main()
