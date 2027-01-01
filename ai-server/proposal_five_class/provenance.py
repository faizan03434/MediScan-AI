"""Read-only split provenance capture and integrity checks."""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CLASS_NAMES, TrainingConfig
from .errors import ProvenanceError
from .runtime import sha256_file


@dataclass(frozen=True)
class SplitProvenance:
    split_dir: Path
    train_csv: Path
    validation_csv: Path
    split_manifest: Path
    split_config: Path
    train_csv_sha256: str
    validation_csv_sha256: str
    split_manifest_sha256: str
    split_config_sha256: str
    split_seed: int | None
    split_strategy: str | None
    label_status: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "split_dir": str(self.split_dir),
            "train_csv": {
                "path": str(self.train_csv),
                "sha256": self.train_csv_sha256,
            },
            "validation_csv": {
                "path": str(self.validation_csv),
                "sha256": self.validation_csv_sha256,
            },
            "split_manifest_csv": {
                "path": str(self.split_manifest),
                "sha256": self.split_manifest_sha256,
            },
            "split_config_json": {
                "path": str(self.split_config),
                "sha256": self.split_config_sha256,
            },
            "split_seed": self.split_seed,
            "split_strategy": self.split_strategy,
            "label_status": self.label_status,
            "test_csv_accessed": False,
            "note": (
                "Train/validation CSVs and the split manifest/config are hashed for "
                "provenance only. test.csv is never read, loaded, or evaluated by "
                "the training command."
            ),
        }


def _require_file(path: Path, label: str) -> None:
    if not Path(path).is_file():
        raise ProvenanceError(f"{label} not found: {path}")


def load_split_provenance(config: TrainingConfig) -> SplitProvenance:
    train_csv = Path(config.train_csv)
    validation_csv = Path(config.validation_csv)
    split_manifest = Path(config.split_manifest)
    split_config = Path(config.split_config)
    _require_file(train_csv, "Train CSV")
    _require_file(validation_csv, "Validation CSV")
    _require_file(split_manifest, "Split manifest CSV")
    _require_file(split_config, "Split config JSON")

    # Validate the split manifest header without loading its rows.
    try:
        with split_manifest.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle)
            header = next(reader, None)
    except OSError as exc:
        raise ProvenanceError(f"Cannot read split manifest header: {split_manifest}: {exc}") from exc
    if not header:
        raise ProvenanceError(f"Split manifest has no header: {split_manifest}")
    if len(set(header)) != len(header):
        raise ProvenanceError(f"Split manifest has duplicate columns: {split_manifest}")
    required_manifest_columns = {
        "relative_path",
        "proposed_class",
        "partition",
        "label_status",
    }
    missing_manifest = sorted(required_manifest_columns - set(header))
    if missing_manifest:
        raise ProvenanceError(
            f"Split manifest is missing required column(s): {missing_manifest}"
        )

    try:
        split_payload = json.loads(split_config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProvenanceError(f"Cannot parse split config JSON: {split_config}: {exc}") from exc
    if not isinstance(split_payload, dict):
        raise ProvenanceError("Split config JSON root must be an object.")
    split_section = split_payload.get("split")
    if not isinstance(split_section, dict):
        raise ProvenanceError("Split config JSON is missing the 'split' object.")
    if split_section.get("class_order") != list(CLASS_NAMES):
        raise ProvenanceError(
            "Split config class_order does not match the required five-class order "
            f"{list(CLASS_NAMES)}: got {split_section.get('class_order')!r}"
        )
    label_status = split_section.get("label_status")
    if not isinstance(label_status, str) or not label_status.strip():
        raise ProvenanceError("Split config is missing split.label_status.")
    split_seed = split_section.get("seed")
    if split_seed is not None and not isinstance(split_seed, int):
        raise ProvenanceError(f"Split config split.seed must be an integer, got {split_seed!r}")
    split_strategy = split_section.get("split_strategy")
    if split_strategy is not None and not isinstance(split_strategy, str):
        raise ProvenanceError("Split config split.split_strategy must be a string.")

    return SplitProvenance(
        split_dir=train_csv.parent,
        train_csv=train_csv,
        validation_csv=validation_csv,
        split_manifest=split_manifest,
        split_config=split_config,
        train_csv_sha256=sha256_file(train_csv),
        validation_csv_sha256=sha256_file(validation_csv),
        split_manifest_sha256=sha256_file(split_manifest),
        split_config_sha256=sha256_file(split_config),
        split_seed=split_seed,
        split_strategy=split_strategy,
        label_status=label_status,
    )


def assert_provenance_unchanged(provenance: SplitProvenance) -> None:
    checks = (
        ("train_csv", provenance.train_csv, provenance.train_csv_sha256),
        ("validation_csv", provenance.validation_csv, provenance.validation_csv_sha256),
        ("split_manifest", provenance.split_manifest, provenance.split_manifest_sha256),
        ("split_config", provenance.split_config, provenance.split_config_sha256),
    )
    for label, path, expected in checks:
        if not path.is_file():
            raise ProvenanceError(f"{label} disappeared during training/smoke run: {path}")
        actual = sha256_file(path)
        if actual != expected:
            raise ProvenanceError(
                f"{label} changed during the run: {path} "
                f"(expected {expected}, got {actual})"
            )
