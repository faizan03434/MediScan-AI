import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parents[1]
RESEARCH_DIR = ROOT / "models" / "research"
SUPPORTED_VERSIONS = ("4class", "6class")
SUPPORTED_MODES = ("auto", "single_convnext", "ensemble")
MODEL_VERSIONS = {
    "4class": "skin-4class-v0.4-champion",
    "6class": "skin-6class-v0.3-champion",
}
MEMBER_BLUEPRINTS = {
    "skin-4class-convnext-small-384": {
        "name": "convnext_small_384",
        "arch": "convnext_small.fb_in22k_ft_in1k_384",
        "img_size": 384,
    },
    "skin-4class-dinov2-280": {
        "name": "dinov2_280",
        "arch": "vit_base_patch14_dinov2.lvd142m",
        "img_size": 280,
    },
    "skindisnet-v4-v2-goldilocks": {
        "name": "convnext_tiny_288",
        "arch": "convnext_tiny",
        "img_size": 288,
    },
}
MISSING_TOKENS = {"na", "n/a", "none", "null", "unknown", "-"}
METADATA_FIELDS = ("age", "sex", "lesion_location")
MIN_TEMPERATURE = 0.05
MAX_TEMPERATURE = 20.0
PROBABILITY_SUM_TOLERANCE = 1e-4
AGE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)\s*(month|months|mo|m|day|days|d|year|years|yr|yrs|y)?$", re.IGNORECASE)
RESEARCH_DISCLAIMER = (
    "Research triage preview only — clinical_approved=false. "
    "Not a clinical diagnosis; consult a licensed dermatologist."
)


class SkinInferenceError(RuntimeError):
    pass


class InferenceValidationError(SkinInferenceError):
    pass


class MetadataValidationError(ValueError):
    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


class _ArtifactIntegrityError(ValueError):
    pass


class MetadataReport(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    has_metadata: bool
    provided_fields: list[str]
    missing_fields: list[str]
    imputed_fields: list[str]


class SkinTriageResponse(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, protected_namespaces=())

    predicted_class: str
    calibrated_probabilities: dict[str, float]
    confidence: float = Field(ge=0.0, le=1.0)
    abstained: bool
    abstain_threshold: float = Field(ge=0.0, le=1.0)
    triage_status: Literal["research_triage_candidate", "uncertain_refer_to_clinician"]
    taxonomy: str
    model_version: str
    model_mode: str
    requested_mode: str
    clinical_approved: Literal[False]
    disclaimer: str
    has_metadata: bool
    metadata: MetadataReport
    integrity_status: str

    @field_validator("confidence", "abstain_threshold")
    @classmethod
    def _finite_number(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("value must be finite")
        return value

    @model_validator(mode="after")
    def _validate_prediction_consistency(self) -> "SkinTriageResponse":
        if not self.calibrated_probabilities:
            raise ValueError("calibrated_probabilities must not be empty")
        probabilities = list(self.calibrated_probabilities.values())
        if any(not math.isfinite(value) or value < 0.0 or value > 1.0 for value in probabilities):
            raise ValueError("probabilities must be finite and within [0, 1]")
        if abs(sum(probabilities) - 1.0) > PROBABILITY_SUM_TOLERANCE:
            raise ValueError("probabilities must sum to 1")
        if self.predicted_class not in self.calibrated_probabilities:
            raise ValueError("predicted_class must be present in calibrated_probabilities")
        if abs(max(probabilities) - self.confidence) > 1e-5:
            raise ValueError("confidence must match the maximum probability")
        if self.abstained != (self.confidence < self.abstain_threshold):
            raise ValueError("abstention flag is inconsistent with threshold")
        expected_status = "uncertain_refer_to_clinician" if self.abstained else "research_triage_candidate"
        if self.triage_status != expected_status:
            raise ValueError("triage_status is inconsistent with abstention")
        return self


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or isinstance(value, str):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _bounded_float(value: Any, name: str, lower: float, upper: float) -> float:
    number = _finite_float(value, name)
    if number < lower or number > upper:
        raise ValueError(f"{name} must be within [{lower}, {upper}]")
    return number


def _validate_temperature(value: Any, name: str) -> float:
    return _bounded_float(value, name, MIN_TEMPERATURE, MAX_TEMPERATURE)


def _validate_probability(value: Any, name: str) -> float:
    return _bounded_float(value, name, 0.0, 1.0)


def _validate_weight(value: Any, name: str) -> float:
    number = _finite_float(value, name)
    if number <= 0.0:
        raise ValueError(f"{name} must be strictly positive")
    return number


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _log_prior_array(value: Any, num_classes: int, name: str) -> np.ndarray:
    try:
        if hasattr(value, "detach"):
            array = value.detach().cpu().numpy()
        else:
            array = np.asarray(value, dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a numeric vector") from exc
    if array.ndim != 1 or array.shape[0] != num_classes:
        raise ValueError(f"{name} must have shape ({num_classes},)")
    array = array.astype(np.float64, copy=False)
    if not np.all(np.isfinite(array)):
        raise ValueError(f"{name} must contain only finite values")
    if np.any(array > 0.0):
        raise ValueError(f"{name} values must be <= 0")
    return array


def _validate_log_prior(value: Any, num_classes: int, name: str) -> None:
    _log_prior_array(value, num_classes, name)


def _is_missing_metadata(raw_value: Any) -> bool:
    if raw_value is None:
        return True
    if isinstance(raw_value, str):
        text = raw_value.strip()
        return not text or text.lower() in MISSING_TOKENS
    return False


def _parse_age_years(raw_value: Any) -> float:
    if raw_value is None:
        return float("nan")
    if isinstance(raw_value, bool):
        raise MetadataValidationError("age must be a number or supported age string", "age")
    if isinstance(raw_value, (int, float)):
        try:
            val = _finite_float(raw_value, "age")
        except ValueError as exc:
            raise MetadataValidationError("age must be finite", "age") from exc
        if val < 0.0 or val > 130.0:
            raise MetadataValidationError("age must be within 0 to 130 years", "age")
        return val
    if not isinstance(raw_value, str):
        raise MetadataValidationError("age must be a number or supported age string", "age")
    text = raw_value.strip()
    if not text or text.lower() in MISSING_TOKENS:
        return float("nan")
    try:
        val = float(text)
    except ValueError:
        match = AGE_PATTERN.match(text)
        if not match:
            raise MetadataValidationError(
                "age must be numeric years or include a supported unit (days, months, years)",
                "age",
            )
        val = float(match.group(1))
        unit = (match.group(2) or "y").lower()
        if unit.startswith("m"):
            val /= 12.0
        elif unit.startswith("d"):
            val /= 365.25
    if not math.isfinite(val) or val < 0.0 or val > 130.0:
        raise MetadataValidationError("age must be within 0 to 130 years", "age")
    return val


def validate_preprocessor_spec(preprocessor: Any, expected_meta_dim: int | None = None) -> dict:
    if not isinstance(preprocessor, dict):
        raise ValueError("metadata preprocessor must be a JSON object")
    meta_dim = _positive_int(preprocessor.get("meta_dim"), "preprocessor.meta_dim")
    if expected_meta_dim is not None and meta_dim != expected_meta_dim:
        raise ValueError(
            f"preprocessor meta_dim {meta_dim} does not match checkpoint meta_dim {expected_meta_dim}"
        )
    _bounded_float(preprocessor.get("age_median"), "preprocessor.age_median", 0.0, 130.0)
    _finite_float(preprocessor.get("age_mean"), "preprocessor.age_mean")
    age_scale = _finite_float(preprocessor.get("age_scale"), "preprocessor.age_scale")
    if age_scale <= 0.0:
        raise ValueError("preprocessor.age_scale must be strictly positive")
    for key in ("sex_categories", "leision_location_categories"):
        categories = preprocessor.get(key)
        if not isinstance(categories, list) or not categories:
            raise ValueError(f"preprocessor.{key} must be a non-empty list")
        seen: set[str] = set()
        for category in categories:
            if not isinstance(category, str) or not category.strip():
                raise ValueError(f"preprocessor.{key} entries must be non-empty strings")
            normalized = " ".join(category.strip().split()).casefold()
            if normalized in seen:
                raise ValueError(f"preprocessor.{key} contains duplicate categories")
            seen.add(normalized)
    expected_dim = 1 + len(preprocessor["sex_categories"]) + len(preprocessor["leision_location_categories"])
    if meta_dim != expected_dim:
        raise ValueError(
            f"preprocessor meta_dim {meta_dim} does not match metadata schema width {expected_dim}"
        )
    if "feature_names" in preprocessor:
        feature_names = preprocessor["feature_names"]
        expected_feature_names = (
            ["age_standardized"]
            + [f"sex={category}" for category in preprocessor["sex_categories"]]
            + [
                f"leision_location={category}"
                for category in preprocessor["leision_location_categories"]
            ]
        )
        if feature_names != expected_feature_names:
            raise ValueError("preprocessor.feature_names does not match the metadata schema")
    if "missing_token" in preprocessor and not isinstance(preprocessor["missing_token"], str):
        raise ValueError("preprocessor.missing_token must be a string")
    return preprocessor


def _normalize_category(
    raw_value: Any,
    field: str,
    categories: list[str],
) -> tuple[str | None, int | None]:
    if _is_missing_metadata(raw_value):
        return None, None
    if not isinstance(raw_value, str):
        raise MetadataValidationError(f"{field} must be a string category", field)
    normalized = " ".join(raw_value.strip().split()).casefold()
    for idx, category in enumerate(categories):
        if " ".join(category.strip().split()).casefold() == normalized:
            return category, idx
    raise MetadataValidationError(
        f"Unknown {field} category. Allowed categories: {', '.join(categories)}",
        field,
    )


def encode_patient_metadata_details(
    preprocessor: dict,
    age: Any = None,
    sex: str | None = None,
    lesion_location: str | None = None,
) -> dict:
    validate_preprocessor_spec(preprocessor)
    meta_dim = int(preprocessor["meta_dim"])
    provided_fields: list[str] = []
    missing_fields: list[str] = []

    age_missing = _is_missing_metadata(age)
    sex_missing = _is_missing_metadata(sex)
    location_missing = _is_missing_metadata(lesion_location)
    for field, is_missing in (
        ("age", age_missing),
        ("sex", sex_missing),
        ("lesion_location", location_missing),
    ):
        if is_missing:
            missing_fields.append(field)
        else:
            provided_fields.append(field)

    has_metadata = bool(provided_fields)
    if not has_metadata:
        return {
            "vector": np.zeros((1, meta_dim), dtype=np.float32),
            "has_metadata": False,
            "provided_fields": [],
            "missing_fields": list(METADATA_FIELDS),
            "imputed_fields": [],
        }

    age_val = float(preprocessor["age_median"]) if age_missing else _parse_age_years(age)
    age_mean = float(preprocessor["age_mean"])
    age_scale = float(preprocessor["age_scale"])
    age_std = (age_val - age_mean) / age_scale

    _, sex_idx = _normalize_category(sex, "sex", preprocessor["sex_categories"])
    _, location_idx = _normalize_category(
        lesion_location, "lesion_location", preprocessor["leision_location_categories"]
    )

    vec = [float(age_std)]
    sex_categories = preprocessor["sex_categories"]
    location_categories = preprocessor["leision_location_categories"]
    vec.extend(1.0 if sex_idx == idx else 0.0 for idx in range(len(sex_categories)))
    vec.extend(1.0 if location_idx == idx else 0.0 for idx in range(len(location_categories)))
    arr = np.asarray(vec, dtype=np.float32)
    if arr.shape != (meta_dim,) or not np.all(np.isfinite(arr)):
        raise MetadataValidationError("Encoded metadata is malformed", "metadata")
    return {
        "vector": arr.reshape(1, meta_dim),
        "has_metadata": True,
        "provided_fields": provided_fields,
        "missing_fields": missing_fields,
        "imputed_fields": list(missing_fields),
    }


def encode_patient_metadata(
    preprocessor: dict,
    age: Any = None,
    sex: str | None = None,
    lesion_location: str | None = None,
) -> tuple[np.ndarray, bool]:
    details = encode_patient_metadata_details(
        preprocessor,
        age=age,
        sex=sex,
        lesion_location=lesion_location,
    )
    return details["vector"], details["has_metadata"]


@dataclass
class LoadedSkinMember:
    name: str
    arch: str
    img_size: int
    weight: float
    member_temperature: float
    model: Any
    transform: Any
    preprocessor: dict
    log_prior: Any
    selected_tau: float
    calibration_temperature: float
    abstain_threshold: float
    taxonomy: str
    classes: list[str]
    member_id: str | None = None


class SkinInferenceService:
    def __init__(
        self,
        models_root: Path | None = None,
        version: str | None = None,
        mode: str | None = None,
        manifest_path: Path | None = None,
    ) -> None:
        self.models_root = Path(models_root) if models_root is not None else RESEARCH_DIR
        raw_version = version if version is not None else (os.getenv("SKIN_MODEL_VERSION") or "4class")
        raw_mode = mode if mode is not None else (os.getenv("SKIN_MODEL_MODE") or "auto")
        self.version = str(raw_version).strip().lower()
        self.mode = str(raw_mode).strip().lower()
        self.requested_mode = self.mode
        self.manifest_path = (
            Path(manifest_path)
            if manifest_path is not None
            else self.models_root / "skin_research_manifest.json"
        )
        self.config_error: str | None = None
        self.ready: bool = False
        self.reason: str | None = "not_initialized"
        self.error_detail: str | None = None
        self.missing_files: list[str] = []
        self.taxonomy: str = self.version if self.version in SUPPORTED_VERSIONS else ""
        self.classes: list[str] = []
        self.model_version: str | None = MODEL_VERSIONS.get(self.version)
        self.members: list[LoadedSkinMember] = []
        self.selected_tau: float = 0.0
        self.calibration_temperature: float = 1.0
        self.abstain_threshold: float = 0.55
        self.log_prior: Any = None
        self.integrity_status: str = "not_checked"
        self.manifest_status: str = "not_checked"
        self.model_mode: str | None = None
        self._manifest_entry: dict | None = None
        self._check_configuration()

    def _check_configuration(self) -> bool:
        errors: list[str] = []
        if self.version not in SUPPORTED_VERSIONS:
            errors.append(
                f"Unsupported skin model version {self.version!r}; expected one of {list(SUPPORTED_VERSIONS)}"
            )
        if self.mode not in SUPPORTED_MODES:
            errors.append(
                f"Unsupported skin model mode {self.mode!r}; expected one of {list(SUPPORTED_MODES)}"
            )
        if not errors and self.version == "6class" and self.mode == "ensemble":
            errors.append("skin model mode 'ensemble' is not supported for version '6class'")
        if errors:
            self.config_error = "; ".join(errors)
            self.model_mode = None
            self.reason = "invalid_configuration"
            self.error_detail = self.config_error
            return False
        self.config_error = None
        if self.version == "4class":
            self.model_mode = "single_model" if self.mode == "single_convnext" else "ensemble"
        else:
            self.model_mode = "single_model"
        if self.reason == "invalid_configuration":
            self.reason = "not_initialized"
        self.error_detail = None
        return True

    def _effective_model_mode(self) -> str | None:
        if self.members:
            return "ensemble" if len(self.members) > 1 else "single_model"
        if self.model_mode is not None:
            return self.model_mode
        if self.version == "4class":
            return "single_model" if self.mode == "single_convnext" else "ensemble"
        if self.version == "6class" and self.mode in {"auto", "single_convnext"}:
            return "single_model"
        return None

    def _resolve_plan(self) -> tuple[list[dict], Path | None]:
        if self.config_error is not None:
            return [], None
        if self.version == "6class":
            return (
                [
                    {
                        "member_id": "skindisnet-v4-v2-goldilocks",
                        "name": "convnext_tiny_288",
                        "dir": self.models_root / "skindisnet-v4-v2-goldilocks",
                        "weight": 1.0,
                        "member_temperature": 1.0,
                    }
                ],
                None,
            )

        convnext_dir = self.models_root / "skin-4class-convnext-small-384"
        dinov2_dir = self.models_root / "skin-4class-dinov2-280"
        ensemble_card = self.models_root / "skin-4class-ensemble-65-35" / "ensemble_model_card.json"
        if self.model_mode == "single_model":
            return (
                [
                    {
                        "member_id": "skin-4class-convnext-small-384",
                        "name": "convnext_small_384",
                        "dir": convnext_dir,
                        "weight": 1.0,
                        "member_temperature": 1.0,
                    }
                ],
                None,
            )
        return (
            [
                {
                    "member_id": "skin-4class-convnext-small-384",
                    "name": "convnext_small_384",
                    "dir": convnext_dir,
                    "weight": 0.65,
                    "member_temperature": 1.0,
                },
                {
                    "member_id": "skin-4class-dinov2-280",
                    "name": "dinov2_280",
                    "dir": dinov2_dir,
                    "weight": 0.35,
                    "member_temperature": 1.0,
                },
            ],
            ensemble_card,
        )

    def _build_eval_transform(self, img_size: int, mean: tuple[float, ...], std: tuple[float, ...]):
        from torchvision import transforms

        eval_resize = int(round(img_size / 0.875))
        return transforms.Compose([
            transforms.Resize(eval_resize),
            transforms.CenterCrop(img_size),
            transforms.ToTensor(),
            transforms.Normalize(mean=mean, std=std),
        ])

    def _verify_file_record(self, path: Path, record: Any, label: str) -> None:
        if not isinstance(record, dict):
            raise _ArtifactIntegrityError(f"{label}: manifest artifact record is missing")
        expected_bytes = record.get("bytes")
        expected_sha = record.get("sha256")
        if isinstance(expected_bytes, bool) or not isinstance(expected_bytes, int) or expected_bytes < 0:
            raise _ArtifactIntegrityError(f"{label}: manifest byte size is invalid")
        if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected_sha):
            raise _ArtifactIntegrityError(f"{label}: manifest SHA-256 is invalid")
        if not path.is_file():
            raise _ArtifactIntegrityError(f"{label}: artifact file is missing")
        actual_bytes = path.stat().st_size
        if actual_bytes != expected_bytes:
            raise _ArtifactIntegrityError(
                f"{label}: byte size mismatch (expected {expected_bytes}, observed {actual_bytes})"
            )
        actual_sha = _sha256_file(path)
        if actual_sha.lower() != expected_sha.lower():
            raise _ArtifactIntegrityError(
                f"{label}: SHA-256 mismatch (expected {expected_sha.lower()}, observed {actual_sha})"
            )

    def _verify_manifest(
        self,
        manifest: Any,
        member_specs: list[dict],
        ensemble_card_path: Path | None,
    ) -> dict:
        if not isinstance(manifest, dict):
            raise _ArtifactIntegrityError("manifest root must be a JSON object")
        versions = manifest.get("versions")
        if not isinstance(versions, dict):
            raise _ArtifactIntegrityError("manifest versions table is missing")
        entry = versions.get(self.version)
        if not isinstance(entry, dict):
            raise _ArtifactIntegrityError(f"manifest has no entry for version {self.version!r}")
        expected_classes = list(self._taxonomy_classes())
        if entry.get("model_version") != MODEL_VERSIONS[self.version]:
            raise _ArtifactIntegrityError("manifest model_version does not match the selected version")
        if entry.get("taxonomy") != self.version:
            raise _ArtifactIntegrityError("manifest taxonomy does not match the selected version")
        if entry.get("classes") != expected_classes:
            raise _ArtifactIntegrityError("manifest classes do not match the selected taxonomy")
        members = entry.get("members")
        if not isinstance(members, dict):
            raise _ArtifactIntegrityError("manifest members table is missing")
        expected_ids = [spec["member_id"] for spec in member_specs]
        if not set(expected_ids).issubset(set(members)):
            raise _ArtifactIntegrityError("manifest member set does not contain the selected plan")
        if ensemble_card_path is not None and set(members) != set(expected_ids):
            raise _ArtifactIntegrityError("manifest member set does not match the selected plan")
        for spec in member_specs:
            member_id = spec["member_id"]
            member_entry = members.get(member_id)
            if not isinstance(member_entry, dict):
                raise _ArtifactIntegrityError(f"manifest member {member_id!r} is missing")
            blueprint = MEMBER_BLUEPRINTS[member_id]
            if member_entry.get("name") != blueprint["name"]:
                raise _ArtifactIntegrityError(f"manifest member {member_id!r} name mismatch")
            if member_entry.get("arch") != blueprint["arch"]:
                raise _ArtifactIntegrityError(f"manifest member {member_id!r} arch mismatch")
            if member_entry.get("img_size") != blueprint["img_size"]:
                raise _ArtifactIntegrityError(f"manifest member {member_id!r} img_size mismatch")
            try:
                _positive_int(member_entry.get("meta_dim"), "meta_dim")
                calibration = member_entry.get("calibration")
                if not isinstance(calibration, dict):
                    raise ValueError("calibration table missing")
                _validate_temperature(
                    calibration.get("calibration_temperature"),
                    "calibration.calibration_temperature",
                )
                _validate_probability(calibration.get("selected_tau"), "calibration.selected_tau")
                _validate_probability(
                    calibration.get("abstain_threshold"), "calibration.abstain_threshold"
                )
                _validate_log_prior(calibration.get("log_prior"), len(expected_classes), "calibration.log_prior")
            except ValueError as exc:
                raise _ArtifactIntegrityError(f"manifest member {member_id!r}: {exc}") from exc
            artifacts = member_entry.get("artifacts")
            if not isinstance(artifacts, dict):
                raise _ArtifactIntegrityError(f"manifest member {member_id!r} artifacts table is missing")
            member_dir = Path(spec["dir"])
            for filename in ("weights.pt", "metadata_preprocessor.json", "model_card.json"):
                if filename not in artifacts:
                    raise _ArtifactIntegrityError(
                        f"manifest member {member_id!r} missing artifact record for {filename}"
                    )
                self._verify_file_record(
                    member_dir / filename,
                    artifacts[filename],
                    f"{member_id}/{filename}",
                )
        if ensemble_card_path is not None:
            ensemble = entry.get("ensemble")
            if not isinstance(ensemble, dict):
                raise _ArtifactIntegrityError("manifest ensemble entry is missing")
            card_record = ensemble.get("ensemble_card")
            if not isinstance(card_record, dict):
                raise _ArtifactIntegrityError("manifest ensemble card record is missing")
            expected_rel = ensemble_card_path.relative_to(self.models_root).as_posix()
            if card_record.get("path") != expected_rel:
                raise _ArtifactIntegrityError("manifest ensemble card path mismatch")
            self._verify_file_record(ensemble_card_path, card_record, "ensemble_model_card.json")
            ensemble_members = ensemble.get("members")
            if not isinstance(ensemble_members, dict) or set(ensemble_members) != set(expected_ids):
                raise _ArtifactIntegrityError("manifest ensemble member bindings do not match the plan")
            for member_id in expected_ids:
                binding = ensemble_members.get(member_id)
                if not isinstance(binding, dict):
                    raise _ArtifactIntegrityError(f"manifest ensemble binding {member_id!r} is missing")
                try:
                    _validate_weight(binding.get("weight"), f"ensemble.{member_id}.weight")
                    _validate_temperature(
                        binding.get("member_temperature"),
                        f"ensemble.{member_id}.member_temperature",
                    )
                except ValueError as exc:
                    raise _ArtifactIntegrityError(str(exc)) from exc
            try:
                _validate_temperature(
                    ensemble.get("calibration_temperature"),
                    "ensemble.calibration_temperature",
                )
                _validate_probability(ensemble.get("selected_tau"), "ensemble.selected_tau")
                _validate_probability(ensemble.get("abstain_threshold"), "ensemble.abstain_threshold")
            except ValueError as exc:
                raise _ArtifactIntegrityError(str(exc)) from exc
        return entry

    def _taxonomy_classes(self) -> tuple[str, ...]:
        from training.skin_taxonomy import get_taxonomy_classes

        return get_taxonomy_classes(self.version)

    def _validate_member_card(
        self,
        card_path: Path,
        *,
        arch: str,
        img_size: int,
        meta_dim: int,
        classes: list[str],
        calibration_temperature: float,
        selected_tau: float,
        abstain_threshold: float,
    ) -> None:
        if not card_path.is_file():
            return
        try:
            card = json.loads(card_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"invalid model card: {type(exc).__name__}") from exc
        if not isinstance(card, dict):
            raise ValueError("model card must be a JSON object")
        if card.get("clinical_approved") is True:
            raise _ArtifactIntegrityError("model card must not claim clinical approval")
        if card.get("commercial_release_allowed") is True:
            raise _ArtifactIntegrityError("model card must not claim commercial release approval")
        card_taxonomy = card.get("taxonomy")
        if card_taxonomy is not None and str(card_taxonomy).strip().lower() != self.version:
            raise _ArtifactIntegrityError("model card taxonomy does not match checkpoint")
        if card.get("arch") != arch:
            raise _ArtifactIntegrityError("model card arch does not match checkpoint")
        if card.get("img_size") != img_size:
            raise _ArtifactIntegrityError("model card img_size does not match checkpoint")
        if card.get("classes") != classes:
            raise _ArtifactIntegrityError("model card classes do not match checkpoint")
        if card.get("meta_dim") != meta_dim:
            raise _ArtifactIntegrityError("model card meta_dim does not match checkpoint")
        if "calibration_temperature" in card:
            try:
                card_temp = _validate_temperature(
                    card["calibration_temperature"], "model_card.calibration_temperature"
                )
            except ValueError as exc:
                raise _ArtifactIntegrityError(str(exc)) from exc
            if not math.isclose(card_temp, calibration_temperature, rel_tol=1e-9, abs_tol=1e-9):
                raise _ArtifactIntegrityError("model card calibration_temperature mismatch")
        if "abstain_threshold" in card:
            try:
                card_threshold = _validate_probability(
                    card["abstain_threshold"], "model_card.abstain_threshold"
                )
            except ValueError as exc:
                raise _ArtifactIntegrityError(str(exc)) from exc
            if not math.isclose(card_threshold, abstain_threshold, rel_tol=1e-9, abs_tol=1e-9):
                raise _ArtifactIntegrityError("model card abstain_threshold mismatch")
        card_tau = None
        if isinstance(card.get("logit_adjustment"), dict):
            card_tau = card["logit_adjustment"].get("selected_tau")
        if card_tau is None and "selected_tau" in card:
            card_tau = card.get("selected_tau")
        if card_tau is not None:
            try:
                parsed_tau = _validate_probability(card_tau, "model_card.selected_tau")
            except ValueError as exc:
                raise _ArtifactIntegrityError(str(exc)) from exc
            if not math.isclose(parsed_tau, selected_tau, rel_tol=1e-9, abs_tol=1e-9):
                raise _ArtifactIntegrityError("model card selected_tau mismatch")

    def _card_member_id(self, item: dict, expected_ids: set[str]) -> str:
        raw_id = item.get("member_id") or item.get("id")
        if raw_id is None and item.get("model_dir"):
            raw_id = Path(str(item["model_dir"])).name
        if raw_id is None and item.get("name"):
            name = str(item["name"])
            if name in expected_ids:
                raw_id = name
        if not isinstance(raw_id, str) or raw_id not in expected_ids:
            raise _ArtifactIntegrityError(f"ensemble card references unknown member {raw_id!r}")
        return raw_id

    def _parse_ensemble_card(
        self,
        card: Any,
        member_specs: list[dict],
        manifest_entry: dict | None,
    ) -> dict:
        if not isinstance(card, dict):
            raise _ArtifactIntegrityError("ensemble model card must be a JSON object")
        if card.get("clinical_approved") is True:
            raise _ArtifactIntegrityError("ensemble card must not claim clinical approval")
        if card.get("commercial_release_allowed") is True:
            raise _ArtifactIntegrityError("ensemble card must not claim commercial release approval")
        expected_classes = list(self._taxonomy_classes())
        if card.get("taxonomy") != self.version:
            raise _ArtifactIntegrityError("ensemble card taxonomy mismatch")
        if card.get("classes") != expected_classes:
            raise _ArtifactIntegrityError("ensemble card classes mismatch")
        expected_ids = [spec["member_id"] for spec in member_specs]
        expected_id_set = set(expected_ids)
        raw_members = card.get("members")
        if not isinstance(raw_members, list) or not raw_members:
            raise _ArtifactIntegrityError("ensemble card members list is missing")
        bindings: dict[str, dict] = {}
        for item in raw_members:
            if not isinstance(item, dict):
                raise _ArtifactIntegrityError("ensemble card member entry must be an object")
            member_id = self._card_member_id(item, expected_id_set)
            if member_id in bindings:
                raise _ArtifactIntegrityError(f"ensemble card contains duplicate member {member_id!r}")
            blueprint = MEMBER_BLUEPRINTS[member_id]
            if item.get("arch") != blueprint["arch"]:
                raise _ArtifactIntegrityError(f"ensemble card arch mismatch for member {member_id!r}")
            try:
                weight = _validate_weight(item.get("weight"), f"ensemble.{member_id}.weight")
                temperature = _validate_temperature(
                    item.get("member_temperature"),
                    f"ensemble.{member_id}.member_temperature",
                )
            except ValueError as exc:
                raise _ArtifactIntegrityError(str(exc)) from exc
            bindings[member_id] = {
                "weight": weight,
                "member_temperature": temperature,
            }
        if set(bindings) != expected_id_set:
            raise _ArtifactIntegrityError("ensemble card member set does not match the selected plan")
        logit_adjustment = card.get("logit_adjustment")
        calibration = card.get("calibration")
        abstention = card.get("selective_abstention")
        if not isinstance(logit_adjustment, dict) or not isinstance(calibration, dict) or not isinstance(abstention, dict):
            raise _ArtifactIntegrityError("ensemble card calibration sections are incomplete")
        try:
            selected_tau = _validate_probability(
                logit_adjustment.get("selected_tau"), "ensemble.selected_tau"
            )
            calibration_temperature = _validate_temperature(
                calibration.get("calibration_temperature"),
                "ensemble.calibration_temperature",
            )
            abstain_threshold = _validate_probability(
                abstention.get("threshold"), "ensemble.abstain_threshold"
            )
        except ValueError as exc:
            raise _ArtifactIntegrityError(str(exc)) from exc
        if manifest_entry is not None:
            manifest_ensemble = manifest_entry.get("ensemble")
            if not isinstance(manifest_ensemble, dict):
                raise _ArtifactIntegrityError("manifest ensemble entry is missing")
            manifest_members = manifest_ensemble.get("members")
            if not isinstance(manifest_members, dict) or set(manifest_members) != expected_id_set:
                raise _ArtifactIntegrityError("manifest ensemble member bindings mismatch")
            for member_id in expected_ids:
                binding = bindings[member_id]
                manifest_binding = manifest_members.get(member_id)
                if not isinstance(manifest_binding, dict):
                    raise _ArtifactIntegrityError(f"manifest binding missing for {member_id!r}")
                try:
                    m_weight = _validate_weight(
                        manifest_binding.get("weight"), f"manifest.ensemble.{member_id}.weight"
                    )
                    m_temp = _validate_temperature(
                        manifest_binding.get("member_temperature"),
                        f"manifest.ensemble.{member_id}.member_temperature",
                    )
                except ValueError as exc:
                    raise _ArtifactIntegrityError(str(exc)) from exc
                if not math.isclose(binding["weight"], m_weight, rel_tol=1e-9, abs_tol=1e-9):
                    raise _ArtifactIntegrityError(f"ensemble weight mismatch for {member_id!r}")
                if not math.isclose(
                    binding["member_temperature"], m_temp, rel_tol=1e-9, abs_tol=1e-9
                ):
                    raise _ArtifactIntegrityError(f"ensemble member temperature mismatch for {member_id!r}")
            try:
                manifest_tau = _validate_probability(
                    manifest_ensemble.get("selected_tau"), "manifest.ensemble.selected_tau"
                )
                manifest_cal_temp = _validate_temperature(
                    manifest_ensemble.get("calibration_temperature"),
                    "manifest.ensemble.calibration_temperature",
                )
                manifest_threshold = _validate_probability(
                    manifest_ensemble.get("abstain_threshold"),
                    "manifest.ensemble.abstain_threshold",
                )
            except ValueError as exc:
                raise _ArtifactIntegrityError(str(exc)) from exc
            if not math.isclose(selected_tau, manifest_tau, rel_tol=1e-9, abs_tol=1e-9):
                raise _ArtifactIntegrityError("ensemble selected_tau mismatch")
            if not math.isclose(
                calibration_temperature, manifest_cal_temp, rel_tol=1e-9, abs_tol=1e-9
            ):
                raise _ArtifactIntegrityError("ensemble calibration_temperature mismatch")
            if not math.isclose(abstain_threshold, manifest_threshold, rel_tol=1e-9, abs_tol=1e-9):
                raise _ArtifactIntegrityError("ensemble abstain_threshold mismatch")
        return {
            "members": bindings,
            "selected_tau": selected_tau,
            "calibration_temperature": calibration_temperature,
            "abstain_threshold": abstain_threshold,
        }

    def _load_member(
        self,
        spec: dict,
        weight: float,
        member_temp: float,
        manifest_member: dict | None = None,
    ) -> LoadedSkinMember:
        import timm
        import timm.data
        import torch
        from training.train_skin_v4_twostage import SkinMultimodalNet

        member_dir: Path = spec["dir"]
        member_id = spec["member_id"]
        weights_path = member_dir / "weights.pt"
        preproc_path = member_dir / "metadata_preprocessor.json"
        card_path = member_dir / "model_card.json"

        try:
            weight = _validate_weight(weight, "member.weight")
            member_temp = _validate_temperature(member_temp, "member.member_temperature")
        except ValueError as exc:
            raise InferenceValidationError(str(exc)) from exc

        bundle = torch.load(weights_path, map_location="cpu", weights_only=True)
        if not isinstance(bundle, dict):
            raise ValueError("checkpoint bundle must be a mapping")
        if "taxonomy" in bundle:
            taxonomy = str(bundle["taxonomy"]).strip().lower()
        elif self.version == "6class":
            taxonomy = "6class"
        else:
            raise ValueError("checkpoint missing required taxonomy")
        if taxonomy != self.version:
            raise ValueError(
                f"Checkpoint taxonomy {taxonomy!r} does not match configured version {self.version!r}"
            )
        expected_classes = list(self._taxonomy_classes())
        classes = [str(c) for c in bundle.get("classes", [])]
        if classes != expected_classes:
            raise ValueError(f"Checkpoint classes {classes} do not match taxonomy {taxonomy!r}")

        blueprint = MEMBER_BLUEPRINTS[member_id]
        arch = str(bundle.get("arch", ""))
        if arch != blueprint["arch"]:
            raise ValueError(
                f"Checkpoint arch {arch!r} does not match expected {blueprint['arch']!r}"
            )
        img_size = _positive_int(bundle.get("img_size"), "checkpoint.img_size")
        if img_size != blueprint["img_size"]:
            raise ValueError(
                f"Checkpoint img_size {img_size} does not match expected {blueprint['img_size']}"
            )
        meta_dim = _positive_int(bundle.get("meta_dim"), "checkpoint.meta_dim")
        preprocessor = json.loads(preproc_path.read_text(encoding="utf-8"))
        validate_preprocessor_spec(preprocessor, expected_meta_dim=meta_dim)

        try:
            selected_tau = _validate_probability(bundle.get("selected_tau", 0.0), "checkpoint.selected_tau")
            calibration_temperature = _validate_temperature(
                bundle.get("calibration_temperature", 1.0),
                "checkpoint.calibration_temperature",
            )
            abstain_threshold = _validate_probability(
                bundle.get("abstain_threshold", 0.55),
                "checkpoint.abstain_threshold",
            )
            _validate_log_prior(bundle.get("log_prior"), len(classes), "checkpoint.log_prior")
        except ValueError as exc:
            raise InferenceValidationError(str(exc)) from exc

        if manifest_member is not None:
            if manifest_member.get("meta_dim") != meta_dim:
                raise _ArtifactIntegrityError(f"manifest meta_dim mismatch for {member_id!r}")
            manifest_calibration = manifest_member.get("calibration")
            if not isinstance(manifest_calibration, dict):
                raise _ArtifactIntegrityError(f"manifest calibration missing for {member_id!r}")
            try:
                manifest_temp = _validate_temperature(
                    manifest_calibration.get("calibration_temperature"),
                    "manifest.calibration_temperature",
                )
                manifest_tau = _validate_probability(
                    manifest_calibration.get("selected_tau"), "manifest.selected_tau"
                )
                manifest_threshold = _validate_probability(
                    manifest_calibration.get("abstain_threshold"), "manifest.abstain_threshold"
                )
            except ValueError as exc:
                raise _ArtifactIntegrityError(str(exc)) from exc
            if not math.isclose(calibration_temperature, manifest_temp, rel_tol=1e-9, abs_tol=1e-9):
                raise _ArtifactIntegrityError(f"checkpoint calibration_temperature mismatch for {member_id!r}")
            if not math.isclose(selected_tau, manifest_tau, rel_tol=1e-9, abs_tol=1e-9):
                raise _ArtifactIntegrityError(f"checkpoint selected_tau mismatch for {member_id!r}")
            if not math.isclose(abstain_threshold, manifest_threshold, rel_tol=1e-9, abs_tol=1e-9):
                raise _ArtifactIntegrityError(f"checkpoint abstain_threshold mismatch for {member_id!r}")
            checkpoint_prior = _log_prior_array(bundle.get("log_prior"), len(classes), "checkpoint.log_prior")
            manifest_prior = _log_prior_array(
                manifest_calibration.get("log_prior"), len(classes), "manifest.log_prior"
            )
            if not np.allclose(checkpoint_prior, manifest_prior, rtol=1e-9, atol=1e-9):
                raise _ArtifactIntegrityError(f"checkpoint log_prior mismatch for {member_id!r}")

        self._validate_member_card(
            card_path,
            arch=arch,
            img_size=img_size,
            meta_dim=meta_dim,
            classes=classes,
            calibration_temperature=calibration_temperature,
            selected_tau=selected_tau,
            abstain_threshold=abstain_threshold,
        )

        state_dict = bundle.get("state_dict")
        if not isinstance(state_dict, dict) or not state_dict:
            raise ValueError("checkpoint state_dict is missing or empty")
        for key, tensor in state_dict.items():
            if not torch.is_tensor(tensor):
                raise ValueError(f"checkpoint state_dict entry {key!r} is not a tensor")
            if tensor.is_floating_point() and not bool(torch.isfinite(tensor).all().item()):
                raise ValueError(f"checkpoint state_dict entry {key!r} contains non-finite values")

        model = SkinMultimodalNet(
            arch=arch,
            meta_dim=meta_dim,
            num_classes=len(classes),
            pretrained=False,
            drop_path_rate=0.0,
            meta_dropout=0.0,
        )
        model.load_state_dict(state_dict, strict=True)
        model.eval()
        for parameter in model.parameters():
            parameter.requires_grad_(False)
            if parameter.is_floating_point() and not bool(torch.isfinite(parameter).all().item()):
                raise ValueError("model parameter contains non-finite values")

        data_cfg = timm.data.resolve_model_data_config(model.backbone)
        mean, std = tuple(data_cfg["mean"]), tuple(data_cfg["std"])
        transform = self._build_eval_transform(img_size, mean, std)

        log_prior = torch.as_tensor(bundle["log_prior"], dtype=torch.float32).clone()
        if log_prior.ndim != 1 or log_prior.shape[0] != len(classes):
            raise ValueError("checkpoint log_prior has incorrect shape")
        return LoadedSkinMember(
            name=spec["name"],
            arch=arch,
            img_size=img_size,
            weight=weight,
            member_temperature=member_temp,
            model=model,
            transform=transform,
            preprocessor=preprocessor,
            log_prior=log_prior,
            selected_tau=selected_tau,
            calibration_temperature=calibration_temperature,
            abstain_threshold=abstain_threshold,
            taxonomy=taxonomy,
            classes=classes,
            member_id=member_id,
        )

    def load(self) -> bool:
        self.ready = False
        self.members = []
        self.missing_files = []
        self.classes = []
        self.log_prior = None
        self.selected_tau = 0.0
        self.calibration_temperature = 1.0
        self.abstain_threshold = 0.55
        self.integrity_status = "not_checked"
        self.manifest_status = "not_checked"
        self.error_detail = None
        self._manifest_entry = None
        self.taxonomy = self.version if self.version in SUPPORTED_VERSIONS else ""
        self.model_version = MODEL_VERSIONS.get(self.version)
        self.reason = "not_initialized"
        if not self._check_configuration():
            return False

        try:
            import timm
            import torch
            _ = (timm.create_model, torch.load)
        except Exception as exc:
            self.reason = f"ml_runtime_unavailable: {type(exc).__name__}"
            self.error_detail = str(exc)
            return False

        member_specs, ensemble_card_path = self._resolve_plan()
        manifest_exists = self.manifest_path.is_file()
        for spec in member_specs:
            member_dir = spec["dir"]
            weights_path = member_dir / "weights.pt"
            preproc_path = member_dir / "metadata_preprocessor.json"
            if not weights_path.is_file():
                self.missing_files.append(str(weights_path))
            if not preproc_path.is_file():
                self.missing_files.append(str(preproc_path))
            if manifest_exists:
                card_path = member_dir / "model_card.json"
                if not card_path.is_file():
                    self.missing_files.append(str(card_path))
        if ensemble_card_path is not None and not ensemble_card_path.is_file():
            self.missing_files.append(str(ensemble_card_path))
        if self.missing_files:
            self.reason = "weights_not_downloaded"
            return False

        manifest_entry: dict | None = None
        if manifest_exists:
            try:
                manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self.integrity_status = "mismatch"
                self.manifest_status = "mismatch"
                self.reason = "invalid_manifest"
                self.error_detail = f"{type(exc).__name__}: {exc}"
                return False
            try:
                manifest_entry = self._verify_manifest(
                    manifest, member_specs, ensemble_card_path
                )
            except _ArtifactIntegrityError as exc:
                self.integrity_status = "mismatch"
                self.manifest_status = "mismatch"
                self.reason = "artifact_integrity_mismatch"
                self.error_detail = str(exc)
                return False
            self.integrity_status = "verified"
            self.manifest_status = "verified"
            self._manifest_entry = manifest_entry
        else:
            self.integrity_status = "unverified"
            self.manifest_status = "unverified"

        ensemble_card = None
        if ensemble_card_path is not None:
            try:
                ensemble_card = json.loads(ensemble_card_path.read_text(encoding="utf-8"))
            except Exception as exc:
                self.reason = f"invalid_ensemble_card: {type(exc).__name__}"
                self.error_detail = str(exc)
                return False

        try:
            ensemble_binding = None
            if ensemble_card_path is not None:
                ensemble_binding = self._parse_ensemble_card(
                    ensemble_card, member_specs, manifest_entry
                )

            loaded: list[LoadedSkinMember] = []
            for spec in member_specs:
                member_id = spec["member_id"]
                weight = float(spec["weight"])
                member_temp = float(spec["member_temperature"])
                if ensemble_binding is not None:
                    weight = ensemble_binding["members"][member_id]["weight"]
                    member_temp = ensemble_binding["members"][member_id]["member_temperature"]
                manifest_member = None
                if manifest_entry is not None:
                    manifest_member = manifest_entry["members"][member_id]
                loaded.append(
                    self._load_member(
                        spec,
                        weight=weight,
                        member_temp=member_temp,
                        manifest_member=manifest_member,
                    )
                )

            ref = loaded[0]
            for other in loaded[1:]:
                if other.taxonomy != ref.taxonomy or other.classes != ref.classes:
                    raise ValueError("Ensemble members have mismatched taxonomy or classes")
                if not bool(torch.allclose(other.log_prior, ref.log_prior)):
                    raise ValueError("Ensemble members have mismatched log priors")

            if ensemble_binding is not None:
                selected_tau = ensemble_binding["selected_tau"]
                calibration_temperature = ensemble_binding["calibration_temperature"]
                abstain_threshold = ensemble_binding["abstain_threshold"]
            else:
                selected_tau = ref.selected_tau
                calibration_temperature = ref.calibration_temperature
                abstain_threshold = ref.abstain_threshold

            self.members = loaded
            self.taxonomy = ref.taxonomy
            self.classes = list(ref.classes)
            self.log_prior = ref.log_prior
            self.selected_tau = selected_tau
            self.calibration_temperature = calibration_temperature
            self.abstain_threshold = abstain_threshold
            if manifest_entry is not None:
                self.model_version = str(manifest_entry["model_version"])
            else:
                self.model_version = MODEL_VERSIONS[self.version]
            self.ready = True
            self.reason = None
            self.error_detail = None
            self._validate_runtime_state()
            return True
        except Exception as exc:
            self.members = []
            self.log_prior = None
            self.ready = False
            self.model_version = MODEL_VERSIONS.get(self.version)
            if isinstance(exc, _ArtifactIntegrityError):
                self.integrity_status = "mismatch"
                self.manifest_status = "mismatch"
                self.reason = "artifact_integrity_mismatch"
            else:
                self.reason = f"load_failed: {type(exc).__name__}: {exc}"
            self.error_detail = str(exc)
            return False

    def _state_name(self) -> str:
        if self.ready:
            return "ready"
        if self.reason == "not_initialized":
            return "not_loaded"
        if self.reason == "weights_not_downloaded":
            return "incomplete"
        return "failed"

    def _safe_number(self, value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    def readiness_status(self) -> dict:
        effective_mode = self._effective_model_mode()
        model_version = self.model_version
        member_details = []
        for member in self.members:
            member_details.append(
                {
                    "member_id": member.member_id,
                    "name": member.name,
                    "arch": member.arch,
                    "img_size": member.img_size,
                    "weight": self._safe_number(member.weight),
                    "member_temperature": self._safe_number(member.member_temperature),
                    "taxonomy": member.taxonomy,
                }
            )
        return {
            "status": "ready" if self.ready else "not_ready",
            "state": self._state_name(),
            "ready": self.ready,
            "clinical_approved": False,
            "version": self.version,
            "model_version": model_version,
            "model_mode": effective_mode,
            "requested_mode": self.mode,
            "integrity_status": self.integrity_status,
            "manifest_status": self.manifest_status,
            "manifest_path": str(self.manifest_path),
            "taxonomy": self.taxonomy,
            "classes": self.classes,
            "abstain_threshold": self._safe_number(self.abstain_threshold),
            "selected_tau": self._safe_number(self.selected_tau),
            "loaded_members": [member.arch for member in self.members],
            "member_details": member_details,
            "missing_files": self.missing_files,
            "reason": self.reason,
            "error_detail": self.error_detail,
        }

    def _validate_runtime_state(self) -> None:
        if not self.ready or not self.members:
            raise InferenceValidationError(f"Skin inference service is not ready: {self.reason}")
        try:
            expected_classes = list(self._taxonomy_classes())
            if self.taxonomy != self.version or list(self.classes) != expected_classes:
                raise ValueError("service taxonomy/classes do not match the configured version")
            _validate_probability(self.selected_tau, "selected_tau")
            _validate_temperature(self.calibration_temperature, "calibration_temperature")
            _validate_probability(self.abstain_threshold, "abstain_threshold")
            _validate_log_prior(self.log_prior, len(self.classes), "log_prior")
            total_weight = 0.0
            for member in self.members:
                if member.taxonomy != self.taxonomy or list(member.classes) != list(self.classes):
                    raise ValueError(f"member {member.name!r} taxonomy/classes mismatch")
                _validate_weight(member.weight, f"member {member.name!r} weight")
                _validate_temperature(
                    member.member_temperature, f"member {member.name!r} member_temperature"
                )
                _validate_log_prior(
                    member.log_prior, len(self.classes), f"member {member.name!r} log_prior"
                )
                total_weight += float(member.weight)
            if not math.isfinite(total_weight) or total_weight <= 0.0:
                raise ValueError("total ensemble weight must be strictly positive")
        except ValueError as exc:
            raise InferenceValidationError(str(exc)) from exc

    def predict(
        self,
        pil_image: Image.Image,
        age: Any = None,
        sex: str | None = None,
        lesion_location: str | None = None,
    ) -> dict:
        self._validate_runtime_state()

        import torch
        import torch.nn.functional as F

        rgb = ImageOps.exif_transpose(pil_image).convert("RGB")
        member_weights = [float(member.weight) for member in self.members]
        total_weight = sum(member_weights)
        combined_logits = None
        metadata_report: dict | None = None

        with torch.inference_mode():
            for member, member_weight in zip(self.members, member_weights):
                meta_details = encode_patient_metadata_details(
                    member.preprocessor,
                    age=age,
                    sex=sex,
                    lesion_location=lesion_location,
                )
                if metadata_report is None:
                    metadata_report = {
                        "has_metadata": meta_details["has_metadata"],
                        "provided_fields": list(meta_details["provided_fields"]),
                        "missing_fields": list(meta_details["missing_fields"]),
                        "imputed_fields": list(meta_details["imputed_fields"]),
                    }
                meta_np = meta_details["vector"]
                if meta_np.shape != (1, int(member.preprocessor["meta_dim"])):
                    raise InferenceValidationError("encoded metadata shape mismatch")
                if not np.all(np.isfinite(meta_np)):
                    raise InferenceValidationError("encoded metadata contains non-finite values")
                img_tensor = member.transform(rgb).unsqueeze(0)
                if not bool(torch.isfinite(img_tensor).all().item()):
                    raise InferenceValidationError("transformed image contains non-finite values")
                meta_tensor = torch.from_numpy(meta_np)
                has_meta_tensor = torch.tensor(
                    [bool(meta_details["has_metadata"])], dtype=torch.bool
                )

                raw_orig = member.model(img_tensor, meta_tensor, has_meta_tensor)
                raw_flip = member.model(img_tensor.flip(-1), meta_tensor, has_meta_tensor)
                for label, raw_logits in (("original", raw_orig), ("flipped", raw_flip)):
                    if not isinstance(raw_logits, torch.Tensor):
                        raise InferenceValidationError(f"model returned non-tensor {label} logits")
                    if raw_logits.ndim != 2 or raw_logits.shape[0] != img_tensor.shape[0]:
                        raise InferenceValidationError(f"model returned invalid {label} logits shape")
                    if raw_logits.shape[1] != len(self.classes):
                        raise InferenceValidationError(f"model returned invalid {label} class dimension")
                    if not bool(torch.isfinite(raw_logits).all().item()):
                        raise InferenceValidationError(f"model returned non-finite {label} logits")
                logits_orig = raw_orig.float()
                logits_flip = raw_flip.float()
                if not bool(torch.isfinite(logits_orig).all().item()) or not bool(torch.isfinite(logits_flip).all().item()):
                    raise InferenceValidationError("model returned non-finite floating-point logits")
                logits_tta = 0.5 * (logits_orig + logits_flip)
                if not bool(torch.isfinite(logits_tta).all().item()):
                    raise InferenceValidationError("model returned non-finite TTA logits")

                norm_logits = logits_tta / float(member.member_temperature)
                if not bool(torch.isfinite(norm_logits).all().item()):
                    raise InferenceValidationError("normalized logits are non-finite")
                weighted = (member_weight / total_weight) * norm_logits
                combined_logits = weighted if combined_logits is None else (combined_logits + weighted)

            if combined_logits is None:
                raise InferenceValidationError("no ensemble logits were produced")
            if not bool(torch.isfinite(combined_logits).all().item()):
                raise InferenceValidationError("combined logits are non-finite")
            prior = torch.as_tensor(self.log_prior, dtype=torch.float32).reshape(1, -1)
            if prior.shape[1] != len(self.classes):
                raise InferenceValidationError("log prior shape mismatch")
            adjusted_logits = combined_logits - float(self.selected_tau) * prior
            divided = adjusted_logits / float(self.calibration_temperature)
            if not bool(torch.isfinite(divided).all().item()):
                raise InferenceValidationError("calibrated logits are non-finite")
            probs = F.softmax(divided, dim=1)[0]
            if probs.ndim != 1 or probs.shape[0] != len(self.classes):
                raise InferenceValidationError("softmax output shape mismatch")
            if not bool(torch.isfinite(probs).all().item()):
                raise InferenceValidationError("softmax output is non-finite")

        probs_list = [float(probability) for probability in probs.tolist()]
        if any(not math.isfinite(value) or value < 0.0 or value > 1.0 for value in probs_list):
            raise InferenceValidationError("probabilities are outside [0, 1]")
        probability_sum = sum(probs_list)
        if abs(probability_sum - 1.0) > PROBABILITY_SUM_TOLERANCE:
            raise InferenceValidationError("probabilities do not sum to 1")
        top_idx = int(np.argmax(probs_list))
        confidence = float(probs_list[top_idx])
        if not math.isfinite(confidence) or confidence < 0.0 or confidence > 1.0:
            raise InferenceValidationError("confidence is invalid")
        rounded_confidence = round(confidence, 6)
        abstained = rounded_confidence < float(self.abstain_threshold)
        triage_status = (
            "uncertain_refer_to_clinician" if abstained else "research_triage_candidate"
        )
        if metadata_report is None:
            metadata_report = {
                "has_metadata": False,
                "provided_fields": [],
                "missing_fields": list(METADATA_FIELDS),
                "imputed_fields": [],
            }

        return {
            "predicted_class": self.classes[top_idx],
            "calibrated_probabilities": {
                cls_name: round(probs_list[i], 6) for i, cls_name in enumerate(self.classes)
            },
            "confidence": rounded_confidence,
            "abstained": abstained,
            "abstain_threshold": float(self.abstain_threshold),
            "triage_status": triage_status,
            "taxonomy": self.taxonomy,
            "model_version": str(self.model_version),
            "model_mode": self._effective_model_mode() or "",
            "requested_mode": self.mode,
            "clinical_approved": False,
            "disclaimer": RESEARCH_DISCLAIMER,
            "has_metadata": bool(metadata_report["has_metadata"]),
            "metadata": metadata_report,
            "integrity_status": self.integrity_status,
        }
