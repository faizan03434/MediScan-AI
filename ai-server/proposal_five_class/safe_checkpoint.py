"""Fail-closed safe loading and validation for five-class checkpoints.

Only ``torch.load(..., weights_only=True)`` is ever used. A temporary, explicit
NumPy safe-global allowlist is registered for each load and always cleared
afterwards (restoring any pre-existing registrations). There is deliberately no
fallback to the unsafe full-pickle loader.
"""
from __future__ import annotations

import codecs
import math
import threading
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import nn

from . import model as model_module
from .config import (
    CLASS_NAMES,
    NUM_CLASSES,
    SUPPORTED_ARCHITECTURES,
    ArchitectureSpec,
    get_architecture_spec,
)
from .errors import CheckpointError

CHECKPOINT_FORMAT_VERSION = "1.0"

_NUMPY_CORE_MODULE_PATHS = ("numpy._core.multiarray", "numpy.core.multiarray")
_SAFE_DTYPE_CLASS_NAMES = (
    "BoolDType",
    "Int8DType",
    "Int16DType",
    "Int32DType",
    "Int64DType",
    "UInt8DType",
    "UInt16DType",
    "UInt32DType",
    "UInt64DType",
    "Float16DType",
    "Float32DType",
    "Float64DType",
    "Complex64DType",
    "Complex128DType",
)

SAFE_LOAD_DESCRIPTION = (
    "torch.load(..., weights_only=True) with explicit NumPy safe globals: "
    "numpy.ndarray, numpy.dtype, the actual NumPy _reconstruct and scalar "
    "functions plus compatibility aliases for numpy._core.multiarray and "
    "numpy.core.multiarray (alias __qualname__ matches the global name), "
    "codecs.encode, and explicit NumPy dtype classes; temporary safe-global "
    "registrations are cleared after load."
)


def _numpy_core_module() -> Any:
    try:
        import numpy._core.multiarray as module
    except ImportError:  # pragma: no cover - old NumPy without _core alias
        import numpy.core.multiarray as module
    return module


def _make_compatibility_alias(real: Any, *, module_path: str, name: str) -> Any:
    def alias(*args: Any, **kwargs: Any) -> Any:
        return real(*args, **kwargs)

    # PyTorch's safe unpickler maps GLOBAL module.name into its allowlist. Some
    # PyTorch releases key on __qualname__, so set module/name/qualname together.
    alias.__module__ = module_path
    alias.__name__ = name
    alias.__qualname__ = name
    alias.__doc__ = f"Safe compatibility alias for {module_path}.{name}."
    return alias


def build_numpy_safe_globals() -> list[Any]:
    """Return the explicit allowlist needed to unpickle NumPy RNG state safely."""
    core = _numpy_core_module()
    real_reconstruct = core._reconstruct
    real_scalar = core.scalar
    safe_globals: list[Any] = [np.ndarray, np.dtype, codecs.encode]

    for real, name in ((real_reconstruct, "_reconstruct"), (real_scalar, "scalar")):
        if real not in safe_globals:
            safe_globals.append(real)
        actual_module = getattr(real, "__module__", "")
        for module_path in _NUMPY_CORE_MODULE_PATHS:
            if module_path != actual_module:
                safe_globals.append(
                    _make_compatibility_alias(
                        real, module_path=module_path, name=name
                    )
                )

    dtypes_module = getattr(np, "dtypes", None)
    if dtypes_module is not None:
        for dtype_name in _SAFE_DTYPE_CLASS_NAMES:
            dtype_class = getattr(dtypes_module, dtype_name, None)
            if isinstance(dtype_class, type):
                safe_globals.append(dtype_class)
    return safe_globals


def _snapshot_safe_globals() -> list[Any] | None:
    getter = getattr(torch.serialization, "get_safe_globals", None)
    if not callable(getter):
        return None
    try:
        return list(getter())
    except Exception:
        return None


_SAFE_GLOBALS_LOCK = threading.Lock()


def safe_torch_load(path: Path, *, map_location: Any = "cpu") -> Any:
    """Load a checkpoint with weights_only=True and temporary safe globals."""
    checkpoint_path = Path(path)
    safe_globals = build_numpy_safe_globals()
    with _SAFE_GLOBALS_LOCK:
        previous = _snapshot_safe_globals()
        try:
            torch.serialization.add_safe_globals(safe_globals)
            return torch.load(
                checkpoint_path,
                map_location=map_location,
                weights_only=True,
            )
        finally:
            torch.serialization.clear_safe_globals()
            if previous:
                torch.serialization.add_safe_globals(previous)


def safe_load_checkpoint_payload(
    path: Path, *, map_location: Any = "cpu"
) -> dict[str, Any]:
    """Safely load a dictionary checkpoint payload, wrapping failures clearly."""
    checkpoint_path = Path(path)
    if not checkpoint_path.is_file():
        raise CheckpointError(f"Checkpoint not found: {checkpoint_path}")
    try:
        payload = safe_torch_load(checkpoint_path, map_location=map_location)
    except CheckpointError:
        raise
    except Exception as exc:
        # No fallback to a full-pickle load: unsupported globals/malicious
        # payloads fail closed here.
        raise CheckpointError(
            "Failed to safely load checkpoint "
            f"{checkpoint_path} with weights_only=True: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise CheckpointError(
            f"Invalid checkpoint {checkpoint_path}: expected a dictionary payload, "
            f"got {type(payload).__name__}."
        )
    return payload


def _metadata_value_matches(expected: Any, actual: Any) -> bool:
    """Compare expected metadata values without ambiguous container truth tests."""
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual == expected
    if isinstance(expected, (int, float)):
        if isinstance(actual, bool) or not isinstance(actual, (int, float)):
            return False
        try:
            expected_float = float(expected)
            actual_float = float(actual)
        except (OverflowError, ValueError):
            return False
        return (
            math.isfinite(expected_float)
            and math.isfinite(actual_float)
            and actual_float == expected_float
        )
    if expected is None:
        return actual is None
    if isinstance(expected, str):
        return isinstance(actual, str) and actual == expected
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(
                _metadata_value_matches(expected_item, actual_item)
                for expected_item, actual_item in zip(expected, actual)
            )
        )
    if isinstance(expected, dict):
        if not isinstance(actual, dict) or len(actual) != len(expected):
            return False
        for key, expected_value in expected.items():
            if key not in actual or not _metadata_value_matches(
                expected_value, actual[key]
            ):
                return False
        return True
    return type(actual) is type(expected) and actual == expected


def _require_metadata_equal(field: str, expected: Any, actual: Any) -> None:
    if not _metadata_value_matches(expected, actual):
        raise CheckpointError(
            f"Incompatible checkpoint for {field}: expected {expected!r}, "
            f"found {actual!r}."
        )


def validate_model_state_dict_tensors(
    state_dict: Any,
    *,
    require_float32: bool = False,
    context: str = "model_state_dict",
) -> None:
    """Validate tensor keys, dtypes (when required), and finiteness."""
    if not isinstance(state_dict, dict) or not state_dict:
        raise CheckpointError(
            f"Invalid checkpoint: {context} must be a non-empty state dict mapping."
        )
    for key, value in state_dict.items():
        if not isinstance(key, str) or not key:
            raise CheckpointError(f"Invalid checkpoint {context} key: {key!r}.")
        if not isinstance(value, torch.Tensor):
            raise CheckpointError(
                f"Invalid checkpoint {context} entry {key!r}: expected torch.Tensor, "
                f"got {type(value).__name__}."
            )
        if require_float32 and value.is_floating_point() and value.dtype != torch.float32:
            raise CheckpointError(
                f"Invalid checkpoint {context} tensor {key!r}: expected float32, "
                f"got {value.dtype}."
            )
        if value.is_floating_point() or value.is_complex():
            try:
                finite = bool(torch.isfinite(value.detach()).all().item())
            except Exception as exc:
                raise CheckpointError(
                    f"Invalid checkpoint {context} tensor {key!r}: "
                    f"cannot validate finiteness: {type(exc).__name__}: {exc}"
                ) from exc
            if not finite:
                raise CheckpointError(
                    f"Non-finite value in checkpoint {context} tensor {key!r}."
                )


def validate_checkpoint_basic_payload(payload: Any) -> dict[str, Any]:
    """Basic structural/finite checks shared by training resume loading."""
    if not isinstance(payload, dict):
        raise CheckpointError(
            f"Invalid checkpoint: expected a dictionary payload, got {type(payload).__name__}."
        )
    if "format_version" in payload and not _metadata_value_matches(
        CHECKPOINT_FORMAT_VERSION, payload["format_version"]
    ):
        raise CheckpointError(
            "Incompatible checkpoint format_version: "
            f"expected {CHECKPOINT_FORMAT_VERSION!r}, "
            f"found {payload['format_version']!r}."
        )
    allowed_architectures = {
        get_architecture_spec(key).architecture_name
        for key in SUPPORTED_ARCHITECTURES
    }
    if "architecture" in payload:
        actual_architecture = payload["architecture"]
        if (
            not isinstance(actual_architecture, str)
            or actual_architecture not in allowed_architectures
        ):
            raise CheckpointError(
                "Incompatible checkpoint for architecture: expected one of "
                f"{sorted(allowed_architectures)}, found {actual_architecture!r}."
            )
    if "num_classes" in payload:
        value = payload["num_classes"]
        if isinstance(value, bool) or not isinstance(value, int) or value != NUM_CLASSES:
            raise CheckpointError(
                f"Incompatible checkpoint for num_classes: expected {NUM_CLASSES}, "
                f"found {value!r}."
            )
    if "class_names" in payload:
        _require_metadata_equal(
            "class_names", list(CLASS_NAMES), payload["class_names"]
        )
    if "model_state_dict" in payload:
        validate_model_state_dict_tensors(
            payload["model_state_dict"], require_float32=False
        )
    return payload


def _require_architecture_metadata(
    field: str, spec: ArchitectureSpec, actual: Any
) -> None:
    if not isinstance(actual, str) or actual not in {
        spec.architecture_name,
        spec.key,
    }:
        raise CheckpointError(
            f"Incompatible checkpoint for {field}: expected "
            f"{spec.architecture_name!r} (or key {spec.key!r}), found {actual!r}."
        )


def _require_optional_equal(
    field: str,
    expected: Any,
    mapping: dict[str, Any],
    key: str,
) -> None:
    if key in mapping:
        _require_metadata_equal(field, expected, mapping[key])


REQUIRED_EVALUATION_METADATA_KEYS = (
    "format_version",
    "architecture",
    "num_classes",
    "class_names",
    "config",
    "label_status",
    "epoch",
    "best_epoch",
)


def validate_five_class_checkpoint_metadata(
    checkpoint: Any,
    *,
    architecture: str,
    require_complete_metadata: bool = False,
) -> ArchitectureSpec:
    """Validate architecture, classifier configuration, and class metadata.

    When ``require_complete_metadata`` is true (used by locked-test
    evaluation), all metadata fields recorded by the frozen training pipeline
    must be present, including a validated class-index mapping.
    """
    spec = get_architecture_spec(architecture)
    if not isinstance(checkpoint, dict):
        raise CheckpointError(
            f"Invalid checkpoint: expected a dictionary payload, got {type(checkpoint).__name__}."
        )
    required_keys = [
        "architecture",
        "num_classes",
        "class_names",
        "model_state_dict",
    ]
    if require_complete_metadata:
        required_keys.extend(
            key
            for key in REQUIRED_EVALUATION_METADATA_KEYS
            if key not in required_keys
        )
    missing = [key for key in required_keys if key not in checkpoint]
    if missing:
        raise CheckpointError(
            "Invalid checkpoint: missing required key(s): " + ", ".join(missing)
        )
    format_version = checkpoint.get("format_version", CHECKPOINT_FORMAT_VERSION)
    if not _metadata_value_matches(CHECKPOINT_FORMAT_VERSION, format_version):
        raise CheckpointError(
            "Incompatible checkpoint format_version: "
            f"expected {CHECKPOINT_FORMAT_VERSION!r}, "
            f"found {format_version!r}."
        )
    _require_architecture_metadata(
        "architecture", spec, checkpoint["architecture"]
    )
    _require_metadata_equal("num_classes", NUM_CLASSES, checkpoint["num_classes"])
    _require_metadata_equal(
        "class_names", list(CLASS_NAMES), checkpoint["class_names"]
    )

    class_to_index = {name: index for index, name in enumerate(CLASS_NAMES)}
    top_level_mapping_present = False
    for mapping_key in ("class_to_idx", "class_to_index"):
        if mapping_key in checkpoint:
            _require_metadata_equal(
                mapping_key, class_to_index, checkpoint[mapping_key]
            )
            top_level_mapping_present = True

    config_doc = checkpoint.get("config")
    if config_doc is not None:
        if not isinstance(config_doc, dict):
            raise CheckpointError("Invalid checkpoint: config must be an object.")
        _require_optional_equal(
            "config.class_order", list(CLASS_NAMES), config_doc, "class_order"
        )
        _require_optional_equal(
            "config.class_to_index",
            class_to_index,
            config_doc,
            "class_to_index",
        )
        _require_optional_equal(
            "config.class_to_idx",
            class_to_index,
            config_doc,
            "class_to_idx",
        )
        if "model" in config_doc:
            model_cfg = config_doc["model"]
            if not isinstance(model_cfg, dict):
                raise CheckpointError(
                    "Invalid checkpoint config: model must be an object."
                )
            if "architecture" in model_cfg:
                _require_architecture_metadata(
                    "config.model.architecture",
                    spec,
                    model_cfg["architecture"],
                )
            _require_optional_equal(
                "config.model.implementation",
                spec.implementation,
                model_cfg,
                "implementation",
            )
            _require_optional_equal(
                "config.model.backbone", spec.backbone, model_cfg, "backbone"
            )
            _require_optional_equal(
                "config.model.num_classes",
                NUM_CLASSES,
                model_cfg,
                "num_classes",
            )
            _require_optional_equal(
                "config.model.class_order",
                list(CLASS_NAMES),
                model_cfg,
                "class_order",
            )
            _require_optional_equal(
                "config.model.output_shape",
                ["batch", NUM_CLASSES],
                model_cfg,
                "output_shape",
            )
            if "classifier" in model_cfg:
                classifier_cfg = model_cfg["classifier"]
                if not isinstance(classifier_cfg, dict):
                    raise CheckpointError(
                        "Invalid checkpoint config: model.classifier must be an object."
                    )
                _require_optional_equal(
                    "config.model.classifier.structure",
                    spec.classifier_structure,
                    classifier_cfg,
                    "structure",
                )
                _require_optional_equal(
                    "config.model.classifier.dropout",
                    spec.dropout,
                    classifier_cfg,
                    "dropout",
                )
                _require_optional_equal(
                    "config.model.classifier.in_features",
                    spec.classifier_in_features,
                    classifier_cfg,
                    "in_features",
                )
                _require_optional_equal(
                    "config.model.classifier.out_features",
                    NUM_CLASSES,
                    classifier_cfg,
                    "out_features",
                )
                _require_optional_equal(
                    "config.model.classifier.bias",
                    True,
                    classifier_cfg,
                    "bias",
                )

    if require_complete_metadata:
        if not isinstance(config_doc, dict):
            raise CheckpointError(
                "Invalid checkpoint: complete config object is required for evaluation."
            )
        missing_config = [
            key
            for key in ("class_order", "label_status", "model")
            if key not in config_doc
        ]
        if missing_config:
            raise CheckpointError(
                "Invalid checkpoint config: missing required evaluation key(s): "
                + ", ".join(missing_config)
            )
        if not isinstance(config_doc["model"], dict):
            raise CheckpointError(
                "Invalid checkpoint config: model must be an object."
            )
        mapping_present = top_level_mapping_present or any(
            key in config_doc for key in ("class_to_index", "class_to_idx")
        )
        if not mapping_present:
            raise CheckpointError(
                "Invalid checkpoint: missing required class index mapping "
                "(config.class_to_index or top-level class_to_idx)."
            )

    label_status = checkpoint.get("label_status")
    if label_status is not None:
        if not isinstance(label_status, str) or not label_status.strip():
            raise CheckpointError(
                f"Invalid checkpoint label_status: {label_status!r}."
            )
        if config_doc is not None and "label_status" in config_doc:
            _require_metadata_equal(
                "config.label_status", label_status, config_doc["label_status"]
            )
    for field in ("epoch", "best_epoch"):
        if field in checkpoint:
            value = checkpoint[field]
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise CheckpointError(
                    f"Invalid checkpoint {field}: expected positive int, got {value!r}."
                )
    if "best_val_macro_f1" in checkpoint:
        value = checkpoint["best_val_macro_f1"]
        try:
            finite_macro_f1 = math.isfinite(float(value))
        except (OverflowError, TypeError, ValueError):
            finite_macro_f1 = False
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not finite_macro_f1
        ):
            raise CheckpointError(
                "Invalid checkpoint best_val_macro_f1: expected finite number, "
                f"got {value!r}."
            )
    return spec


def validate_five_class_checkpoint_state_dict(
    checkpoint: dict[str, Any],
    spec: ArchitectureSpec,
) -> None:
    """Validate all state-dict tensors and the architecture-specific five-class head."""
    state_dict = checkpoint.get("model_state_dict")
    validate_model_state_dict_tensors(state_dict, require_float32=True)
    if not isinstance(state_dict, dict):
        raise CheckpointError("Invalid checkpoint: model_state_dict must be a mapping.")
    head_prefix = f"{spec.classifier_attribute}.1"
    expected_shapes = {
        f"{head_prefix}.weight": (NUM_CLASSES, spec.classifier_in_features),
        f"{head_prefix}.bias": (NUM_CLASSES,),
    }
    for key, expected_shape in expected_shapes.items():
        if key not in state_dict:
            raise CheckpointError(
                f"Invalid checkpoint: missing five-class classifier tensor {key!r}."
            )
        tensor = state_dict[key]
        if tuple(tensor.shape) != expected_shape:
            raise CheckpointError(
                f"Invalid checkpoint classifier tensor {key!r}: expected shape "
                f"{expected_shape}, got {tuple(tensor.shape)}."
            )


def validate_five_class_model_head(
    model: nn.Module, spec: ArchitectureSpec
) -> nn.Sequential:
    head = getattr(model, spec.classifier_attribute, None)
    if not isinstance(head, nn.Sequential) or len(head) != 2:
        raise CheckpointError(
            f"{spec.backbone} does not expose the expected two-layer Sequential classifier head."
        )
    dropout, linear = head[0], head[1]
    if (
        not isinstance(dropout, nn.Dropout)
        or abs(float(dropout.p) - float(spec.dropout)) > 1e-12
        or not bool(dropout.inplace)
    ):
        raise CheckpointError(
            f"{spec.backbone} classifier dropout layer does not match the frozen five-class head."
        )
    if (
        not isinstance(linear, nn.Linear)
        or int(linear.in_features) != spec.classifier_in_features
        or int(linear.out_features) != NUM_CLASSES
        or linear.bias is None
    ):
        raise CheckpointError(
            f"{spec.backbone} classifier linear layer does not match the frozen five-class head."
        )
    return head


def load_five_class_model_from_checkpoint(
    checkpoint: dict[str, Any],
    *,
    architecture: str,
    require_complete_metadata: bool = False,
) -> tuple[nn.Module, ArchitectureSpec]:
    """Validate metadata/state and strictly load a checkpoint into a fresh model.

    Construction uses the frozen proposal model factory with untrained
    placeholder weights; every parameter/buffer is then replaced by a strict,
    bitwise-verified checkpoint load. No network access occurs.
    """
    spec = validate_five_class_checkpoint_metadata(
        checkpoint,
        architecture=architecture,
        require_complete_metadata=require_complete_metadata,
    )
    validate_five_class_checkpoint_state_dict(checkpoint, spec)
    placeholder_spec = model_module.PretrainedWeightsSpec(
        selection="none",
        identifier="EVALUATION_ONLY_REPLACED_BY_STRICT_CHECKPOINT_LOAD",
    )
    try:
        model = model_module.build_model(
            architecture,
            placeholder_spec,
            num_classes=NUM_CLASSES,
            dropout=spec.dropout,
            allow_untrained=True,
        )
    except Exception as exc:
        raise CheckpointError(
            f"Failed to construct {spec.backbone} model container: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    validate_five_class_model_head(model, spec)

    state_dict = checkpoint["model_state_dict"]
    try:
        load_result = model.load_state_dict(state_dict, strict=True)
    except Exception as exc:
        raise CheckpointError(
            f"Strict model_state_dict load failed for {spec.backbone}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    if getattr(load_result, "missing_keys", None) or getattr(
        load_result, "unexpected_keys", None
    ):
        raise CheckpointError(
            f"Strict model_state_dict load mismatch for {spec.backbone}: {load_result}"
        )

    loaded_state = model.state_dict()
    if set(loaded_state) != set(state_dict):
        raise CheckpointError(
            "Loaded model state_dict keys differ from the checkpoint state_dict."
        )
    for key, loaded in loaded_state.items():
        saved = state_dict[key]
        if tuple(loaded.shape) != tuple(saved.shape) or loaded.dtype != saved.dtype:
            raise CheckpointError(
                f"Loaded tensor {key!r} shape/dtype differs from checkpoint: "
                f"{tuple(loaded.shape)}/{loaded.dtype} vs "
                f"{tuple(saved.shape)}/{saved.dtype}."
            )
        try:
            bitwise_equal = torch.equal(
                loaded.detach().cpu(), saved.detach().cpu()
            )
        except Exception as exc:
            raise CheckpointError(
                f"Loaded checkpoint tensor {key!r} could not be compared: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        if not bitwise_equal:
            raise CheckpointError(
                f"Loaded checkpoint tensor {key!r} is not bitwise equal to saved tensor."
            )
    for name, tensor in list(model.named_parameters()) + list(model.named_buffers()):
        if tensor.is_floating_point() and tensor.dtype != torch.float32:
            raise CheckpointError(
                f"Model tensor {name!r} is {tensor.dtype}, expected float32."
            )
    return model, spec
