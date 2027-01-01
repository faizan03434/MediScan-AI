"""Checkpoint compatibility, durable atomic writes, and recovery packaging.

This module deliberately contains no image-loading or model-building code.
Resume validation happens before any new artifact is written, and every
replacement is staged in the target directory before an atomic ``os.replace``.
"""
from __future__ import annotations

import csv
import hashlib
import math
import os
import uuid
import zipfile
from pathlib import Path
from typing import Any, Iterable

import torch

from .config import (
    ADAMW_BETAS,
    ADAMW_EPS,
    ADAMW_WEIGHT_DECAY,
    CAVEATS,
    CLASS_NAMES,
    IMAGENET_MEAN,
    IMAGENET_STD,
    IMAGE_SIZE,
    LABEL_SMOOTHING,
    NUM_CLASSES,
    ONECYCLE_ANNEAL_STRATEGY,
    ONECYCLE_DIV_FACTOR,
    ONECYCLE_FINAL_DIV_FACTOR,
    ONECYCLE_PCT_START,
    RESIZE_SHORT_SIDE,
    TRAIN_AUGMENTATION_SPEC,
    TRAIN_TRANSFORM_SPEC,
    VALIDATION_TRANSFORM_SPEC,
    TrainingConfig,
    get_architecture_spec,
)
from .errors import CheckpointError, TrainingError
from .provenance import SplitProvenance
from .runtime import sha256_file
from .safe_checkpoint import (
    CHECKPOINT_FORMAT_VERSION,
    safe_load_checkpoint_payload,
    validate_checkpoint_basic_payload,
)

RECOVERY_ARCHIVE_NAME = "mediscan_effnet_b3_recovery_artifacts.zip"
RECOVERY_SUMS_NAME = "SHA256SUMS.txt"
RECOVERY_REQUIRED_FILES: tuple[str, ...] = (
    "best_model.pth",
    "last_checkpoint.pth",
    "config.json",
    "environment.json",
    "run_summary.json",
    "train_log.csv",
    "training.log",
    "validation_metrics.csv",
    "validation_per_class_metrics.csv",
)


def _temporary_sibling(target: Path, *, tag: str = "tmp") -> Path:
    return target.with_name(f".{target.name}.{tag}-{os.getpid()}-{uuid.uuid4().hex}")


def _fsync_directory_best_effort(directory: Path) -> None:
    """Fsync a directory where supported (POSIX); harmless no-op on Windows."""
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def torch_save_atomic(payload: Any, path: Path) -> None:
    """Atomically replace ``path`` with a torch serialization of ``payload``.

    The temporary file is created in the same directory, flushed and fsynced,
    then moved into place with ``os.replace``. A failed write/verify never
    removes or truncates an existing valid target file.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = _temporary_sibling(target)
    try:
        with temporary.open("wb") as handle:
            torch.save(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        _fsync_directory_best_effort(target.parent)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def csv_write_atomic(
    path: Path, fieldnames: list[str], rows: Iterable[dict[str, Any]]
) -> None:
    """Atomically rewrite a CSV file with a fixed header and all supplied rows."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = _temporary_sibling(target)
    try:
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="raise")
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        _fsync_directory_best_effort(target.parent)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def load_checkpoint(path: Path, *, map_location: Any) -> dict[str, Any]:
    """Load a resume checkpoint with fail-closed safe deserialization.

    Uses ``weights_only=True`` only (no full-pickle fallback) and performs
    basic payload/metadata/finite-tensor checks before returning. Full
    training-plan compatibility is validated by the caller.
    """
    checkpoint_path = Path(path)
    if not checkpoint_path.is_file():
        raise CheckpointError(f"Resume checkpoint not found: {checkpoint_path}")
    try:
        payload = safe_load_checkpoint_payload(
            checkpoint_path, map_location=map_location
        )
        return validate_checkpoint_basic_payload(payload)
    except CheckpointError as exc:
        raise CheckpointError(
            f"Failed to load resume checkpoint {checkpoint_path}: {exc}"
        ) from exc


def _config_section(config_doc: dict[str, Any], *keys: str) -> dict[str, Any]:
    current: Any = config_doc
    path = []
    for key in keys:
        path.append(str(key))
        if not isinstance(current, dict) or key not in current:
            raise TrainingError(
                "Invalid checkpoint config: missing section "
                f"{'.'.join(path)}."
            )
        current = current[key]
    if not isinstance(current, dict):
        raise TrainingError(
            f"Invalid checkpoint config: {'.'.join(path)} must be an object."
        )
    return current


def _require_equal(field: str, expected: Any, actual: Any) -> None:
    # Treat bool/int distinctly where relevant and normalize numeric values.
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            raise TrainingError(
                f"Incompatible checkpoint for {field}: expected {expected!r}, "
                f"found {actual!r}."
            )
        if not (math.isfinite(float(actual)) and float(actual) == float(expected)):
            raise TrainingError(
                f"Incompatible checkpoint for {field}: expected {expected!r}, "
                f"found {actual!r}."
            )
        return
    if expected != actual:
        raise TrainingError(
            f"Incompatible checkpoint for {field}: expected {expected!r}, "
            f"found {actual!r}."
        )


def _require_key(mapping: dict[str, Any], key: str, label: str) -> Any:
    if key not in mapping:
        raise TrainingError(f"Invalid checkpoint: missing {label}.{key}.")
    return mapping[key]


def validate_checkpoint_compatibility(
    checkpoint: dict[str, Any],
    *,
    config: TrainingConfig,
    provenance: SplitProvenance,
    steps_per_epoch: int,
    use_amp: bool,
) -> None:
    """Reject any checkpoint whose architecture/split/training plan differs."""
    required_top_level = (
        "architecture",
        "num_classes",
        "class_names",
        "epoch",
        "global_step",
        "best_epoch",
        "best_val_macro_f1",
        "epochs_without_improvement",
        "early_stopped",
        "model_state_dict",
        "optimizer_state_dict",
        "scheduler_state_dict",
        "grad_scaler_state_dict",
        "config",
        "split_provenance",
        "label_status",
        "caveats",
        "rng_state",
    )
    missing = [key for key in required_top_level if key not in checkpoint]
    if missing:
        raise TrainingError(
            "Invalid/incomplete checkpoint payload; missing required key(s): "
            + ", ".join(missing)
        )
    config_doc = checkpoint["config"]
    if not isinstance(config_doc, dict):
        raise TrainingError("Invalid checkpoint: config must be an object.")
    if checkpoint.get("format_version", CHECKPOINT_FORMAT_VERSION) != CHECKPOINT_FORMAT_VERSION:
        raise TrainingError(
            "Incompatible checkpoint format_version: "
            f"expected {CHECKPOINT_FORMAT_VERSION!r}, "
            f"found {checkpoint.get('format_version')!r}."
        )
    if not isinstance(checkpoint["model_state_dict"], dict):
        raise TrainingError("Invalid checkpoint: model_state_dict must be a state dict mapping.")
    if not isinstance(checkpoint["optimizer_state_dict"], dict):
        raise TrainingError("Invalid checkpoint: optimizer_state_dict must be a state dict mapping.")
    if not isinstance(checkpoint["scheduler_state_dict"], dict):
        raise TrainingError("Invalid checkpoint: scheduler_state_dict must be a state dict mapping.")
    rng_state = checkpoint["rng_state"]
    if not isinstance(rng_state, dict):
        raise TrainingError("Invalid checkpoint: rng_state must be an object.")
    for rng_key in ("python", "numpy", "torch_cpu", "train_dataloader_generator"):
        if rng_key not in rng_state:
            raise TrainingError(f"Invalid checkpoint: missing rng_state.{rng_key}.")
    if rng_state.get("train_dataloader_generator") is None:
        raise TrainingError(
            "Invalid checkpoint: rng_state.train_dataloader_generator is missing; "
            "exact DataLoader shuffle-state restoration is required."
        )
    if "torch_cuda" not in rng_state:
        raise TrainingError("Invalid checkpoint: missing rng_state.torch_cuda.")

    # Architecture / model definition.
    architecture_spec = get_architecture_spec(config.architecture)
    _require_equal("architecture", architecture_spec.architecture_name, checkpoint["architecture"])
    model_cfg = _config_section(config_doc, "model")
    _require_equal(
        "config.model.architecture",
        architecture_spec.architecture_name,
        model_cfg.get("architecture"),
    )
    _require_equal(
        "config.model.implementation",
        architecture_spec.implementation,
        model_cfg.get("implementation"),
    )
    _require_equal(
        "config.model.backbone",
        architecture_spec.backbone,
        model_cfg.get("backbone"),
    )
    classifier_cfg = model_cfg.get("classifier")
    if not isinstance(classifier_cfg, dict):
        raise TrainingError("Invalid checkpoint config: model.classifier must be an object.")
    _require_equal(
        "model.classifier.structure",
        architecture_spec.classifier_structure,
        classifier_cfg.get("structure"),
    )
    _require_equal(
        "model.classifier.dropout",
        architecture_spec.dropout,
        classifier_cfg.get("dropout"),
    )
    _require_equal("model.classifier.out_features", NUM_CLASSES, classifier_cfg.get("out_features"))
    _require_equal(
        "model.classifier.in_features",
        architecture_spec.classifier_in_features,
        classifier_cfg.get("in_features"),
    )
    _require_equal("model.classifier.bias", True, classifier_cfg.get("bias"))
    _require_equal("config.model.num_classes", NUM_CLASSES, model_cfg.get("num_classes"))
    _require_equal(
        "config.model.class_order", list(CLASS_NAMES), model_cfg.get("class_order")
    )
    _require_equal(
        "config.model.output_shape",
        ["batch", NUM_CLASSES],
        model_cfg.get("output_shape"),
    )

    # Class order and label semantics.
    _require_equal("class_names", list(CLASS_NAMES), checkpoint["class_names"])
    _require_equal("num_classes", NUM_CLASSES, checkpoint["num_classes"])
    _require_equal("config.class_order", list(CLASS_NAMES), config_doc.get("class_order"))
    _require_equal(
        "config.class_to_index",
        {name: index for index, name in enumerate(CLASS_NAMES)},
        config_doc.get("class_to_index"),
    )
    _require_equal("label_status", provenance.label_status, checkpoint["label_status"])
    _require_equal("config.label_status", provenance.label_status, config_doc.get("label_status"))

    # Split provenance hashes (train/validation/manifest/config) must match exactly.
    checkpoint_prov = checkpoint["split_provenance"]
    if not isinstance(checkpoint_prov, dict):
        raise TrainingError("Invalid checkpoint: split_provenance must be an object.")
    expected_hashes = {
        "train_csv": provenance.train_csv_sha256,
        "validation_csv": provenance.validation_csv_sha256,
        "split_manifest_csv": provenance.split_manifest_sha256,
        "split_config_json": provenance.split_config_sha256,
    }
    for label, expected_hash in expected_hashes.items():
        entry = checkpoint_prov.get(label)
        if not isinstance(entry, dict):
            raise TrainingError(
                f"Invalid checkpoint split_provenance: missing {label}.sha256."
            )
        _require_equal(
            f"split_provenance.{label}.sha256", expected_hash, entry.get("sha256")
        )
    config_prov = config_doc.get("split_provenance")
    if isinstance(config_prov, dict):
        for label, expected_hash in expected_hashes.items():
            entry = config_prov.get(label)
            if isinstance(entry, dict):
                _require_equal(
                    f"config.split_provenance.{label}.sha256",
                    expected_hash,
                    entry.get("sha256"),
                )

    # Data/training plan compatibility.
    training_cfg = _config_section(config_doc, "training")
    _require_equal("training.epochs_max (total planned epochs)", config.epochs, training_cfg.get("epochs_max"))
    _require_equal("training.batch_size", config.batch_size, training_cfg.get("batch_size"))

    optimizer_cfg = _config_section(config_doc, "training", "optimizer")
    _require_equal("training.optimizer.name", "AdamW", optimizer_cfg.get("name"))
    _require_equal("training.optimizer.learning_rate", config.learning_rate, optimizer_cfg.get("learning_rate"))
    _require_equal("training.optimizer.weight_decay", ADAMW_WEIGHT_DECAY, optimizer_cfg.get("weight_decay"))
    _require_equal("training.optimizer.betas", list(ADAMW_BETAS), optimizer_cfg.get("betas"))
    _require_equal("training.optimizer.eps", ADAMW_EPS, optimizer_cfg.get("eps"))

    scheduler_cfg = _config_section(config_doc, "training", "scheduler")
    total_steps = int(config.epochs) * int(steps_per_epoch)
    _require_equal("training.scheduler.name", "OneCycleLR", scheduler_cfg.get("name"))
    _require_equal("training.scheduler.max_lr", config.learning_rate, scheduler_cfg.get("max_lr"))
    _require_equal("training.scheduler.epochs (total planned epochs)", config.epochs, scheduler_cfg.get("epochs"))
    _require_equal("training.scheduler.steps_per_epoch", steps_per_epoch, scheduler_cfg.get("steps_per_epoch"))
    _require_equal("training.scheduler.total_steps", total_steps, scheduler_cfg.get("total_steps"))
    _require_equal("training.scheduler.pct_start", ONECYCLE_PCT_START, scheduler_cfg.get("pct_start"))
    _require_equal(
        "training.scheduler.anneal_strategy",
        ONECYCLE_ANNEAL_STRATEGY,
        scheduler_cfg.get("anneal_strategy"),
    )
    _require_equal("training.scheduler.cycle_momentum", False, scheduler_cfg.get("cycle_momentum"))
    _require_equal("training.scheduler.div_factor", ONECYCLE_DIV_FACTOR, scheduler_cfg.get("div_factor"))
    _require_equal(
        "training.scheduler.final_div_factor",
        ONECYCLE_FINAL_DIV_FACTOR,
        scheduler_cfg.get("final_div_factor"),
    )

    loss_cfg = _config_section(config_doc, "training", "loss")
    _require_equal("training.loss.label_smoothing", LABEL_SMOOTHING, loss_cfg.get("label_smoothing"))
    _require_equal("training.loss.class_weights", None, loss_cfg.get("class_weights"))

    early_cfg = _config_section(config_doc, "training", "early_stopping")
    _require_equal("training.early_stopping.monitor", "validation_macro_f1", early_cfg.get("monitor"))
    _require_equal("training.early_stopping.mode", "max", early_cfg.get("mode"))
    _require_equal("training.early_stopping.patience", config.patience, early_cfg.get("patience"))

    mp_cfg = _config_section(config_doc, "training", "mixed_precision")
    _require_equal("training.mixed_precision.enabled", bool(use_amp), mp_cfg.get("enabled"))

    runtime_cfg = _config_section(config_doc, "runtime")
    _require_equal("runtime.seed", config.seed, runtime_cfg.get("seed"))
    _require_equal("runtime.num_workers", config.num_workers, runtime_cfg.get("num_workers"))

    preprocessing = _config_section(config_doc, "image_preprocessing")
    expected_preprocessing = {
        "color_mode": "RGB",
        "exif_transpose": True,
        "resize_short_side": RESIZE_SHORT_SIDE,
        "resize_interpolation": "bicubic",
        "crop": f"center_crop_{IMAGE_SIZE}",
        "output_size": [IMAGE_SIZE, IMAGE_SIZE],
        "tensor_layout": "NCHW",
        "imagenet_mean": list(IMAGENET_MEAN),
        "imagenet_std": list(IMAGENET_STD),
        "train_transform": list(TRAIN_TRANSFORM_SPEC),
        "train_augmentation": TRAIN_AUGMENTATION_SPEC,
        "validation_transform": list(VALIDATION_TRANSFORM_SPEC),
        "validation_augmentation": None,
    }
    for key, expected_value in expected_preprocessing.items():
        _require_equal(f"image_preprocessing.{key}", expected_value, preprocessing.get(key))

    # Epoch/step/best-metric invariants.
    epoch = checkpoint["epoch"]
    global_step = checkpoint["global_step"]
    best_epoch = checkpoint["best_epoch"]
    epochs_without_improvement = checkpoint["epochs_without_improvement"]
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        raise TrainingError(f"Invalid checkpoint epoch: expected positive int, got {epoch!r}.")
    if epoch > config.epochs:
        raise TrainingError(
            f"Incompatible checkpoint epoch {epoch}: exceeds planned epochs "
            f"{config.epochs}."
        )
    if epoch >= config.epochs:
        raise TrainingError(
            f"Checkpoint already completed all planned epochs ({epoch}/{config.epochs}); "
            "there are no remaining epochs to resume. Refusing to repeat completed epochs."
        )
    if isinstance(global_step, bool) or not isinstance(global_step, int):
        raise TrainingError(f"Invalid checkpoint global_step: {global_step!r}.")
    expected_global_step = epoch * steps_per_epoch
    _require_equal("global_step (epoch * steps_per_epoch)", expected_global_step, global_step)
    scheduler_last_epoch = checkpoint["scheduler_state_dict"].get("last_epoch")
    _require_equal(
        "scheduler_state_dict.last_epoch (must equal global_step)",
        global_step,
        scheduler_last_epoch,
    )
    if best_epoch is None or isinstance(best_epoch, bool) or not isinstance(best_epoch, int):
        raise TrainingError(f"Invalid checkpoint best_epoch: {best_epoch!r}.")
    if not (1 <= best_epoch <= epoch):
        raise TrainingError(
            f"Invalid checkpoint best_epoch {best_epoch} for completed epoch {epoch}."
        )
    history = checkpoint.get("history")
    if not isinstance(history, list):
        raise TrainingError(
            "Invalid checkpoint: history is required for exact resume and must be a list."
        )
    if len(history) != epoch:
        raise TrainingError(
            "Invalid checkpoint: history must contain one entry per completed epoch; "
            f"found {len(history)} entr{'y' if len(history) == 1 else 'ies'} for "
            f"epoch={epoch}."
        )
    for expected_epoch, entry in enumerate(history, start=1):
        if not isinstance(entry, dict):
            raise TrainingError(
                f"Invalid checkpoint history entry {expected_epoch}: expected an object."
            )
        _require_equal(
            f"history[{expected_epoch}].epoch", expected_epoch, entry.get("epoch")
        )
        if not isinstance(entry.get("train"), dict):
            raise TrainingError(
                f"Invalid checkpoint history entry {expected_epoch}: missing train row."
            )
        if not isinstance(entry.get("validation"), dict):
            raise TrainingError(
                f"Invalid checkpoint history entry {expected_epoch}: missing validation row."
            )
        per_class = entry.get("per_class")
        if not isinstance(per_class, list) or len(per_class) != NUM_CLASSES:
            raise TrainingError(
                f"Invalid checkpoint history entry {expected_epoch}: expected "
                f"{NUM_CLASSES} per-class rows."
            )
        if not isinstance(entry.get("log_line"), str) or not entry["log_line"]:
            raise TrainingError(
                f"Invalid checkpoint history entry {expected_epoch}: missing log line."
            )
    elapsed_seconds = checkpoint.get("elapsed_seconds", 0.0)
    if (
        isinstance(elapsed_seconds, bool)
        or not isinstance(elapsed_seconds, (int, float))
        or not math.isfinite(float(elapsed_seconds))
        or float(elapsed_seconds) < 0
    ):
        raise TrainingError(
            f"Invalid checkpoint elapsed_seconds: {elapsed_seconds!r}."
        )
    best_f1 = checkpoint["best_val_macro_f1"]
    if isinstance(best_f1, bool) or not isinstance(best_f1, (int, float)) or not math.isfinite(float(best_f1)):
        raise TrainingError(f"Invalid checkpoint best_val_macro_f1: {best_f1!r}.")
    if (
        isinstance(epochs_without_improvement, bool)
        or not isinstance(epochs_without_improvement, int)
        or epochs_without_improvement < 0
    ):
        raise TrainingError(
            "Invalid checkpoint epochs_without_improvement: "
            f"{epochs_without_improvement!r}."
        )
    if not isinstance(checkpoint["early_stopped"], bool):
        raise TrainingError("Invalid checkpoint early_stopped flag: expected bool.")
    if not isinstance(checkpoint["caveats"], list) or not checkpoint["caveats"]:
        raise TrainingError("Invalid checkpoint caveats metadata.")
    # CAVEATS is part of the package contract; ensure it was not edited in the checkpoint.
    _require_equal("caveats", list(CAVEATS), checkpoint["caveats"])


def restore_rng_states(
    rng_state: dict[str, Any],
    *,
    train_generator: torch.Generator | None,
    cuda_available: bool,
) -> None:
    """Restore Python/NumPy/PyTorch CPU+all-CUDA RNG and DataLoader generator state."""
    import random

    import numpy as np

    try:
        random.setstate(rng_state["python"])
        np.random.set_state(rng_state["numpy"])
        torch_cpu_state = rng_state["torch_cpu"]
        if not isinstance(torch_cpu_state, torch.Tensor):
            torch_cpu_state = torch.tensor(torch_cpu_state, dtype=torch.uint8)
        torch.set_rng_state(torch_cpu_state.detach().to("cpu", dtype=torch.uint8))
        generator_state = rng_state.get("train_dataloader_generator")
        if train_generator is not None and generator_state is not None:
            if not isinstance(generator_state, torch.Tensor):
                generator_state = torch.tensor(generator_state, dtype=torch.uint8)
            train_generator.set_state(generator_state.detach().to("cpu", dtype=torch.uint8))
        cuda_state = rng_state.get("torch_cuda")
        if cuda_available and cuda_state is not None:
            states = list(cuda_state)
            if len(states) != torch.cuda.device_count():
                raise TrainingError(
                    "Incompatible CUDA RNG state count in checkpoint: "
                    f"checkpoint has {len(states)} device(s), current environment has "
                    f"{torch.cuda.device_count()}."
                )
            normalized = [
                state.detach().to("cpu", dtype=torch.uint8)
                if isinstance(state, torch.Tensor)
                else torch.tensor(state, dtype=torch.uint8)
                for state in states
            ]
            torch.cuda.set_rng_state_all(normalized)
    except TrainingError:
        raise
    except Exception as exc:
        raise TrainingError(
            f"Failed to restore RNG state from checkpoint: {type(exc).__name__}: {exc}"
        ) from exc


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _format_sha256sums(hashes: dict[str, str]) -> str:
    lines = []
    for name in RECOVERY_REQUIRED_FILES:
        lines.append(f"{hashes[name]}  {name}")
    return "\n".join(lines) + "\n"


def verify_recovery_archive(
    zip_path: Path,
    *,
    expected_hashes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Verify ZIP CRC integrity, exact member set, and SHA256SUMS contents."""
    archive_path = Path(zip_path)
    if not archive_path.is_file():
        raise TrainingError(f"Recovery archive not found: {archive_path}")
    expected_names = set(RECOVERY_REQUIRED_FILES) | {RECOVERY_SUMS_NAME}
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            bad_member = archive.testzip()
            if bad_member is not None:
                raise TrainingError(
                    f"Recovery archive failed CRC integrity check at member: {bad_member}"
                )
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise TrainingError("Recovery archive contains duplicate member names.")
            if set(names) != expected_names:
                missing = sorted(expected_names - set(names))
                extra = sorted(set(names) - expected_names)
                raise TrainingError(
                    "Recovery archive member mismatch: "
                    f"missing={missing}, unexpected={extra}"
                )
            member_hashes: dict[str, str] = {}
            for name in RECOVERY_REQUIRED_FILES:
                member_hashes[name] = _sha256_bytes(archive.read(name))
            sums_bytes = archive.read(RECOVERY_SUMS_NAME)
            try:
                sums_text = sums_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise TrainingError(
                    f"Recovery archive {RECOVERY_SUMS_NAME} is not valid UTF-8."
                ) from exc
    except zipfile.BadZipFile as exc:
        raise TrainingError(f"Recovery archive is not a valid ZIP file: {exc}") from exc
    except OSError as exc:
        raise TrainingError(f"Cannot read recovery archive {archive_path}: {exc}") from exc

    parsed: dict[str, str] = {}
    for line in sums_text.splitlines():
        if not line.strip():
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise TrainingError(
                f"Malformed line in recovery {RECOVERY_SUMS_NAME}: {line!r}"
            )
        digest, name = parts[0].strip().lower(), parts[1].strip()
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise TrainingError(
                f"Malformed SHA-256 digest in recovery {RECOVERY_SUMS_NAME}: {line!r}"
            )
        if name in parsed:
            raise TrainingError(
                f"Duplicate entry for {name!r} in recovery {RECOVERY_SUMS_NAME}."
            )
        parsed[name] = digest
    if set(parsed) != set(RECOVERY_REQUIRED_FILES):
        missing = sorted(set(RECOVERY_REQUIRED_FILES) - set(parsed))
        extra = sorted(set(parsed) - set(RECOVERY_REQUIRED_FILES))
        raise TrainingError(
            f"Recovery {RECOVERY_SUMS_NAME} entry mismatch: "
            f"missing={missing}, unexpected={extra}"
        )
    for name in RECOVERY_REQUIRED_FILES:
        if parsed[name] != member_hashes[name]:
            raise TrainingError(
                f"Recovery archive SHA-256 mismatch for {name}: "
                f"{RECOVERY_SUMS_NAME} has {parsed[name]}, member has {member_hashes[name]}."
            )
    if expected_hashes is not None:
        for name in RECOVERY_REQUIRED_FILES:
            expected = expected_hashes.get(name)
            if expected is not None and member_hashes[name] != expected:
                raise TrainingError(
                    f"Recovery archive member {name} does not match source artifact hash."
                )
    return {
        "members": list(RECOVERY_REQUIRED_FILES) + [RECOVERY_SUMS_NAME],
        "artifact_sha256": member_hashes,
        "sha256sums_sha256": _sha256_bytes(sums_bytes),
    }


def package_recovery_artifacts(
    output_dir: Path,
    *,
    zip_path: Path | None = None,
) -> dict[str, Any]:
    """Create and verify ``mediscan_effnet_b3_recovery_artifacts.zip`` atomically."""
    out_dir = Path(output_dir)
    target = (
        Path(zip_path)
        if zip_path is not None
        else out_dir / RECOVERY_ARCHIVE_NAME
    )
    missing = [
        name for name in RECOVERY_REQUIRED_FILES if not (out_dir / name).is_file()
    ]
    if missing:
        raise TrainingError(
            "Cannot package recovery artifacts; missing required file(s): "
            + ", ".join(missing)
        )
    hashes = {name: sha256_file(out_dir / name) for name in RECOVERY_REQUIRED_FILES}
    sums_text = _format_sha256sums(hashes)

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = _temporary_sibling(target, tag="zip-tmp")
    try:
        with zipfile.ZipFile(
            temporary,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            allowZip64=True,
        ) as archive:
            for name in RECOVERY_REQUIRED_FILES:
                archive.write(out_dir / name, arcname=name)
            archive.writestr(RECOVERY_SUMS_NAME, sums_text.encode("utf-8"))
        try:
            with temporary.open("rb") as handle:
                os.fsync(handle.fileno())
        except OSError:
            pass
        verification = verify_recovery_archive(temporary, expected_hashes=hashes)
        os.replace(temporary, target)
        _fsync_directory_best_effort(target.parent)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass
    return {
        "path": str(target),
        "filename": target.name,
        "bytes": target.stat().st_size,
        "sha256": sha256_file(target),
        "members": verification["members"],
        "sha256sums_sha256": verification["sha256sums_sha256"],
        "verified": True,
    }
