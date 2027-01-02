"""Explicit CPU/GPU forward+loss smoke test; never a real training run."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import torch
from torch import nn
from torch.utils.data import DataLoader

from .config import (
    CAVEATS,
    CLASS_NAMES,
    DROPOUT,
    LABEL_SMOOTHING,
    NUM_CLASSES,
    TrainingConfig,
)
from .data import (
    FiveClassImageDataset,
    build_train_transform,
    build_validation_transform,
    load_split_csv,
    stratified_sample_indices,
    validate_no_overlap,
)
from .errors import ProvenanceError, TrainingError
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
    utc_now,
    write_json_atomic,
)


def run_smoke_test(
    config: TrainingConfig,
    provenance: SplitProvenance,
    *,
    model_factory: Callable[[PretrainedWeightsSpec], nn.Module] | None = None,
    samples_per_class: int = 2,
) -> dict[str, Any]:
    """Validate loaders and run forward+loss on a few real images only.

    No optimizer, no backward pass, no weight update, and no checkpoints are
    produced. Untrained weights are allowed here only when explicitly selected
    as smoke-test mode (the CLI defaults to no weights download in smoke mode).
    """
    if not config.smoke_test:
        raise TrainingError("run_smoke_test requires a TrainingConfig built with smoke_test=True.")
    output_dir = Path(config.output_dir)
    if output_dir.exists():
        raise TrainingError(
            f"Smoke-test output directory already exists; refusing to overwrite: {output_dir}"
        )

    started = time.perf_counter()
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
            "split_config.json."
        )

    weights_spec = resolve_pretrained_weights(
        config.pretrained_weights,
        config.weights_path,
        smoke_test=True,
        architecture=config.architecture,
    )
    device = resolve_device(config.device)
    seed_settings = seed_everything(config.seed)
    use_amp = device.type == "cuda"
    if model_factory is None:
        model = build_model(
            config.architecture,
            weights_spec,
            num_classes=NUM_CLASSES,
            dropout=DROPOUT,
            allow_untrained=weights_spec.selection == "none",
        )
    else:
        model = model_factory(weights_spec)
    model.to(device)
    model.eval()

    train_dataset = FiveClassImageDataset(train_data.records, build_train_transform())
    val_dataset = FiveClassImageDataset(val_data.records, build_validation_transform())
    criterion = nn.CrossEntropyLoss(label_smoothing=LABEL_SMOOTHING)

    split_results: dict[str, Any] = {}
    checks = {
        "train_csv_schema_and_paths": True,
        "validation_csv_schema_and_paths": True,
        "train_validation_no_overlap": True,
        "rgb_loading_and_transform": False,
        "model_forward": False,
        "loss_computation": False,
    }
    for split_name, split_data, dataset in (
        ("train", train_data, train_dataset),
        ("validation", val_data, val_dataset),
    ):
        selected_indices = stratified_sample_indices(
            split_data, per_class=samples_per_class
        )
        selected_records = [split_data.records[i] for i in selected_indices]
        loader = DataLoader(
            torch.utils.data.Subset(dataset, selected_indices),
            batch_size=len(selected_indices),
            shuffle=False,
            num_workers=0,
        )
        split_started = time.perf_counter()
        try:
            images, labels = next(iter(loader))
        except Exception as exc:
            raise TrainingError(
                f"Smoke data loading failed for {split_name}: {type(exc).__name__}: {exc}"
            ) from exc
        if images.ndim != 4 or tuple(images.shape[1:]) != (3, 300, 300):
            raise TrainingError(
                f"Unexpected smoke input tensor shape for {split_name}: {tuple(images.shape)}"
            )
        checks["rgb_loading_and_transform"] = True
        images = images.to(device)
        labels = labels.to(device)
        with torch.no_grad():
            if use_amp:
                with torch.amp.autocast(device_type="cuda", dtype=torch.float16):
                    logits = model(images)
                    loss = criterion(logits, labels)
            else:
                logits = model(images)
                loss = criterion(logits, labels)
        if logits.ndim != 2 or int(logits.shape[0]) != len(selected_indices) or int(logits.shape[1]) != NUM_CLASSES:
            raise TrainingError(
                f"Unexpected logits shape for {split_name}: {tuple(logits.shape)}"
            )
        checks["model_forward"] = True
        loss_value = float(loss.detach().item())
        if not torch.isfinite(loss.detach()).all() or loss_value != loss_value:
            raise TrainingError(f"Non-finite smoke loss for {split_name}: {loss_value}")
        checks["loss_computation"] = True

        sample_per_class = {
            name: sum(1 for r in selected_records if r.label == name)
            for name in CLASS_NAMES
        }
        split_results[split_name] = {
            "csv_path": str(split_data.csv_path),
            "dataset_rows": len(split_data),
            "class_counts_full_split": dict(split_data.class_counts),
            "label_status": split_data.label_status,
            "samples_used": len(selected_indices),
            "samples_per_class": sample_per_class,
            "sample_set": "first deterministic rows per class from CSV order",
            "input_tensor_shape": list(images.shape),
            "input_dtype": str(images.dtype),
            "logits_shape": list(logits.shape),
            "loss": loss_value,
            "loss_finite": True,
            "criterion": "CrossEntropyLoss(label_smoothing=0.1)",
            "seconds": time.perf_counter() - split_started,
        }

    assert_provenance_unchanged(provenance)
    environment = collect_environment(device, seed_settings)
    environment["label_status"] = provenance.label_status
    result = {
        "schema_version": "1.0",
        "mode": "smoke_test",
        "created_utc": utc_now(),
        "duration_seconds": time.perf_counter() - started,
        "provisional": True,
        "label_status": provenance.label_status,
        "caveats": list(CAVEATS),
        "classes": list(CLASS_NAMES),
        "model": describe_model(
            weights_spec,
            architecture=config.architecture,
            num_classes=NUM_CLASSES,
            dropout=DROPOUT,
        ),
        "runtime": {
            "device": str(device),
            "seed": config.seed,
            "determinism": seed_settings,
        },
        "checks": checks,
        "training_performed": False,
        "optimizer_created": False,
        "backward_performed": False,
        "weights_updated": False,
        "checkpoints_written": False,
        "test_csv_loaded": False,
        "test_metrics_computed": False,
        "split_provenance": provenance.to_dict(),
        "inputs_unchanged_after_smoke_test": True,
        "results": split_results,
        "environment": environment,
        "note": (
            "This is a forward/loss pipeline smoke test only, not a real training run. "
            "No test data or test metrics were accessed."
        ),
    }
    output_dir.mkdir(parents=True, exist_ok=False)
    write_json_atomic(output_dir / "smoke_test.json", result)
    return result
