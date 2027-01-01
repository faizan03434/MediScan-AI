"""Isolated proposal-aligned five-class skin classification training package.

Defaults to EfficientNet-B3 and also supports MobileNetV3-Large and ResNet-50
baselines. Provisional research implementation: labels are dataset-provided
folder labels without independent clinical verification, and patient/lesion
identifiers are unavailable. The test partition is held out and is never
accepted by training.
"""
from .config import (
    ARCHITECTURE_NAME,
    CAVEATS,
    CLASS_NAMES,
    CLASS_TO_INDEX,
    DEFAULT_ARCHITECTURE,
    DEFAULT_LABEL_STATUS,
    IMAGE_SIZE,
    IMAGENET_MEAN,
    IMAGENET_STD,
    NUM_CLASSES,
    PACKAGE_VERSION,
    SUPPORTED_ARCHITECTURES,
    TrainingConfig,
)

__all__ = [
    "ARCHITECTURE_NAME",
    "CAVEATS",
    "CLASS_NAMES",
    "CLASS_TO_INDEX",
    "DEFAULT_ARCHITECTURE",
    "DEFAULT_LABEL_STATUS",
    "IMAGE_SIZE",
    "IMAGENET_MEAN",
    "IMAGENET_STD",
    "NUM_CLASSES",
    "PACKAGE_VERSION",
    "SUPPORTED_ARCHITECTURES",
    "TrainingConfig",
]
__version__ = PACKAGE_VERSION
