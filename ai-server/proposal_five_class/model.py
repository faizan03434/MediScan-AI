"""Configurable torchvision model builders with strict pretrained-weight handling.

Supports the default EfficientNet-B3 baseline plus MobileNetV3-Large and
ResNet-50 five-class baselines. All architectures use the same preprocessing
and replace the classifier with ``Dropout(p=0.3) -> Linear(feature_dim, 5)``.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import torch
from torch import nn
import torchvision.models as tv_models

from .config import (
    CLASS_NAMES,
    DEFAULT_ARCHITECTURE,
    DROPOUT,
    IMAGENET_WEIGHTS_SELECTION,
    NUM_CLASSES,
    ArchitectureSpec,
    get_architecture_spec,
)
from .errors import ConfigurationError, ModelError
from .runtime import sha256_file


@dataclass(frozen=True)
class PretrainedWeightsSpec:
    selection: str  # imagenet1k_v1 | local | none
    identifier: str
    local_path: Path | None = None
    sha256: str | None = None
    url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "selection": self.selection,
            "identifier": self.identifier,
            "local_path": str(self.local_path) if self.local_path else None,
            "sha256": self.sha256,
            "url": self.url,
        }


def _architecture_spec(architecture: str) -> ArchitectureSpec:
    try:
        return get_architecture_spec(architecture)
    except ConfigurationError as exc:
        raise ModelError(str(exc)) from exc


def _resolve_imagenet_weights(spec: ArchitectureSpec) -> Any:
    weights_enum = getattr(tv_models, spec.weights_enum_attr)
    return getattr(weights_enum, spec.weights_variant)


def _build_backbone(
    spec: ArchitectureSpec,
    weights: Any,
    *,
    dropout: float,
) -> nn.Module:
    builder = getattr(tv_models, spec.torchvision_builder)
    if spec.supports_dropout_argument:
        return builder(weights=weights, dropout=dropout)
    return builder(weights=weights)


def resolve_pretrained_weights(
    selection: str | None,
    weights_path: Path | None,
    *,
    smoke_test: bool = False,
    architecture: str = DEFAULT_ARCHITECTURE,
) -> PretrainedWeightsSpec:
    """Resolve pretrained-weight source without ever silently using random weights.

    Real training defaults to torchvision ImageNet-1K weights for the selected
    architecture. A local file can be supplied explicitly. Untrained weights are
    allowed only when an explicit smoke test asks for them and never in a real
    training run.
    """
    spec = _architecture_spec(architecture)
    if weights_path is not None:
        if selection not in (None, "local"):
            raise ModelError(
                "--weights-path cannot be combined with a different --pretrained-weights "
                f"selection ({selection!r}); use --pretrained-weights local or omit it."
            )
        selection = "local"
    if selection is None:
        selection = "none" if smoke_test else IMAGENET_WEIGHTS_SELECTION
    if selection not in {IMAGENET_WEIGHTS_SELECTION, "local", "none"}:
        raise ModelError(
            f"Unknown pretrained weights selection {selection!r}; expected "
            "imagenet1k_v1, local, or none (smoke test only)."
        )
    if selection == "local":
        if weights_path is None:
            raise ModelError("--pretrained-weights local requires --weights-path.")
        local = Path(weights_path).expanduser()
        if not local.is_file():
            raise ModelError(f"Local pretrained weights file not found: {local}")
        local_resolved = local.resolve()
        return PretrainedWeightsSpec(
            selection="local",
            identifier=f"local_file:{local_resolved}",
            local_path=local_resolved,
            sha256=sha256_file(local_resolved),
        )
    if selection == "none":
        if not smoke_test:
            raise ModelError(
                "Refusing to use untrained random weights for real training. "
                "Use torchvision ImageNet weights or supply --weights-path with "
                "--pretrained-weights local."
            )
        return PretrainedWeightsSpec(
            selection="none",
            identifier="NONE_FOR_SMOKE_TEST_ONLY",
            url=None,
        )
    return PretrainedWeightsSpec(
        selection=IMAGENET_WEIGHTS_SELECTION,
        identifier=f"torchvision:{spec.imagenet_weights_enum}",
        url=spec.weights_url,
    )


def _replace_classifier(
    model: nn.Module,
    spec: ArchitectureSpec,
    *,
    num_classes: int,
    dropout: float,
) -> None:
    if spec.classifier_attribute == "fc":
        fc = getattr(model, "fc", None)
        if not isinstance(fc, nn.Linear):
            raise ModelError(
                f"{spec.backbone} does not expose the expected torchvision fc layer."
            )
        feature_dim = int(fc.in_features)
    else:
        classifier = getattr(model, spec.classifier_attribute, None)
        if isinstance(classifier, nn.Sequential):
            linear_layers = [
                module for module in classifier if isinstance(module, nn.Linear)
            ]
        elif isinstance(classifier, nn.Linear):
            linear_layers = [classifier]
        else:
            linear_layers = []
        if not linear_layers:
            raise ModelError(
                f"{spec.backbone} does not expose a torchvision classifier linear layer."
            )
        feature_dim = int(linear_layers[0].in_features)
    if feature_dim != spec.classifier_in_features:
        raise ModelError(
            f"Unexpected {spec.backbone} classifier input dimension {feature_dim}; "
            f"expected {spec.classifier_in_features}."
        )
    head = nn.Sequential(
        nn.Dropout(p=dropout, inplace=True),
        nn.Linear(feature_dim, num_classes),
    )
    setattr(model, spec.classifier_attribute, head)


def build_model(
    architecture: str,
    weights_spec: PretrainedWeightsSpec | None = None,
    *,
    num_classes: int = NUM_CLASSES,
    dropout: float = DROPOUT,
    allow_untrained: bool = False,
) -> nn.Module:
    """Build a supported torchvision architecture with a five-class head.

    Pretrained ImageNet/local weights are loaded strictly into the original
    1000-class architecture first, then the classifier is replaced with
    ``Sequential(Dropout(p=dropout, inplace=True), Linear(feature_dim, num_classes))``.
    Passing ``None`` or a selection of ``none`` requires ``allow_untrained=True``
    (used only by explicit tests/smoke mode).
    """
    if num_classes < 1:
        raise ModelError(f"num_classes must be positive, got {num_classes!r}")
    if not (0.0 <= dropout < 1.0):
        raise ModelError(f"dropout must be in [0, 1), got {dropout!r}")
    spec = _architecture_spec(architecture)

    if weights_spec is None:
        if not allow_untrained:
            raise ModelError(
                f"Refusing to construct {spec.backbone} without weights. Supply "
                "ImageNet pretrained weights, a local weights path, or explicitly "
                "allow untrained construction for a smoke test/unit test."
            )
        model = _build_backbone(spec, None, dropout=dropout)
    elif weights_spec.selection == "none":
        if not allow_untrained:
            raise ModelError(
                "Untrained random weights are not allowed for real training; "
                "smoke tests only."
            )
        model = _build_backbone(spec, None, dropout=dropout)
    elif weights_spec.selection == IMAGENET_WEIGHTS_SELECTION:
        try:
            weights = _resolve_imagenet_weights(spec)
            model = _build_backbone(spec, weights, dropout=dropout)
        except Exception as exc:
            raise ModelError(
                f"Unable to obtain torchvision {spec.backbone} ImageNet-1K pretrained "
                f"weights ({spec.weights_url}). No random-weight fallback was used. "
                "Ensure network/cache access or supply the downloaded state_dict via "
                "--weights-path PATH --pretrained-weights local. "
                f"Underlying error: {type(exc).__name__}: {exc}"
            ) from exc
    elif weights_spec.selection == "local":
        if weights_spec.local_path is None:
            raise ModelError("Local pretrained weights selection is missing a path.")
        if not weights_spec.sha256:
            raise ModelError(
                "Local pretrained weights selection is missing a SHA-256 digest."
            )
        try:
            actual_sha256 = sha256_file(weights_spec.local_path)
        except OSError as exc:
            raise ModelError(
                f"Unable to read local pretrained weights file "
                f"{weights_spec.local_path}: {type(exc).__name__}: {exc}"
            ) from exc
        if actual_sha256 != weights_spec.sha256:
            raise ModelError(
                f"Local pretrained weights file {weights_spec.local_path} SHA-256 changed "
                f"after resolution: expected {weights_spec.sha256}, got {actual_sha256}."
            )
        # Load the pretrained 1000-class state_dict before replacing the head.
        model = _build_backbone(spec, None, dropout=dropout)
        try:
            state = torch.load(
                weights_spec.local_path,
                map_location="cpu",
                weights_only=True,
            )
            if not isinstance(state, dict):
                raise TypeError(
                    f"expected a state_dict mapping, got {type(state).__name__}"
                )
            model.load_state_dict(state, strict=True)
        except Exception as exc:
            raise ModelError(
                f"Failed to load local {spec.backbone} pretrained weights from "
                f"{weights_spec.local_path}. Expected a torchvision-compatible "
                "ImageNet-1K state_dict (raw state_dict mapping, not a 5-class "
                f"training checkpoint). Underlying error: {type(exc).__name__}: {exc}"
            ) from exc
    else:
        raise ModelError(f"Unsupported weights selection: {weights_spec.selection!r}")

    _replace_classifier(model, spec, num_classes=num_classes, dropout=dropout)
    # Useful, non-parameter provenance attributes for downstream inspection.
    model.proposal_class_names = list(CLASS_NAMES) if num_classes == len(CLASS_NAMES) else []
    model.proposal_architecture = spec.architecture_name
    model.proposal_architecture_key = spec.key
    model.proposal_dropout = dropout
    return model


def build_efficientnet_b3(
    weights_spec: PretrainedWeightsSpec | None = None,
    *,
    num_classes: int = NUM_CLASSES,
    dropout: float = DROPOUT,
    allow_untrained: bool = False,
) -> nn.Module:
    """Build torchvision EfficientNet-B3 with a five-class dropout-0.3 head.

    Backward-compatible wrapper around :func:`build_model` for the default
    baseline. Passing ``None`` or a selection of ``none`` requires
    ``allow_untrained=True`` (used only by explicit tests/smoke mode).
    """
    return build_model(
        "efficientnet_b3",
        weights_spec,
        num_classes=num_classes,
        dropout=dropout,
        allow_untrained=allow_untrained,
    )


def describe_model(
    weights_spec: PretrainedWeightsSpec,
    *,
    architecture: str = DEFAULT_ARCHITECTURE,
    num_classes: int = NUM_CLASSES,
    dropout: float = DROPOUT,
) -> dict[str, Any]:
    spec = _architecture_spec(architecture)
    return {
        "architecture": spec.architecture_name,
        "implementation": spec.implementation,
        "backbone": spec.backbone,
        "classifier": {
            "structure": spec.classifier_structure,
            "dropout": dropout,
            "in_features": spec.classifier_in_features,
            "out_features": num_classes,
            "bias": True,
        },
        "output_shape": ["batch", num_classes],
        "num_classes": num_classes,
        "class_order": list(CLASS_NAMES),
        "pretrained_weights": weights_spec.to_dict(),
        "pretrained_weight_identifier": weights_spec.identifier,
        "weights_download_enabled": weights_spec.selection == IMAGENET_WEIGHTS_SELECTION,
    }
