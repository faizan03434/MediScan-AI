"""Configuration and proposal constants for the isolated five-class pipeline.

The five-class order below is the proposal-approved order. Labels in the
provisional split are dataset-provided folder labels, not independently
clinically verified, and patient/lesion identifiers are unavailable.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from .errors import ConfigurationError

PACKAGE_VERSION = "1.0.0"

CLASS_NAMES: tuple[str, ...] = ("Eczema", "Melanoma", "BCC", "NV", "BKL")
CLASS_TO_INDEX: dict[str, int] = {
    name: index for index, name in enumerate(CLASS_NAMES)
}
NUM_CLASSES = len(CLASS_NAMES)

IMAGE_SIZE = 300
RESIZE_SHORT_SIDE = 320
IMAGENET_MEAN: tuple[float, float, float] = (0.485, 0.456, 0.406)
IMAGENET_STD: tuple[float, float, float] = (0.229, 0.224, 0.225)

DROPOUT = 0.3
LABEL_SMOOTHING = 0.1
DEFAULT_EPOCHS = 60
DEFAULT_BATCH_SIZE = 32
DEFAULT_LEARNING_RATE = 5e-5
DEFAULT_NUM_WORKERS = 4
DEFAULT_SEED = 42
DEFAULT_PATIENCE = 10

ADAMW_WEIGHT_DECAY = 0.01
ADAMW_BETAS = (0.9, 0.999)
ADAMW_EPS = 1e-8

ONECYCLE_PCT_START = 0.3
ONECYCLE_ANNEAL_STRATEGY = "cos"
ONECYCLE_DIV_FACTOR = 25.0
ONECYCLE_FINAL_DIV_FACTOR = 10000.0

IMAGENET_WEIGHTS_SELECTION = "imagenet1k_v1"
DEFAULT_ARCHITECTURE = "efficientnet_b3"


@dataclass(frozen=True)
class ArchitectureSpec:
    """Immutable architecture definition for a five-class baseline model."""

    key: str
    architecture_name: str
    implementation: str
    backbone: str
    torchvision_builder: str
    weights_enum_attr: str
    weights_variant: str
    weights_url: str
    weights_filename: str
    classifier_attribute: str
    classifier_in_features: int
    classifier_structure: str
    dropout: float
    supports_dropout_argument: bool = True

    @property
    def imagenet_weights_enum(self) -> str:
        return f"{self.weights_enum_attr}.{self.weights_variant}"


ARCHITECTURES: dict[str, ArchitectureSpec] = {
    spec.key: spec
    for spec in (
        ArchitectureSpec(
            key="efficientnet_b3",
            architecture_name="torchvision.models.efficientnet_b3",
            implementation="torchvision.models.efficientnet_b3",
            backbone="EfficientNet-B3",
            torchvision_builder="efficientnet_b3",
            weights_enum_attr="EfficientNet_B3_Weights",
            weights_variant="IMAGENET1K_V1",
            weights_url=(
                "https://download.pytorch.org/models/"
                "efficientnet_b3_rwightman-b3899882.pth"
            ),
            weights_filename="efficientnet_b3_rwightman-b3899882.pth",
            classifier_attribute="classifier",
            classifier_in_features=1536,
            classifier_structure="Sequential(Dropout, Linear)",
            dropout=DROPOUT,
        ),
        ArchitectureSpec(
            key="mobilenet_v3_large",
            architecture_name="torchvision.models.mobilenet_v3_large",
            implementation="torchvision.models.mobilenet_v3_large",
            backbone="MobileNetV3-Large",
            torchvision_builder="mobilenet_v3_large",
            weights_enum_attr="MobileNet_V3_Large_Weights",
            weights_variant="IMAGENET1K_V1",
            weights_url=(
                "https://download.pytorch.org/models/"
                "mobilenet_v3_large-8738ca79.pth"
            ),
            weights_filename="mobilenet_v3_large-8738ca79.pth",
            classifier_attribute="classifier",
            classifier_in_features=960,
            classifier_structure="Sequential(Dropout, Linear)",
            dropout=DROPOUT,
        ),
        ArchitectureSpec(
            key="resnet50",
            architecture_name="torchvision.models.resnet50",
            implementation="torchvision.models.resnet50",
            backbone="ResNet-50",
            torchvision_builder="resnet50",
            weights_enum_attr="ResNet50_Weights",
            weights_variant="IMAGENET1K_V1",
            weights_url="https://download.pytorch.org/models/resnet50-0676ba61.pth",
            weights_filename="resnet50-0676ba61.pth",
            classifier_attribute="fc",
            classifier_in_features=2048,
            classifier_structure="Sequential(Dropout, Linear)",
            dropout=DROPOUT,
            supports_dropout_argument=False,
        ),
    )
}
SUPPORTED_ARCHITECTURES: tuple[str, ...] = tuple(ARCHITECTURES)


def get_architecture_spec(architecture: str) -> ArchitectureSpec:
    if not isinstance(architecture, str) or architecture not in ARCHITECTURES:
        supported = ", ".join(SUPPORTED_ARCHITECTURES)
        raise ConfigurationError(
            f"Unknown architecture {architecture!r}; expected one of: {supported}."
        )
    return ARCHITECTURES[architecture]


_EFFICIENTNET_B3_SPEC = ARCHITECTURES["efficientnet_b3"]
ARCHITECTURE_NAME = _EFFICIENTNET_B3_SPEC.architecture_name
IMAGENET_WEIGHTS_ENUM = _EFFICIENTNET_B3_SPEC.imagenet_weights_enum
IMAGENET_WEIGHTS_URL = _EFFICIENTNET_B3_SPEC.weights_url

DEFAULT_LABEL_STATUS = (
    "DATASET_PROVIDED_FOLDER_LABEL_NOT_INDEPENDENTLY_VERIFIED"
)

TRAIN_AUGMENTATION_SPEC: dict[str, object] = {
    "random_rotation": {
        "degrees": 7,
        "interpolation": "bilinear",
        "fill": 0,
    },
    "random_horizontal_flip": {"p": 0.5},
    "color_jitter": {
        "brightness": 0.1,
        "contrast": 0.1,
        "saturation": 0.1,
        "hue": 0.02,
    },
}

VALIDATION_TRANSFORM_SPEC: list[str] = [
    "Resize(short_side=320, interpolation=bicubic, antialias=True)",
    "CenterCrop(300)",
    "ToTensor()",
    "Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225])",
]

TRAIN_TRANSFORM_SPEC: list[str] = [
    "Resize(short_side=320, interpolation=bicubic, antialias=True)",
    "RandomRotation(degrees=7, interpolation=bilinear, fill=0)",
    "CenterCrop(300)",
    "RandomHorizontalFlip(p=0.5)",
    "ColorJitter(brightness=0.1, contrast=0.1, saturation=0.1, hue=0.02)",
    "ToTensor()",
    "Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225])",
]

CAVEATS: tuple[str, ...] = (
    "PROVISIONAL SPLIT: labels are dataset-provided folder labels, not independently clinically verified.",
    "Patient/lesion identifiers are unavailable; patient- or lesion-independent evaluation cannot be guaranteed.",
    "The split is image-level stratified only; residual near-duplicate or same-patient leakage cannot be excluded.",
    "test.csv is held out: never use it for training, early stopping, hyperparameter tuning, or model selection.",
    "Dataset author permission/licensing remains pending; keep data and derived artifacts local/private and do not publish weights without permission.",
)


@dataclass(frozen=True)
class TrainingConfig:
    """Resolved settings for a real training run or explicit CPU smoke test."""

    train_csv: Path
    validation_csv: Path
    data_root: Path
    output_dir: Path
    split_manifest: Path
    split_config: Path
    epochs: int = DEFAULT_EPOCHS
    batch_size: int = DEFAULT_BATCH_SIZE
    learning_rate: float = DEFAULT_LEARNING_RATE
    num_workers: int = DEFAULT_NUM_WORKERS
    seed: int = DEFAULT_SEED
    patience: int = DEFAULT_PATIENCE
    pretrained_weights: str = IMAGENET_WEIGHTS_SELECTION
    weights_path: Path | None = None
    device: str = "auto"
    smoke_test: bool = False
    resume_from: Path | None = None
    architecture: str = DEFAULT_ARCHITECTURE

    def __post_init__(self) -> None:
        object.__setattr__(self, "train_csv", Path(self.train_csv))
        object.__setattr__(self, "validation_csv", Path(self.validation_csv))
        object.__setattr__(self, "data_root", Path(self.data_root))
        object.__setattr__(self, "output_dir", Path(self.output_dir))
        object.__setattr__(self, "split_manifest", Path(self.split_manifest))
        object.__setattr__(self, "split_config", Path(self.split_config))
        if self.weights_path is not None:
            object.__setattr__(self, "weights_path", Path(self.weights_path))
        if self.resume_from is not None:
            object.__setattr__(self, "resume_from", Path(self.resume_from))
        if self.smoke_test and self.resume_from is not None:
            raise ConfigurationError(
                "--resume-from cannot be combined with --smoke-test; smoke mode "
                "never creates or restores training checkpoints."
            )
        get_architecture_spec(self.architecture)

        for label, path in (
            ("train CSV", self.train_csv),
            ("validation CSV", self.validation_csv),
        ):
            if path.name.casefold() == "test.csv":
                raise ConfigurationError(
                    f"Refusing {label} input named 'test.csv'; the test partition is "
                    "held out from training, early stopping, and model selection."
                )
        if self._same_path(self.train_csv, self.validation_csv):
            raise ConfigurationError(
                "Train CSV and validation CSV must be different files."
            )
        if self._same_path(self.train_csv, self.split_manifest) or self._same_path(
            self.validation_csv, self.split_manifest
        ):
            raise ConfigurationError(
                "Train/validation CSV must not be the split manifest itself."
            )
        if self._same_path(self.train_csv, self.split_config) or self._same_path(
            self.validation_csv, self.split_config
        ):
            raise ConfigurationError(
                "Train/validation CSV must not be the split config JSON."
            )

        if isinstance(self.epochs, bool) or not isinstance(self.epochs, int) or self.epochs < 1:
            raise ConfigurationError(f"epochs must be a positive integer, got {self.epochs!r}")
        if isinstance(self.batch_size, bool) or not isinstance(self.batch_size, int) or self.batch_size < 1:
            raise ConfigurationError(
                f"batch_size must be a positive integer, got {self.batch_size!r}"
            )
        if (
            isinstance(self.learning_rate, bool)
            or not isinstance(self.learning_rate, (int, float))
            or not math.isfinite(float(self.learning_rate))
            or float(self.learning_rate) <= 0
        ):
            raise ConfigurationError(
                f"learning_rate must be a positive finite number, got {self.learning_rate!r}"
            )
        object.__setattr__(self, "learning_rate", float(self.learning_rate))
        if (
            isinstance(self.num_workers, bool)
            or not isinstance(self.num_workers, int)
            or self.num_workers < 0
        ):
            raise ConfigurationError(
                f"num_workers must be a non-negative integer, got {self.num_workers!r}"
            )
        if isinstance(self.seed, bool) or not isinstance(self.seed, int) or self.seed < 0:
            raise ConfigurationError(f"seed must be a non-negative integer, got {self.seed!r}")
        if isinstance(self.patience, bool) or not isinstance(self.patience, int) or self.patience < 1:
            raise ConfigurationError(
                f"patience must be a positive integer, got {self.patience!r}"
            )
        if not isinstance(self.device, str) or self.device not in {"auto", "cpu", "cuda"}:
            raise ConfigurationError(
                f"device must be one of auto/cpu/cuda, got {self.device!r}"
            )
        if not isinstance(self.pretrained_weights, str) or self.pretrained_weights not in {
            IMAGENET_WEIGHTS_SELECTION,
            "local",
            "none",
        }:
            raise ConfigurationError(
                "pretrained_weights must be one of imagenet1k_v1/local/none, "
                f"got {self.pretrained_weights!r}"
            )
        if self.pretrained_weights == "none" and not self.smoke_test:
            raise ConfigurationError(
                "Untrained random weights ('none') are only permitted in explicit "
                "--smoke-test mode, never for real training. Use ImageNet pretrained "
                "weights or --weights-path with --pretrained-weights local."
            )
        if self.pretrained_weights == "local" and self.weights_path is None:
            raise ConfigurationError(
                "--pretrained-weights local requires --weights-path."
            )
        if self.weights_path is not None and self.pretrained_weights != "local":
            raise ConfigurationError(
                "--weights-path requires --pretrained-weights local."
            )

    @staticmethod
    def _same_path(a: Path, b: Path) -> bool:
        try:
            return a.resolve() == b.resolve()
        except OSError:
            return a.absolute() == b.absolute()
