"""Five-class skin model service (research-only, validation-selected checkpoint)."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from proposal_five_class.config import CLASS_NAMES

if TYPE_CHECKING:
    import torch

EXPECTED_CHECKPOINT_SHA256 = "7af984d23d4313eadc7f2527d606585123f7ff4f4ee6563e6e74c3e6de3c47c4"
EXPECTED_ARCHITECTURE = "mobilenet_v3_large"
EXPECTED_LABEL_STATUS = "DATASET_PROVIDED_FOLDER_LABEL_NOT_INDEPENDENTLY_VERIFIED"

CLASS_DISPLAY_NAMES = {
    "Eczema": "Eczema",
    "Melanoma": "Melanoma",
    "BCC": "Basal Cell Carcinoma (BCC)",
    "NV": "Melanocytic Nevus",
    "BKL": "Benign Keratosis-like Lesion (BKL)",
}
DISPLAY_CLASS_ORDER = [CLASS_DISPLAY_NAMES[name] for name in CLASS_NAMES]

DISCLAIMER = (
    "Research-only five-class skin model output. Not a clinical diagnosis; "
    "labels are dataset-provided and not independently clinically verified. "
    "A qualified clinician must review this result before any clinical use."
)

PROBABILITY_SUM_TOLERANCE = 1e-4


class FiveClassSkinInferenceError(RuntimeError):
    """Raised when five-class model loading or inference fails closed."""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class FiveClassPredictionResponse(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, protected_namespaces=())

    predicted_class: str
    top_class: str
    probabilities: dict[str, float]
    class_order: list[str]
    top_probability: float = Field(ge=0.0, le=1.0)
    research_only: Literal[True]
    clinical_approved: Literal[False]
    status: Literal["research_only_human_review_required"]
    disclaimer: str
    label_status: str

    @field_validator("top_probability")
    @classmethod
    def _finite_top_probability(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("top_probability must be finite")
        return value

    @model_validator(mode="after")
    def _validate_prediction_consistency(self) -> "FiveClassPredictionResponse":
        if not self.probabilities:
            raise ValueError("probabilities must not be empty")
        probabilities = list(self.probabilities.values())
        if any(not math.isfinite(value) or value < 0.0 or value > 1.0 for value in probabilities):
            raise ValueError("probabilities must be finite and within [0, 1]")
        if abs(sum(probabilities) - 1.0) > PROBABILITY_SUM_TOLERANCE:
            raise ValueError("probabilities must sum to 1")
        if self.label_status != EXPECTED_LABEL_STATUS or self.disclaimer != DISCLAIMER:
            raise ValueError("unexpected research notice")
        if self.class_order != DISPLAY_CLASS_ORDER or set(self.probabilities) != set(self.class_order):
            raise ValueError("probabilities keys must match class_order")
        if self.predicted_class != self.top_class:
            raise ValueError("predicted_class must equal top_class")
        if self.predicted_class not in self.probabilities:
            raise ValueError("predicted_class must be present in probabilities")
        if self.predicted_class != max(self.class_order, key=self.probabilities.__getitem__):
            raise ValueError("predicted_class must be the first maximum")
        if abs(max(probabilities) - self.top_probability) > 1e-6:
            raise ValueError("top_probability must equal the maximum probability")
        if self.research_only is not True or self.clinical_approved is not False:
            raise ValueError("five-class response must remain research-only")
        if self.status != "research_only_human_review_required":
            raise ValueError("unexpected five-class response status")
        return self


class FiveClassSkinInferenceService:
    def __init__(
        self,
        checkpoint_path: Path | str | None,
        expected_sha256: str = EXPECTED_CHECKPOINT_SHA256,
        architecture: str = EXPECTED_ARCHITECTURE,
    ) -> None:
        raw_checkpoint = "" if checkpoint_path is None else str(checkpoint_path).strip()
        self.checkpoint_path: Path | None = Path(raw_checkpoint) if raw_checkpoint else None
        self.expected_sha256 = expected_sha256
        self.architecture = architecture
        self.ready = False
        self.reason: str | None = None
        self.error_detail: str | None = None
        self.model: torch.nn.Module | None = None
        self.transform: Any | None = None
        self.classes: list[str] = []
        self.display_classes: list[str] = []
        self.checkpoint_sha256: str | None = None
        self.label_status: str | None = None

    def load(self) -> bool:
        self.ready = False
        self.reason = None
        self.error_detail = None
        self.model = None
        self.transform = None
        self.classes = []
        self.display_classes = []
        self.checkpoint_sha256 = None
        self.label_status = None

        if self.checkpoint_path is None:
            self._fail(
                "checkpoint_not_configured",
                "AI_FIVE_CLASS_SKIN_CHECKPOINT_PATH is not set",
            )
            return False
        if not self.checkpoint_path.is_file():
            self._fail(
                "checkpoint_not_found",
                f"Checkpoint not found: {self.checkpoint_path}",
            )
            return False
        try:
            actual_sha = _sha256_file(self.checkpoint_path)
            if actual_sha.lower() != self.expected_sha256.lower():
                self._fail(
                    "checkpoint_sha256_mismatch",
                    f"Checkpoint SHA-256 mismatch: expected {self.expected_sha256}, "
                    f"got {actual_sha}.",
                )
                return False
            # Keep the no-checkpoint preview usable in the minimal gateway CI environment.
            from proposal_five_class.data import build_validation_transform
            from proposal_five_class.safe_checkpoint import (
                load_five_class_model_from_checkpoint,
                safe_load_checkpoint_payload,
            )

            payload = safe_load_checkpoint_payload(self.checkpoint_path, map_location="cpu")
            model, spec = load_five_class_model_from_checkpoint(
                payload,
                architecture=self.architecture,
                require_complete_metadata=True,
            )
            if payload.get("label_status") != EXPECTED_LABEL_STATUS:
                raise ValueError(
                    f"Unsupported label_status: {payload.get('label_status')!r}"
                )
            if list(payload.get("class_names", [])) != list(CLASS_NAMES):
                raise ValueError("Checkpoint class_names do not match the frozen five-class order")
            model.to("cpu")
            model.eval()
            self.transform = build_validation_transform()
            self.model = model
            self.classes = list(CLASS_NAMES)
            self.display_classes = [CLASS_DISPLAY_NAMES[name] for name in CLASS_NAMES]
            self.checkpoint_sha256 = actual_sha
            self.label_status = EXPECTED_LABEL_STATUS
            self.ready = True
            self.reason = None
            self.error_detail = None
            return True
        except Exception as exc:
            self._fail(
                f"checkpoint_load_failed: {type(exc).__name__}",
                f"{type(exc).__name__}: {exc}",
            )
            return False

    def _fail(self, reason: str, detail: str) -> None:
        self.ready = False
        self.model = None
        self.transform = None
        self.classes = []
        self.display_classes = []
        self.checkpoint_sha256 = None
        self.label_status = None
        self.reason = reason
        self.error_detail = detail

    def readiness_status(self) -> dict[str, Any]:
        if self.ready:
            state = "ready"
            status = "ready"
        elif self.reason is None:
            state = "not_initialized"
            status = "not_ready"
        else:
            state = "failed"
            status = "not_ready"
        return {
            "status": status,
            "ready": self.ready,
            "state": state,
            "reason": self.reason,
            "architecture": self.architecture,
            "expected_checkpoint_sha256": self.expected_sha256,
            "checkpoint_sha256": self.checkpoint_sha256,
            "label_status": self.label_status,
            "classes": list(self.classes),
            "research_only": True,
            "clinical_approved": False,
        }

    def predict(self, pil_image: Image.Image) -> dict[str, Any]:
        if not self.ready or self.model is None or self.transform is None:
            raise FiveClassSkinInferenceError("Five-class model is not loaded")
        try:
            import torch

            rgb = ImageOps.exif_transpose(pil_image).convert("RGB")
            tensor = self.transform(rgb)
            if not isinstance(tensor, torch.Tensor):
                raise FiveClassSkinInferenceError("Preprocessing did not produce a tensor")
            if tuple(tensor.shape) != (3, 300, 300):
                raise FiveClassSkinInferenceError(
                    f"Unexpected preprocessed tensor shape {tuple(tensor.shape)}; expected (3, 300, 300)"
                )
            if tensor.dtype != torch.float32:
                raise FiveClassSkinInferenceError(
                    f"Unexpected preprocessed tensor dtype {tensor.dtype}; expected float32"
                )
            if not bool(torch.isfinite(tensor).all().item()):
                raise FiveClassSkinInferenceError("Preprocessed image contains non-finite values")
            image_tensor = tensor.unsqueeze(0)
            with torch.inference_mode():
                logits = self.model(image_tensor)
            if not isinstance(logits, torch.Tensor):
                raise FiveClassSkinInferenceError("Model returned a non-tensor logits output")
            if logits.ndim != 2 or tuple(logits.shape) != (1, len(self.classes)):
                raise FiveClassSkinInferenceError(
                    f"Unexpected logits shape {tuple(logits.shape)}; expected (1, {len(self.classes)})"
                )
            if logits.dtype != torch.float32:
                raise FiveClassSkinInferenceError(
                    f"Unexpected logits dtype {logits.dtype}; expected float32"
                )
            if not bool(torch.isfinite(logits).all().item()):
                raise FiveClassSkinInferenceError("Model logits contain non-finite values")
            probabilities = torch.softmax(logits.detach(), dim=1)[0]
            if not bool(torch.isfinite(probabilities).all().item()):
                raise FiveClassSkinInferenceError("Model probabilities contain non-finite values")
            values = [float(value) for value in probabilities.tolist()]
            if any(not math.isfinite(value) or value < 0.0 or value > 1.0 for value in values):
                raise FiveClassSkinInferenceError("Model probabilities are outside [0, 1]")
            if abs(sum(values) - 1.0) > PROBABILITY_SUM_TOLERANCE:
                raise FiveClassSkinInferenceError("Model probabilities must sum to 1")
            top_index = int(torch.argmax(probabilities).item())
            return {
                "predicted_class": self.display_classes[top_index],
                "top_class": self.display_classes[top_index],
                "probabilities": {
                    self.display_classes[index]: values[index]
                    for index in range(len(self.display_classes))
                },
                "class_order": list(self.display_classes),
                "top_probability": values[top_index],
                "research_only": True,
                "clinical_approved": False,
                "status": "research_only_human_review_required",
                "disclaimer": DISCLAIMER,
                "label_status": self.label_status or EXPECTED_LABEL_STATUS,
            }
        except FiveClassSkinInferenceError:
            raise
        except Exception as exc:
            raise FiveClassSkinInferenceError(
                f"Five-class inference failed: {type(exc).__name__}: {exc}"
            ) from exc
