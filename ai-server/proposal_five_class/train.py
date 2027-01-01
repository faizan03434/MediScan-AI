"""Training loop and artifact generation for the proposal five-class model."""
from __future__ import annotations

import contextlib
import copy
import csv
import math
import os
import random
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np
import torch
from torch import nn
from torch.utils.data import DataLoader

from .checkpoint import (
    RECOVERY_ARCHIVE_NAME,
    CHECKPOINT_FORMAT_VERSION,
    csv_write_atomic,
    load_checkpoint,
    package_recovery_artifacts,
    restore_rng_states,
    torch_save_atomic,
    validate_checkpoint_compatibility,
)

from .config import (
    ADAMW_BETAS,
    ADAMW_EPS,
    ADAMW_WEIGHT_DECAY,
    CAVEATS,
    CLASS_NAMES,
    DROPOUT,
    IMAGENET_MEAN,
    IMAGENET_STD,
    IMAGE_SIZE,
    LABEL_SMOOTHING,
    NUM_CLASSES,
    ONECYCLE_ANNEAL_STRATEGY,
    ONECYCLE_DIV_FACTOR,
    ONECYCLE_FINAL_DIV_FACTOR,
    ONECYCLE_PCT_START,
    PACKAGE_VERSION,
    RESIZE_SHORT_SIDE,
    TRAIN_AUGMENTATION_SPEC,
    TRAIN_TRANSFORM_SPEC,
    TrainingConfig,
    VALIDATION_TRANSFORM_SPEC,
    get_architecture_spec,
)
from .data import (
    FiveClassImageDataset,
    SplitData,
    build_train_transform,
    build_validation_transform,
    describe_data_summary,
    load_split_csv,
    validate_no_overlap,
)
from .errors import ModelError, ProvenanceError, TrainingError
from .metrics import compute_classification_metrics
from .model import (
    PretrainedWeightsSpec,
    build_model,
    describe_model,
    resolve_pretrained_weights,
)
from .provenance import (
    SplitProvenance,
    assert_provenance_unchanged,
)
from .runtime import (
    collect_environment,
    resolve_device,
    seed_everything,
    seed_worker,
    sha256_file,
    utc_now,
    write_json_atomic,
)

TRAIN_LOG_FIELDS = [
    "epoch",
    "global_step",
    "train_loss",
    "train_accuracy",
    "learning_rate_end",
    "train_seconds",
    "batches",
    "optimizer_updates",
    "scheduler_last_epoch",
    "label_status",
]
VALIDATION_METRICS_FIELDS = [
    "epoch",
    "global_step",
    "val_loss",
    "accuracy",
    "balanced_accuracy",
    "macro_precision",
    "macro_recall",
    "macro_f1",
    "is_best",
    "epochs_without_improvement",
    "learning_rate_end",
    "val_seconds",
    "label_status",
]
VALIDATION_PER_CLASS_FIELDS = [
    "epoch",
    "class_name",
    "class_index",
    "precision",
    "recall",
    "f1",
    "support",
    "label_status",
]


def _write_csv_header(path: Path, fieldnames: list[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="raise")
        writer.writeheader()


def _append_csv_row(path: Path, fieldnames: list[str], row: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="raise")
        writer.writerow(row)


# Kept under the historical private name as a patchable seam; implementation is
# shared with the checkpoint module and writes a flushed temporary file in the
# same directory before os.replace.
def _torch_save_atomic(payload: Any, path: Path) -> None:
    torch_save_atomic(payload, path)


def _append_log_line(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _make_grad_scaler(enabled: bool) -> Any:
    if not enabled:
        return None
    try:
        return torch.amp.GradScaler("cuda", enabled=True)
    except (AttributeError, TypeError):
        return torch.cuda.amp.GradScaler(enabled=True)


def _autocast_context(device: torch.device, enabled: bool) -> Any:
    if not enabled:
        return contextlib.nullcontext()
    return torch.amp.autocast(device_type="cuda", dtype=torch.float16)


def _validation_fp32_context(device: torch.device) -> Any:
    """Explicitly disable autocast so validation forward/loss run in FP32."""
    device_type = "cuda" if device.type == "cuda" else "cpu"
    return torch.amp.autocast(device_type=device_type, enabled=False)


def _assert_fp32_validation_model(model: nn.Module) -> None:
    """Ensure validation runs with float32 parameters and floating buffers."""
    non_fp32: list[str] = []
    for name, tensor in list(model.named_parameters()) + list(model.named_buffers()):
        if tensor.is_floating_point() and tensor.dtype != torch.float32:
            non_fp32.append(f"{name} ({tensor.dtype})")
    if non_fp32:
        preview = ", ".join(non_fp32[:5])
        extra = f" (+{len(non_fp32) - 5} more)" if len(non_fp32) > 5 else ""
        raise TrainingError(
            "Validation requires float32 model parameters and buffers; "
            f"found non-float32 values: {preview}{extra}."
        )


def _tensor_finite_diagnostics(tensor: torch.Tensor) -> str:
    detached = tensor.detach()
    finite_mask = torch.isfinite(detached)
    finite_count = int(finite_mask.sum().item())
    total = int(detached.numel())
    parts = [
        f"shape={tuple(detached.shape)}",
        f"dtype={detached.dtype}",
        f"device={detached.device}",
        f"finite_values={finite_count}/{total}",
        f"nonfinite_values={total - finite_count}",
    ]
    if finite_count > 0:
        finite_values = detached[finite_mask].float()
        parts.append(f"finite_min={float(finite_values.min().item()):.6g}")
        parts.append(f"finite_max={float(finite_values.max().item()):.6g}")
    return ", ".join(parts)


def _checkpoint_payload(
    *,
    model: nn.Module,
    optimizer: torch.optim.Optimizer,
    scheduler: Any,
    scaler: Any,
    epoch: int,
    global_step: int,
    best_val_macro_f1: float,
    best_epoch: int | None,
    epochs_without_improvement: int,
    early_stopped: bool,
    config_document: dict[str, Any],
    provenance: SplitProvenance,
    last_validation_metrics: dict[str, Any],
    best_validation_metrics: dict[str, Any] | None,
    train_generator: torch.Generator | None,
    history: list[dict[str, Any]] | None = None,
    elapsed_seconds: float = 0.0,
) -> dict[str, Any]:
    cuda_rng = None
    if torch.cuda.is_available():
        cuda_rng = torch.cuda.get_rng_state_all()
    return {
        "format_version": CHECKPOINT_FORMAT_VERSION,
        "architecture": config_document["model"]["architecture"],
        "num_classes": NUM_CLASSES,
        "class_names": list(CLASS_NAMES),
        "epoch": epoch,
        "global_step": global_step,
        "best_epoch": best_epoch,
        "best_val_macro_f1": float(best_val_macro_f1),
        "epochs_without_improvement": int(epochs_without_improvement),
        "early_stopped": bool(early_stopped),
        "model_state_dict": model.state_dict(),
        "optimizer_state_dict": optimizer.state_dict(),
        "scheduler_state_dict": scheduler.state_dict(),
        "grad_scaler_state_dict": scaler.state_dict() if scaler is not None else None,
        "config": config_document,
        "split_provenance": provenance.to_dict(),
        "label_status": provenance.label_status,
        "caveats": list(CAVEATS),
        "last_validation_metrics": last_validation_metrics,
        "best_validation_metrics": best_validation_metrics,
        "history": copy.deepcopy(history) if history is not None else [],
        "elapsed_seconds": float(elapsed_seconds),
        "rng_state": {
            "python": random.getstate(),
            "numpy": np.random.get_state(),
            "torch_cpu": torch.get_rng_state(),
            "torch_cuda": cuda_rng,
            "train_dataloader_generator": (
                train_generator.get_state() if train_generator is not None else None
            ),
        },
    }


def train_one_epoch(
    *,
    model: nn.Module,
    loader: DataLoader,
    optimizer: torch.optim.Optimizer,
    criterion: nn.Module,
    scheduler: Any,
    device: torch.device,
    scaler: Any,
    use_amp: bool,
) -> dict[str, Any]:
    """Train for one epoch; scheduler steps once per optimizer update/batch."""
    model.train()
    started = time.perf_counter()
    total_loss = 0.0
    correct = 0
    total = 0
    optimizer_updates = 0
    non_blocking = device.type == "cuda"

    for images, labels in loader:
        images = images.to(device, non_blocking=non_blocking)
        labels = labels.to(device, non_blocking=non_blocking)
        optimizer.zero_grad(set_to_none=True)
        if use_amp:
            with _autocast_context(device, True):
                logits = model(images)
                loss = criterion(logits, labels)
            scaler.scale(loss).backward()
            scaler.step(optimizer)
            scaler.update()
        else:
            logits = model(images)
            loss = criterion(logits, labels)
            loss.backward()
            optimizer.step()
        scheduler.step()
        loss_value = float(loss.detach().item())
        if not math.isfinite(loss_value):
            raise TrainingError(
                f"Non-finite training loss encountered after update {optimizer_updates + 1}: "
                f"{loss_value}"
            )
        batch_size = int(labels.numel())
        total_loss += loss_value * batch_size
        predictions = logits.detach().argmax(dim=1)
        correct += int((predictions == labels).sum().item())
        total += batch_size
        optimizer_updates += 1

    if total == 0 or optimizer_updates == 0:
        raise TrainingError("Training loader produced zero batches.")
    elapsed = time.perf_counter() - started
    return {
        "train_loss": total_loss / total,
        "train_accuracy": correct / total,
        "learning_rate_end": float(optimizer.param_groups[0]["lr"]),
        "scheduler_last_epoch": int(scheduler.last_epoch),
        "batches": optimizer_updates,
        "optimizer_updates": optimizer_updates,
        "train_seconds": elapsed,
    }


def evaluate(
    *,
    model: nn.Module,
    loader: DataLoader,
    criterion: nn.Module,
    device: torch.device,
    use_amp: bool,
) -> dict[str, Any]:
    """Evaluate validation loss and metrics in FP32; no gradient updates.

    ``use_amp`` describes the training setting only and is intentionally not
    used here: validation forward passes and loss calculations always run with
    autocast explicitly disabled in float32.
    """
    # Keep the parameter for caller compatibility/logging, but never enable AMP
    # during validation.
    del use_amp
    model.eval()
    _assert_fp32_validation_model(model)
    started = time.perf_counter()
    total_loss = 0.0
    total = 0
    y_true: list[int] = []
    y_pred: list[int] = []
    non_blocking = device.type == "cuda"
    with torch.no_grad():
        for batch_index, (images, labels) in enumerate(loader, start=1):
            images = images.to(
                device=device,
                dtype=torch.float32,
                non_blocking=non_blocking,
            )
            labels = labels.to(device, non_blocking=non_blocking)
            with _validation_fp32_context(device):
                logits = model(images)
                if logits.dtype != torch.float32:
                    raise TrainingError(
                        f"Validation batch {batch_index}: expected float32 logits, "
                        f"got {logits.dtype} ({_tensor_finite_diagnostics(logits)})."
                    )
                if not bool(torch.isfinite(logits.detach()).all().item()):
                    raise TrainingError(
                        "Non-finite validation logits encountered in validation "
                        f"batch {batch_index}: {_tensor_finite_diagnostics(logits)}."
                    )
                loss = criterion(logits, labels)
                if loss.dtype != torch.float32:
                    raise TrainingError(
                        f"Validation batch {batch_index}: expected float32 loss, "
                        f"got {loss.dtype} ({_tensor_finite_diagnostics(loss)})."
                    )
            loss_value = float(loss.detach().item())
            if not math.isfinite(loss_value):
                raise TrainingError(
                    "Non-finite validation loss encountered in validation "
                    f"batch {batch_index}: loss={loss_value}; "
                    f"{_tensor_finite_diagnostics(loss)}."
                )
            batch_size = int(labels.numel())
            total_loss += loss_value * batch_size
            total += batch_size
            predictions = logits.detach().argmax(dim=1)
            y_true.extend(int(v) for v in labels.detach().cpu().tolist())
            y_pred.extend(int(v) for v in predictions.detach().cpu().tolist())
    _assert_fp32_validation_model(model)
    if total == 0:
        raise TrainingError("Validation loader produced zero samples.")
    metrics = compute_classification_metrics(y_true, y_pred, CLASS_NAMES)
    metrics["val_loss"] = total_loss / total
    metrics["val_seconds"] = time.perf_counter() - started
    return metrics


def _build_config_document(
    *,
    config: TrainingConfig,
    provenance: SplitProvenance,
    weights_spec: PretrainedWeightsSpec,
    device: torch.device,
    use_amp: bool,
    seed_settings: dict[str, Any],
    train_data: SplitData,
    val_data: SplitData,
    train_batches: int,
    validation_batches: int,
    created_utc: str,
) -> dict[str, Any]:
    steps_per_epoch = train_batches
    total_steps = config.epochs * steps_per_epoch
    return {
        "schema_version": "1.0",
        "package_version": PACKAGE_VERSION,
        "created_utc": created_utc,
        "status": "PROVISIONAL_RESEARCH_TRAINING",
        "provisional": True,
        "label_status": provenance.label_status,
        "caveats": list(CAVEATS),
        "class_order": list(CLASS_NAMES),
        "class_to_index": {name: index for index, name in enumerate(CLASS_NAMES)},
        "model": describe_model(
            weights_spec,
            architecture=config.architecture,
            num_classes=NUM_CLASSES,
            dropout=DROPOUT,
        ),
        "image_preprocessing": {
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
        },
        "training": {
            "epochs_max": config.epochs,
            "batch_size": config.batch_size,
            "optimizer": {
                "name": "AdamW",
                "learning_rate": config.learning_rate,
                "weight_decay": ADAMW_WEIGHT_DECAY,
                "betas": list(ADAMW_BETAS),
                "eps": ADAMW_EPS,
            },
            "scheduler": {
                "name": "OneCycleLR",
                "max_lr": config.learning_rate,
                "epochs": config.epochs,
                "steps_per_epoch": steps_per_epoch,
                "total_steps": total_steps,
                "pct_start": ONECYCLE_PCT_START,
                "anneal_strategy": ONECYCLE_ANNEAL_STRATEGY,
                "cycle_momentum": False,
                "div_factor": ONECYCLE_DIV_FACTOR,
                "final_div_factor": ONECYCLE_FINAL_DIV_FACTOR,
                "stepping_policy": "scheduler.step() once per optimizer update (after each batch)",
            },
            "loss": {
                "name": "CrossEntropyLoss",
                "label_smoothing": LABEL_SMOOTHING,
                "class_weights": None,
                "note": (
                    "No class weighting, oversampling, focal loss, or other loss "
                    "modifications are applied."
                ),
            },
            "early_stopping": {
                "monitor": "validation_macro_f1",
                "mode": "max",
                "patience": config.patience,
            },
            "best_checkpoint_selection": "highest validation macro-F1 (strict improvement)",
            "mixed_precision": {
                "enabled": bool(use_amp),
                "dtype": "float16" if use_amp else None,
                "reason": "CUDA autocast + GradScaler" if use_amp else "non-CUDA or AMP disabled",
            },
        },
        "runtime": {
            "device": str(device),
            "seed": config.seed,
            "num_workers": config.num_workers,
            "dataloader": {
                "train_shuffle": True,
                "train_generator_seed": config.seed,
                "validation_shuffle": False,
                "drop_last": False,
                "pin_memory": device.type == "cuda",
            },
            "determinism": seed_settings,
        },
        "data": {
            "data_root": str(Path(config.data_root).resolve()),
            "path_resolution": (
                "Resolve each record's relative_path under data_root; strip a duplicate "
                "leading IMG_CLASSES segment when data_root itself is the IMG_CLASSES "
                "directory. Absolute original_path is not used for loading."
            ),
            "train": describe_data_summary(train_data),
            "validation": describe_data_summary(val_data),
        },
        "split_provenance": provenance.to_dict(),
        "test_isolation": {
            "test_csv_loaded": False,
            "test_metrics_computed": False,
            "policy": (
                "Training command accepts only train.csv and validation.csv; test.csv is "
                "never accepted, opened, or evaluated. Test data must remain held out for "
                "one-time final reporting after model selection is frozen."
            ),
        },
        "output_dir": str(Path(config.output_dir).resolve()),
        "training_command": {
            "train_csv": str(Path(config.train_csv).resolve()),
            "validation_csv": str(Path(config.validation_csv).resolve()),
            "data_root": str(Path(config.data_root).resolve()),
            "output_dir": str(Path(config.output_dir).resolve()),
            "architecture": config.architecture,
            "epochs": config.epochs,
            "batch_size": config.batch_size,
            "learning_rate": config.learning_rate,
            "num_workers": config.num_workers,
            "seed": config.seed,
            "patience": config.patience,
            "pretrained_weights": config.pretrained_weights,
            "weights_path": str(config.weights_path) if config.weights_path else None,
            "device": config.device,
            "split_manifest": str(Path(config.split_manifest).resolve()),
            "split_config": str(Path(config.split_config).resolve()),
        },
    }


def _build_run_summary(
    *,
    config: TrainingConfig,
    config_document: dict[str, Any],
    environment: dict[str, Any],
    provenance: SplitProvenance,
    output_dir: Path,
    created_utc: str,
    started: float,
    epochs_completed: int,
    early_stopped: bool,
    epochs_without_improvement: int,
    best_epoch: int | None,
    best_val_macro_f1: float,
    best_validation_metrics: dict[str, Any] | None,
    final_validation_metrics: dict[str, Any] | None,
    global_step: int,
    scheduler_last_epoch: int,
    train_loader_batches: int,
    prior_duration_seconds: float = 0.0,
    status_override: str | None = None,
    resumed_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    duration = prior_duration_seconds + (time.perf_counter() - started)
    artifact_names = [
        "config.json",
        "environment.json",
        "train_log.csv",
        "validation_metrics.csv",
        "validation_per_class_metrics.csv",
        "best_model.pth",
        "last_checkpoint.pth",
        "training.log",
    ]
    artifacts: dict[str, Any] = {}
    for name in artifact_names:
        path = output_dir / name
        if path.is_file():
            artifacts[name] = {
                "path": str(path),
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
            }
    if status_override is not None:
        status = status_override
    else:
        status = "early_stopped" if early_stopped else "completed_max_epochs"
    early_triggered = bool(early_stopped) or status == "early_stopped"
    return {
        "schema_version": "1.0",
        "status": status,
        "provisional": True,
        "label_status": provenance.label_status,
        "caveats": list(CAVEATS),
        "created_utc": created_utc,
        "completed_utc": utc_now(),
        "duration_seconds": duration,
        "output_dir": str(output_dir),
        "class_order": list(CLASS_NAMES),
        "model": copy.deepcopy(config_document["model"]),
        "hardware": environment["hardware"],
        "runtime": {
            "device": environment["hardware"]["device"],
            "seed": config.seed,
            "num_workers": config.num_workers,
            "determinism": environment["determinism"],
        },
        "epochs_requested": config.epochs,
        "epochs_completed": epochs_completed,
        "optimizer_updates": global_step,
        "scheduler_steps": global_step,
        "scheduler_last_epoch": scheduler_last_epoch,
        "scheduler_stepping_policy": "OneCycleLR stepped once per optimizer update/batch",
        "train_loader_batches_per_epoch": train_loader_batches,
        "best_epoch": best_epoch,
        "best_val_macro_f1": float(best_val_macro_f1) if best_epoch is not None else None,
        "best_validation_metrics": best_validation_metrics,
        "final_epoch_validation_metrics": final_validation_metrics,
        "early_stopping": {
            "monitor": "validation_macro_f1",
            "mode": "max",
            "patience": config.patience,
            "triggered": early_triggered,
            "epochs_without_improvement": int(epochs_without_improvement),
            "status": status,
        },
        "split_provenance": provenance.to_dict(),
        "inputs_unchanged_after_training": True,
        "artifacts": artifacts,
        "recovery_archive": {
            "filename": RECOVERY_ARCHIVE_NAME,
            "path": str(output_dir / RECOVERY_ARCHIVE_NAME),
            "contains": [
                "best_model.pth",
                "last_checkpoint.pth",
                "config.json",
                "environment.json",
                "run_summary.json",
                "train_log.csv",
                "training.log",
                "validation_metrics.csv",
                "validation_per_class_metrics.csv",
                "SHA256SUMS.txt",
            ],
        },
        "resumed": bool(resumed_info),
        "resume": copy.deepcopy(resumed_info) if resumed_info is not None else None,
        "checkpoint_resume_state_included": True,
        "test_csv_loaded": False,
        "test_metrics_computed": False,
        "notes": (
            "Training/validation only. The test partition was not loaded or evaluated. "
            "Labels are provisional dataset-provided folder labels without independent "
            "clinical verification and without patient/lesion identifiers."
        ),
        "config_snapshot": config_document,
    }


def _resolve_resume_path(
    config: TrainingConfig, resume_from: Path | None
) -> Path | None:
    raw = resume_from if resume_from is not None else config.resume_from
    if raw is None:
        return None
    candidate = Path(raw).expanduser()
    if candidate.is_dir():
        candidate = candidate / "last_checkpoint.pth"
    candidate = candidate.resolve()
    if not candidate.is_file():
        raise TrainingError(f"Resume checkpoint not found: {candidate}")
    return candidate


def _restore_history(checkpoint: dict[str, Any]) -> list[dict[str, Any]]:
    raw = checkpoint.get("history")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise TrainingError("Invalid checkpoint: history must be a list.")
    restored: list[dict[str, Any]] = []
    for index, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            raise TrainingError(
                f"Invalid checkpoint history entry {index}: expected an object."
            )
        restored.append(copy.deepcopy(entry))
    return restored


def _write_history_csvs(
    output_dir: Path, history: list[dict[str, Any]]
) -> None:
    train_rows = [
        entry["train"] for entry in history if isinstance(entry.get("train"), dict)
    ]
    validation_rows = [
        entry["validation"]
        for entry in history
        if isinstance(entry.get("validation"), dict)
    ]
    per_class_rows: list[dict[str, Any]] = []
    for entry in history:
        rows = entry.get("per_class")
        if isinstance(rows, list):
            per_class_rows.extend(row for row in rows if isinstance(row, dict))
    csv_write_atomic(output_dir / "train_log.csv", TRAIN_LOG_FIELDS, train_rows)
    csv_write_atomic(
        output_dir / "validation_metrics.csv",
        VALIDATION_METRICS_FIELDS,
        validation_rows,
    )
    csv_write_atomic(
        output_dir / "validation_per_class_metrics.csv",
        VALIDATION_PER_CLASS_FIELDS,
        per_class_rows,
    )


def _atomic_copy_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(
        f".{target.name}.copy-{os.getpid()}-{time.time_ns()}"
    )
    try:
        with source.open("rb") as src, temporary.open("wb") as dst:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def _write_text_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(
        f".{target.name}.tmp-{os.getpid()}-{time.time_ns()}"
    )
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def _build_epoch_log_message(
    *,
    epoch: int,
    max_epochs: int,
    train_result: dict[str, Any],
    validation_full: dict[str, Any],
    macro_f1: float,
    improved: bool,
    epochs_without_improvement: int,
    learning_rate_end: float,
) -> str:
    return (
        f"Epoch {epoch}/{max_epochs}: "
        f"train_loss={train_result['train_loss']:.6f}, "
        f"train_acc={train_result['train_accuracy']:.4f}, "
        f"val_loss={validation_full['val_loss']:.6f}, "
        f"val_acc={validation_full['accuracy']:.4f}, "
        f"val_balanced_acc={validation_full['balanced_accuracy']:.4f}, "
        f"val_macro_precision={validation_full['macro_precision']:.4f}, "
        f"val_macro_recall={validation_full['macro_recall']:.4f}, "
        f"val_macro_f1={macro_f1:.4f}, improved={improved}, "
        f"epochs_without_improvement={epochs_without_improvement}, "
        f"lr_end={learning_rate_end:.8g}"
    )


def run_training(
    config: TrainingConfig,
    provenance: SplitProvenance,
    *,
    model_factory: Callable[[PretrainedWeightsSpec], nn.Module] | None = None,
    resume_from: Path | None = None,
    stop_after_epoch: int | None = None,
) -> dict[str, Any]:
    """Execute a real training run and write all training artifacts.

    ``model_factory`` is an internal test seam; production runs use the
    proposal-model builder with the resolved pretrained weights specification.
    """
    architecture_spec = get_architecture_spec(config.architecture)
    output_dir = Path(config.output_dir)
    resume_path = _resolve_resume_path(config, resume_from)
    resuming = resume_path is not None
    if not resuming and output_dir.exists():
        raise TrainingError(
            f"Output directory already exists; refusing to overwrite: {output_dir}"
        )
    if resuming and resume_path is not None:
        if resume_path.name.casefold() == "best_model.pth":
            sibling_last = resume_path.with_name("last_checkpoint.pth")
            if sibling_last.is_file() and sibling_last.resolve() != resume_path:
                raise TrainingError(
                    "Refusing to resume from best_model.pth while a sibling "
                    f"last_checkpoint.pth exists ({sibling_last}); resume from "
                    "last_checkpoint.pth so completed epochs are not repeated."
                )
    if stop_after_epoch is not None:
        if (
            isinstance(stop_after_epoch, bool)
            or not isinstance(stop_after_epoch, int)
            or stop_after_epoch < 1
        ):
            raise TrainingError(
                f"stop_after_epoch must be a positive integer, got {stop_after_epoch!r}."
            )

    train_data = load_split_csv(
        config.train_csv, config.data_root, expected_partition="train"
    )
    val_data = load_split_csv(
        config.validation_csv, config.data_root, expected_partition="validation"
    )
    validate_no_overlap(train_data, val_data)
    if (
        train_data.label_status != val_data.label_status
        or train_data.label_status != provenance.label_status
    ):
        raise ProvenanceError(
            "Label status mismatch between split rows, train/validation CSVs, and "
            f"split_config.json: train={train_data.label_status!r}, "
            f"validation={val_data.label_status!r}, "
            f"split_config={provenance.label_status!r}"
        )

    device = resolve_device(config.device)
    use_amp = device.type == "cuda"
    seed_settings = seed_everything(config.seed)

    train_dataset = FiveClassImageDataset(
        train_data.records, build_train_transform()
    )
    val_dataset = FiveClassImageDataset(val_data.records, build_validation_transform())
    train_generator = torch.Generator()
    train_generator.manual_seed(config.seed)
    pin_memory = device.type == "cuda"
    train_loader = DataLoader(
        train_dataset,
        batch_size=config.batch_size,
        shuffle=True,
        num_workers=config.num_workers,
        pin_memory=pin_memory,
        drop_last=False,
        generator=train_generator,
        worker_init_fn=seed_worker if config.num_workers > 0 else None,
    )
    val_loader = DataLoader(
        val_dataset,
        batch_size=config.batch_size,
        shuffle=False,
        num_workers=config.num_workers,
        pin_memory=pin_memory,
        drop_last=False,
        worker_init_fn=seed_worker if config.num_workers > 0 else None,
    )
    steps_per_epoch = len(train_loader)

    checkpoint: dict[str, Any] | None = None
    resume_source_dir: Path | None = None
    weights_spec: PretrainedWeightsSpec | None = None
    if resuming and resume_path is not None:
        checkpoint = load_checkpoint(resume_path, map_location=device)
        validate_checkpoint_compatibility(
            checkpoint,
            config=config,
            provenance=provenance,
            steps_per_epoch=steps_per_epoch,
            use_amp=use_amp,
        )
        resume_source_dir = resume_path.parent.resolve()
        if output_dir.exists():
            if not output_dir.is_dir():
                raise TrainingError(
                    f"Resume output path exists and is not a directory: {output_dir}"
                )
            if output_dir.resolve() != resume_source_dir and any(output_dir.iterdir()):
                raise TrainingError(
                    "Output directory already exists and is not the checkpoint's run "
                    f"directory; refusing to mix runs or overwrite: {output_dir}. "
                    "Use a new unique output directory or the checkpoint's own run directory."
                )
        # Never download/resolve/load pretrained weights on resume: the exact model
        # state comes from the checkpoint. Construct the architecture with
        # uninitialized weights only as a container for state_dict loading.
        placeholder_spec = PretrainedWeightsSpec(
            selection="none",
            identifier="RESTORED_FROM_CHECKPOINT_WEIGHTS_NOT_REINITIALIZED",
            url=None,
        )
        if model_factory is None:
            model = build_model(
                config.architecture,
                placeholder_spec,
                num_classes=NUM_CLASSES,
                dropout=DROPOUT,
                allow_untrained=True,
            )
        else:
            model = model_factory(placeholder_spec)
    else:
        weights_spec = resolve_pretrained_weights(
            config.pretrained_weights,
            config.weights_path,
            smoke_test=False,
            architecture=config.architecture,
        )
        if weights_spec.selection == "none":
            raise ModelError(
                "Refusing untrained random weights for real training; provide pretrained "
                "weights or a local --weights-path."
            )
        if model_factory is None:
            model = build_model(
                config.architecture,
                weights_spec,
                num_classes=NUM_CLASSES,
                dropout=DROPOUT,
                allow_untrained=False,
            )
        else:
            model = model_factory(weights_spec)
    model.to(device)

    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=config.learning_rate,
        betas=ADAMW_BETAS,
        eps=ADAMW_EPS,
        weight_decay=ADAMW_WEIGHT_DECAY,
    )
    scheduler = torch.optim.lr_scheduler.OneCycleLR(
        optimizer,
        max_lr=config.learning_rate,
        epochs=config.epochs,
        steps_per_epoch=steps_per_epoch,
        pct_start=ONECYCLE_PCT_START,
        anneal_strategy=ONECYCLE_ANNEAL_STRATEGY,
        cycle_momentum=False,
        div_factor=ONECYCLE_DIV_FACTOR,
        final_div_factor=ONECYCLE_FINAL_DIV_FACTOR,
    )
    criterion = nn.CrossEntropyLoss(label_smoothing=LABEL_SMOOTHING)
    scaler = _make_grad_scaler(use_amp)

    prior_duration_seconds = 0.0
    previous_early_stopped = False
    history: list[dict[str, Any]] = []
    if checkpoint is not None:
        try:
            model.load_state_dict(checkpoint["model_state_dict"], strict=True)
        except Exception as exc:
            raise TrainingError(
                "Failed to restore model_state_dict from checkpoint: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        try:
            optimizer.load_state_dict(checkpoint["optimizer_state_dict"])
        except Exception as exc:
            raise TrainingError(
                "Failed to restore optimizer_state_dict from checkpoint: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        try:
            scheduler.load_state_dict(checkpoint["scheduler_state_dict"])
        except Exception as exc:
            raise TrainingError(
                "Failed to restore scheduler_state_dict from checkpoint: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        saved_scaler_state = checkpoint.get("grad_scaler_state_dict")
        if scaler is not None:
            if saved_scaler_state is None:
                raise TrainingError(
                    "Checkpoint is missing grad_scaler_state_dict required for AMP resume."
                )
            try:
                scaler.load_state_dict(saved_scaler_state)
            except Exception as exc:
                raise TrainingError(
                    "Failed to restore grad_scaler_state_dict from checkpoint: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
        if int(scheduler.last_epoch) != int(checkpoint["global_step"]):
            raise TrainingError(
                "Restored scheduler.last_epoch does not match checkpoint global_step: "
                f"scheduler={int(scheduler.last_epoch)}, global_step={checkpoint['global_step']}."
            )
        # Restore RNG states before any output directory/artifact is created so
        # a malformed RNG payload fails cleanly without leaving a partial run.
        restore_rng_states(
            checkpoint["rng_state"],
            train_generator=train_generator,
            cuda_available=torch.cuda.is_available(),
        )

        epochs_completed = int(checkpoint["epoch"])
        global_step = int(checkpoint["global_step"])
        best_val_macro_f1 = float(checkpoint["best_val_macro_f1"])
        best_epoch = int(checkpoint["best_epoch"])
        epochs_without_improvement = int(checkpoint["epochs_without_improvement"])
        previous_early_stopped = bool(checkpoint["early_stopped"])
        early_stopped = False
        best_validation_metrics = (
            copy.deepcopy(checkpoint.get("best_validation_metrics"))
            if checkpoint.get("best_validation_metrics") is not None
            else None
        )
        final_validation_metrics = (
            copy.deepcopy(checkpoint.get("last_validation_metrics"))
            if checkpoint.get("last_validation_metrics") is not None
            else None
        )
        history = _restore_history(checkpoint)
        prior_duration_seconds = float(checkpoint.get("elapsed_seconds") or 0.0)
        start_epoch = epochs_completed + 1
        if not history:
            # Older checkpoints lacking per-epoch history still resume from the
            # latest checkpoint state; prior CSV rows are preserved if present.
            history = []
    else:
        epochs_completed = 0
        global_step = 0
        best_val_macro_f1 = -math.inf
        best_epoch = None
        epochs_without_improvement = 0
        early_stopped = False
        best_validation_metrics = None
        final_validation_metrics = None
        start_epoch = 1

    started = time.perf_counter()
    now_utc = utc_now()
    resumed_info: dict[str, Any] | None = None
    if resuming and checkpoint is not None and resume_path is not None:
        original_config_doc = checkpoint["config"]
        config_document = copy.deepcopy(original_config_doc)
        created_utc = str(config_document.get("created_utc") or now_utc)
        config_document["output_dir"] = str(output_dir.resolve())
        training_command = config_document.get("training_command")
        if isinstance(training_command, dict):
            training_command["output_dir"] = str(output_dir.resolve())
            training_command["resume_from"] = str(resume_path)
        resumed_info = {
            "resumed_from": str(resume_path),
            "source_checkpoint_sha256": sha256_file(resume_path),
            "resumed_utc": now_utc,
            "completed_epochs_before_resume": epochs_completed,
            "global_step_before_resume": global_step,
            "next_epoch": start_epoch,
            "best_epoch_restored": best_epoch,
            "best_val_macro_f1_restored": best_val_macro_f1,
            "epochs_without_improvement_restored": epochs_without_improvement,
            "previous_checkpoint_early_stopped": previous_early_stopped,
            "source_run_directory": str(resume_source_dir),
            "output_directory_is_source_run": bool(
                resume_source_dir is not None
                and output_dir.resolve() == resume_source_dir
            ),
            "optimizer_state_restored": True,
            "scheduler_state_restored": True,
            "scheduler_last_epoch_restored": int(scheduler.last_epoch),
            "learning_rate_restored": float(optimizer.param_groups[0]["lr"]),
            "grad_scaler_state_restored": bool(scaler is not None and saved_scaler_state is not None),
            "rng_state_restored": True,
            "train_dataloader_generator_state_restored": True,
            "pretrained_weights_reinitialized": False,
            "history_epochs_reconstructed": len(history),
        }
        config_document["resume"] = copy.deepcopy(resumed_info)
        environment = collect_environment(device, seed_settings)
        environment["label_status"] = provenance.label_status
        environment["split_provenance"] = provenance.to_dict()
        environment["resume"] = copy.deepcopy(resumed_info)
        pretrained_identifier = str(
            config_document.get("model", {}).get(
                "pretrained_weight_identifier", "RESTORED_FROM_CHECKPOINT"
            )
        )
    else:
        created_utc = now_utc
        assert weights_spec is not None
        config_document = _build_config_document(
            config=config,
            provenance=provenance,
            weights_spec=weights_spec,
            device=device,
            use_amp=use_amp,
            seed_settings=seed_settings,
            train_data=train_data,
            val_data=val_data,
            train_batches=steps_per_epoch,
            validation_batches=len(val_loader),
            created_utc=created_utc,
        )
        environment = collect_environment(device, seed_settings)
        environment["label_status"] = provenance.label_status
        environment["split_provenance"] = provenance.to_dict()
        pretrained_identifier = weights_spec.identifier

    if output_dir.exists():
        if not resuming:
            raise TrainingError(
                f"Output directory already exists; refusing to overwrite: {output_dir}"
            )
        if not output_dir.is_dir():
            raise TrainingError(
                f"Output directory path exists but is not a directory: {output_dir}"
            )
    else:
        try:
            output_dir.mkdir(parents=True, exist_ok=False)
        except FileExistsError as exc:
            raise TrainingError(
                f"Output directory already exists; refusing to overwrite: {output_dir}"
            ) from exc

    write_json_atomic(output_dir / "config.json", config_document)
    write_json_atomic(output_dir / "environment.json", environment)
    log_path = output_dir / "training.log"
    train_log_path = output_dir / "train_log.csv"
    validation_log_path = output_dir / "validation_metrics.csv"
    per_class_log_path = output_dir / "validation_per_class_metrics.csv"

    if resuming and checkpoint is not None and resume_path is not None and resume_source_dir is not None:
        if output_dir.resolve() != resume_source_dir:
            source_best = resume_source_dir / "best_model.pth"
            if source_best.is_file():
                _atomic_copy_file(source_best, output_dir / "best_model.pth")
            elif best_epoch == epochs_completed:
                _torch_save_atomic(checkpoint, output_dir / "best_model.pth")
            source_log = resume_source_dir / "training.log"
            if source_log.is_file():
                _write_text_atomic(
                    log_path, source_log.read_text(encoding="utf-8")
                )
            else:
                reconstructed = [
                    f"[{utc_now()}] PROVISIONAL five-class {architecture_spec.backbone} "
                    "training run (log reconstructed from checkpoint history on resume)"
                ]
                for caveat in CAVEATS:
                    reconstructed.append(f"[{utc_now()}] CAVEAT: {caveat}")
                for entry in history:
                    line = entry.get("log_line")
                    if isinstance(line, str) and line:
                        reconstructed.append(line)
                _write_text_atomic(log_path, "\n".join(reconstructed) + "\n")
        elif not log_path.is_file():
            _write_text_atomic(log_path, "")
    if history:
        _write_history_csvs(output_dir, history)
    elif not resuming or not train_log_path.is_file():
        csv_write_atomic(train_log_path, TRAIN_LOG_FIELDS, [])
        csv_write_atomic(validation_log_path, VALIDATION_METRICS_FIELDS, [])
        csv_write_atomic(per_class_log_path, VALIDATION_PER_CLASS_FIELDS, [])
    elif not validation_log_path.is_file():
        csv_write_atomic(validation_log_path, VALIDATION_METRICS_FIELDS, [])
    elif not per_class_log_path.is_file():
        csv_write_atomic(per_class_log_path, VALIDATION_PER_CLASS_FIELDS, [])

    def log(message: str) -> None:
        line = f"[{utc_now()}] {message}"
        print(line, flush=True)
        _append_log_line(log_path, line)

    if resuming and resume_path is not None:
        log("=== RESUMING exact training run from checkpoint ===")
        log(f"Resume checkpoint: {resume_path}")
        log(
            f"Restored state: epoch={epochs_completed}, global_step={global_step}, "
            f"best_epoch={best_epoch}, "
            f"best_val_macro_f1={best_val_macro_f1:.6f}, "
            f"epochs_without_improvement={epochs_without_improvement}, "
            f"previous_early_stopped={previous_early_stopped}"
        )
        log(
            "Restored AdamW optimizer, OneCycleLR scheduler "
            f"(last_epoch={scheduler.last_epoch}), GradScaler state "
            f"({'restored' if scaler is not None and saved_scaler_state is not None else 'not_applicable'}), "
            "Python/NumPy/PyTorch CPU/CUDA RNG states and DataLoader generator "
            "state; pretrained_weights_reinitialized=False."
        )
        log(
            f"Continuing at epoch {start_epoch}/{config.epochs}; completed epochs "
            "are not repeated."
        )
        for caveat in CAVEATS:
            log(f"CAVEAT: {caveat}")
        log(f"Classes: {list(CLASS_NAMES)}")
        log(f"Train rows: {len(train_data)}; validation rows: {len(val_data)}")
        log(f"Train class counts: {train_data.class_counts}")
        log(f"Validation class counts: {val_data.class_counts}")
        log(f"Output directory: {output_dir}")
        log(f"Device: {device}; mixed_precision={use_amp}")
        log(f"Pretrained weights (original run metadata): {pretrained_identifier}")
        log(f"Split provenance: {provenance.to_dict()}")
        log(
            f"Training config: epochs={config.epochs}, batch_size={config.batch_size}, "
            f"lr={config.learning_rate}, patience={config.patience}, seed={config.seed}, "
            f"workers={config.num_workers}, steps_per_epoch={steps_per_epoch}"
        )
    else:
        log(f"PROVISIONAL five-class {architecture_spec.backbone} training run")
        for caveat in CAVEATS:
            log(f"CAVEAT: {caveat}")
        log(f"Classes: {list(CLASS_NAMES)}")
        log(f"Train rows: {len(train_data)}; validation rows: {len(val_data)}")
        log(f"Train class counts: {train_data.class_counts}")
        log(f"Validation class counts: {val_data.class_counts}")
        log(f"Output directory: {output_dir}")
        log(f"Device: {device}; mixed_precision={use_amp}")
        log(f"Pretrained weights: {pretrained_identifier}")
        log(f"Split provenance: {provenance.to_dict()}")
        log(
            f"Training config: epochs={config.epochs}, batch_size={config.batch_size}, "
            f"lr={config.learning_rate}, patience={config.patience}, seed={config.seed}, "
            f"workers={config.num_workers}, steps_per_epoch={steps_per_epoch}"
        )

    def build_summary(*, status_override: str | None = None) -> dict[str, Any]:
        return _build_run_summary(
            config=config,
            config_document=config_document,
            environment=environment,
            provenance=provenance,
            output_dir=output_dir,
            created_utc=created_utc,
            started=started,
            epochs_completed=epochs_completed,
            early_stopped=early_stopped,
            epochs_without_improvement=epochs_without_improvement,
            best_epoch=best_epoch,
            best_val_macro_f1=best_val_macro_f1,
            best_validation_metrics=best_validation_metrics,
            final_validation_metrics=final_validation_metrics,
            global_step=global_step,
            # A KeyboardInterrupt can occur mid-epoch after the live scheduler
            # advanced; report only the committed state saved in the latest
            # complete checkpoint (which always satisfies this invariant).
            scheduler_last_epoch=global_step,
            train_loader_batches=steps_per_epoch,
            prior_duration_seconds=prior_duration_seconds,
            status_override=status_override,
            resumed_info=resumed_info,
        )

    def write_summary(*, status_override: str | None = None) -> dict[str, Any]:
        summary_doc = build_summary(status_override=status_override)
        write_json_atomic(output_dir / "run_summary.json", summary_doc)
        return summary_doc

    write_summary(status_override="in_progress")

    interrupted = False
    controlled_stop = False
    try:
        for epoch in range(start_epoch, config.epochs + 1):
            train_result = train_one_epoch(
                model=model,
                loader=train_loader,
                optimizer=optimizer,
                criterion=criterion,
                scheduler=scheduler,
                device=device,
                scaler=scaler,
                use_amp=use_amp,
            )
            val_result = evaluate(
                model=model,
                loader=val_loader,
                criterion=criterion,
                device=device,
                use_amp=use_amp,
            )
            epoch_global_step = global_step + int(train_result["optimizer_updates"])
            macro_f1 = float(val_result["macro_f1"])
            improved = macro_f1 > best_val_macro_f1
            if improved:
                next_best_val_macro_f1 = macro_f1
                next_best_epoch: int | None = epoch
                next_epochs_without_improvement = 0
            else:
                next_best_val_macro_f1 = best_val_macro_f1
                next_best_epoch = best_epoch
                next_epochs_without_improvement = epochs_without_improvement + 1

            validation_full = {
                "epoch": epoch,
                "global_step": epoch_global_step,
                "val_loss": float(val_result["val_loss"]),
                "accuracy": float(val_result["accuracy"]),
                "balanced_accuracy": float(val_result["balanced_accuracy"]),
                "macro_precision": float(val_result["macro_precision"]),
                "macro_recall": float(val_result["macro_recall"]),
                "macro_f1": macro_f1,
                "per_class": val_result["per_class"],
                "confusion_matrix": val_result["confusion_matrix"],
                "support": int(val_result["support"]),
            }
            next_best_validation_metrics = (
                validation_full if improved else best_validation_metrics
            )
            early_stop_now = (
                not improved
                and next_epochs_without_improvement >= config.patience
            )
            learning_rate_end = float(optimizer.param_groups[0]["lr"])

            train_row = {
                "epoch": epoch,
                "global_step": epoch_global_step,
                "train_loss": train_result["train_loss"],
                "train_accuracy": train_result["train_accuracy"],
                "learning_rate_end": train_result["learning_rate_end"],
                "train_seconds": train_result["train_seconds"],
                "batches": train_result["batches"],
                "optimizer_updates": train_result["optimizer_updates"],
                "scheduler_last_epoch": train_result["scheduler_last_epoch"],
                "label_status": provenance.label_status,
            }
            validation_row = {
                "epoch": epoch,
                "global_step": epoch_global_step,
                "val_loss": validation_full["val_loss"],
                "accuracy": validation_full["accuracy"],
                "balanced_accuracy": validation_full["balanced_accuracy"],
                "macro_precision": validation_full["macro_precision"],
                "macro_recall": validation_full["macro_recall"],
                "macro_f1": validation_full["macro_f1"],
                "is_best": bool(improved),
                "epochs_without_improvement": next_epochs_without_improvement,
                "learning_rate_end": learning_rate_end,
                "val_seconds": val_result["val_seconds"],
                "label_status": provenance.label_status,
            }
            per_class_rows: list[dict[str, Any]] = []
            for class_index, class_name in enumerate(CLASS_NAMES):
                class_metrics = validation_full["per_class"][class_name]
                per_class_rows.append(
                    {
                        "epoch": epoch,
                        "class_name": class_name,
                        "class_index": class_index,
                        "precision": class_metrics["precision"],
                        "recall": class_metrics["recall"],
                        "f1": class_metrics["f1"],
                        "support": class_metrics["support"],
                        "label_status": provenance.label_status,
                    }
                )
            epoch_log_message = _build_epoch_log_message(
                epoch=epoch,
                max_epochs=config.epochs,
                train_result=train_result,
                validation_full=validation_full,
                macro_f1=macro_f1,
                improved=improved,
                epochs_without_improvement=next_epochs_without_improvement,
                learning_rate_end=learning_rate_end,
            )
            epoch_log_line = f"[{utc_now()}] {epoch_log_message}"
            history_entry = {
                "epoch": epoch,
                "global_step": epoch_global_step,
                "train": copy.deepcopy(train_row),
                "validation": copy.deepcopy(validation_row),
                "per_class": copy.deepcopy(per_class_rows),
                "log_message": epoch_log_message,
                "log_line": epoch_log_line,
            }
            next_history = history + [history_entry]
            elapsed_now = prior_duration_seconds + (time.perf_counter() - started)
            checkpoint_payload = _checkpoint_payload(
                model=model,
                optimizer=optimizer,
                scheduler=scheduler,
                scaler=scaler,
                epoch=epoch,
                global_step=epoch_global_step,
                best_val_macro_f1=next_best_val_macro_f1,
                best_epoch=next_best_epoch,
                epochs_without_improvement=next_epochs_without_improvement,
                early_stopped=early_stop_now,
                config_document=config_document,
                provenance=provenance,
                last_validation_metrics=validation_full,
                best_validation_metrics=next_best_validation_metrics,
                train_generator=train_generator,
                history=next_history,
                elapsed_seconds=elapsed_now,
            )

            # Atomic durable checkpoint saves happen before progress state is
            # committed; a failed save leaves the previous valid checkpoint whole.
            if improved:
                _torch_save_atomic(checkpoint_payload, output_dir / "best_model.pth")
            _torch_save_atomic(checkpoint_payload, output_dir / "last_checkpoint.pth")

            # Commit in-memory state and update all per-epoch artifacts.
            global_step = epoch_global_step
            best_val_macro_f1 = next_best_val_macro_f1
            best_epoch = next_best_epoch
            epochs_without_improvement = next_epochs_without_improvement
            best_validation_metrics = next_best_validation_metrics
            final_validation_metrics = validation_full
            epochs_completed = epoch
            history = next_history
            _write_history_csvs(output_dir, history)
            print(epoch_log_line, flush=True)
            _append_log_line(log_path, epoch_log_line)

            if early_stop_now:
                early_stopped = True
                log(
                    f"Early stopping triggered at epoch {epoch} (best epoch={best_epoch}, "
                    f"best_val_macro_f1={best_val_macro_f1:.6f}, patience={config.patience})."
                )
                break
            if stop_after_epoch is not None and epoch >= stop_after_epoch:
                controlled_stop = True
                log(
                    f"Controlled stop requested after completed epoch {epoch} "
                    f"(stop_after_epoch={stop_after_epoch}); latest checkpoint and "
                    "artifacts saved for resume."
                )
                break
            write_summary(status_override="in_progress")
    except KeyboardInterrupt:
        interrupted = True
        try:
            log(
                "KeyboardInterrupt received; preserving the latest complete epoch "
                f"checkpoint and finalizing artifacts (completed_epochs={epochs_completed})."
            )
        except Exception:
            pass
    except Exception as exc:
        try:
            log(f"ERROR: training run failed: {type(exc).__name__}: {exc}")
        except Exception:
            pass
        raise

    assert_provenance_unchanged(provenance)
    if history:
        _write_history_csvs(output_dir, history)

    if interrupted:
        final_status_override = "interrupted"
        try:
            log(
                f"Training interrupted: status=interrupted, epochs_completed={epochs_completed}, "
                f"best_epoch={best_epoch}, best_val_macro_f1={best_val_macro_f1:.6f}, "
                f"latest_complete_checkpoint={output_dir / 'last_checkpoint.pth'}"
            )
            log("Test partition was not loaded or evaluated; no test metrics computed.")
        except Exception:
            pass
    elif controlled_stop:
        final_status_override = "stopped_after_epoch"
        log(
            f"Training paused: status=stopped_after_epoch, epochs_completed={epochs_completed}, "
            f"best_epoch={best_epoch}, best_val_macro_f1={best_val_macro_f1:.6f}, "
            f"duration_seconds={time.perf_counter() - started:.3f}"
        )
        log("Test partition was not loaded or evaluated; no test metrics computed.")
    else:
        final_status_override = None
        log(
            f"Training finished: status={'early_stopped' if early_stopped else 'completed_max_epochs'}, "
            f"epochs_completed={epochs_completed}, best_epoch={best_epoch}, "
            f"best_val_macro_f1={best_val_macro_f1:.6f}, duration_seconds={time.perf_counter() - started:.3f}"
        )
        log("Test partition was not loaded or evaluated; no test metrics computed.")

    summary = write_summary(status_override=final_status_override)
    latest_checkpoint_path = output_dir / "last_checkpoint.pth"
    best_checkpoint_path = output_dir / "best_model.pth"
    if latest_checkpoint_path.is_file() and best_checkpoint_path.is_file():
        if interrupted:
            try:
                package_recovery_artifacts(output_dir)
            except Exception as exc:
                try:
                    log(
                        "ERROR: recovery packaging failed: "
                        f"{type(exc).__name__}: {exc}"
                    )
                except Exception:
                    pass
        else:
            package_recovery_artifacts(output_dir)
    else:
        try:
            log("Recovery archive skipped: no complete checkpoint pair exists yet.")
        except Exception:
            pass
    if interrupted:
        raise KeyboardInterrupt
    return summary
