import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parents[1]
RESEARCH_DIR = ROOT / "models" / "research"
AGE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)\s*(month|months|mo|m|day|days|d|year|years|yr|yrs|y)?$", re.IGNORECASE)
RESEARCH_DISCLAIMER = (
    "Research triage preview only — clinical_approved=false. "
    "Not a clinical diagnosis; consult a licensed dermatologist."
)


def _parse_age_years(raw_value: Any) -> float:
    if raw_value is None:
        return float("nan")
    if isinstance(raw_value, (int, float)):
        val = float(raw_value)
        return val if math.isfinite(val) and 0.0 <= val <= 130.0 else float("nan")
    text = str(raw_value).strip()
    if not text or text.lower() in {"na", "n/a", "none", "null", "unknown", "-"}:
        return float("nan")
    try:
        val = float(text)
        return val if math.isfinite(val) and 0.0 <= val <= 130.0 else float("nan")
    except ValueError:
        match = AGE_PATTERN.match(text)
        if not match:
            return float("nan")
        val = float(match.group(1))
        unit = (match.group(2) or "y").lower()
        if unit.startswith("m"):
            val /= 12.0
        elif unit.startswith("d"):
            val /= 365.25
        return val if math.isfinite(val) and 0.0 <= val <= 130.0 else float("nan")


def encode_patient_metadata(
    preprocessor: dict,
    age: Any = None,
    sex: str | None = None,
    lesion_location: str | None = None,
) -> tuple[np.ndarray, bool]:
    meta_dim = int(preprocessor["meta_dim"])
    if age is None and not (sex or "").strip() and not (lesion_location or "").strip():
        return np.zeros((1, meta_dim), dtype=np.float32), False

    age_val = _parse_age_years(age)
    if not math.isfinite(age_val):
        age_val = float(preprocessor["age_median"])
    age_mean = float(preprocessor["age_mean"])
    age_scale = float(preprocessor["age_scale"]) or 1.0
    age_std = (age_val - age_mean) / age_scale

    sex_norm = " ".join((sex or "").strip().split()).lower()
    loc_norm = " ".join((lesion_location or "").strip().split()).lower()

    vec = [float(age_std)]
    for cat in preprocessor.get("sex_categories", []):
        vec.append(1.0 if sex_norm and sex_norm == str(cat).strip().lower() else 0.0)
    for cat in preprocessor.get("leision_location_categories", []):
        vec.append(1.0 if loc_norm and loc_norm == str(cat).strip().lower() else 0.0)

    arr = np.asarray(vec, dtype=np.float32)
    if arr.shape[0] != meta_dim:
        padded = np.zeros((meta_dim,), dtype=np.float32)
        limit = min(meta_dim, arr.shape[0])
        padded[:limit] = arr[:limit]
        arr = padded
    return arr.reshape(1, meta_dim), True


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


class SkinInferenceService:
    def __init__(
        self,
        models_root: Path | None = None,
        version: str | None = None,
        mode: str | None = None,
    ) -> None:
        self.models_root = Path(models_root) if models_root is not None else RESEARCH_DIR
        self.version = (version or os.getenv("SKIN_MODEL_VERSION") or "4class").strip().lower()
        self.mode = (mode or os.getenv("SKIN_MODEL_MODE") or "ensemble").strip().lower()
        self.ready: bool = False
        self.reason: str | None = "not_initialized"
        self.missing_files: list[str] = []
        self.taxonomy: str = "4class" if self.version == "4class" else "6class"
        self.classes: list[str] = []
        self.model_version: str = (
            "skin-4class-v0.4-champion" if self.version == "4class" else "skin-6class-v0.3-champion"
        )
        self.members: list[LoadedSkinMember] = []
        self.selected_tau: float = 0.0
        self.calibration_temperature: float = 1.0
        self.abstain_threshold: float = 0.55
        self.log_prior: Any = None

    def _resolve_plan(self) -> tuple[list[dict], Path | None]:
        if self.version == "6class":
            self.model_version = "skin-6class-v0.3-champion"
            return (
                [
                    {
                        "name": "convnext_tiny_288",
                        "dir": self.models_root / "skindisnet-v4-v2-goldilocks",
                        "weight": 1.0,
                        "member_temperature": 1.0,
                    }
                ],
                None,
            )

        self.model_version = "skin-4class-v0.4-champion"
        convnext_dir = self.models_root / "skin-4class-convnext-small-384"
        dinov2_dir = self.models_root / "skin-4class-dinov2-280"
        ensemble_card = self.models_root / "skin-4class-ensemble-65-35" / "ensemble_model_card.json"

        if self.mode == "single_convnext":
            return (
                [
                    {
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
                    "name": "convnext_small_384",
                    "dir": convnext_dir,
                    "weight": 0.65,
                    "member_temperature": 1.0,
                },
                {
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

    def _load_member(self, spec: dict, weight: float, member_temp: float) -> LoadedSkinMember:
        import timm
        import timm.data
        import torch
        from training.skin_taxonomy import get_taxonomy_classes
        from training.train_skin_v4_twostage import SkinMultimodalNet

        member_dir: Path = spec["dir"]
        weights_path = member_dir / "weights.pt"
        preproc_path = member_dir / "metadata_preprocessor.json"

        bundle = torch.load(weights_path, map_location="cpu", weights_only=True)
        taxonomy = str(bundle.get("taxonomy", "6class"))
        expected_classes = list(get_taxonomy_classes(taxonomy))
        classes = [str(c) for c in bundle.get("classes", expected_classes)]
        if classes != expected_classes:
            raise ValueError(f"Checkpoint classes {classes} do not match taxonomy {taxonomy!r}")

        arch = str(bundle["arch"])
        img_size = int(bundle["img_size"])
        meta_dim = int(bundle["meta_dim"])
        preprocessor = json.loads(preproc_path.read_text(encoding="utf-8"))

        model = SkinMultimodalNet(
            arch=arch,
            meta_dim=meta_dim,
            num_classes=len(classes),
            pretrained=False,
            drop_path_rate=0.0,
            meta_dropout=0.0,
        )
        model.load_state_dict(bundle["state_dict"], strict=True)
        model.eval()
        for p in model.parameters():
            p.requires_grad_(False)

        data_cfg = timm.data.resolve_model_data_config(model.backbone)
        mean, std = tuple(data_cfg["mean"]), tuple(data_cfg["std"])
        transform = self._build_eval_transform(img_size, mean, std)

        log_prior = torch.tensor(bundle["log_prior"], dtype=torch.float32)
        return LoadedSkinMember(
            name=spec["name"],
            arch=arch,
            img_size=img_size,
            weight=float(weight),
            member_temperature=float(member_temp),
            model=model,
            transform=transform,
            preprocessor=preprocessor,
            log_prior=log_prior,
            selected_tau=float(bundle.get("selected_tau", 0.0)),
            calibration_temperature=float(bundle.get("calibration_temperature", 1.0)),
            abstain_threshold=float(bundle.get("abstain_threshold", 0.55)),
            taxonomy=taxonomy,
            classes=classes,
        )

    def load(self) -> bool:
        self.ready = False
        self.members = []
        self.missing_files = []

        try:
            import timm
            import torch
            _ = (timm.create_model, torch.load)
        except Exception as exc:
            self.reason = f"ml_runtime_unavailable: {type(exc).__name__}"
            return False

        member_specs, ensemble_card_path = self._resolve_plan()
        for spec in member_specs:
            weights_path = spec["dir"] / "weights.pt"
            preproc_path = spec["dir"] / "metadata_preprocessor.json"
            if not weights_path.is_file():
                self.missing_files.append(str(weights_path))
            if not preproc_path.is_file():
                self.missing_files.append(str(preproc_path))
        if ensemble_card_path is not None and not ensemble_card_path.is_file():
            self.missing_files.append(str(ensemble_card_path))

        if self.missing_files:
            self.reason = "weights_not_downloaded"
            return False

        ensemble_card = None
        if ensemble_card_path is not None:
            try:
                ensemble_card = json.loads(ensemble_card_path.read_text(encoding="utf-8"))
            except Exception as exc:
                self.reason = f"invalid_ensemble_card: {type(exc).__name__}"
                return False

        try:
            loaded: list[LoadedSkinMember] = []
            for idx, spec in enumerate(member_specs):
                weight = float(spec["weight"])
                member_temp = float(spec["member_temperature"])
                if ensemble_card is not None and idx < len(ensemble_card.get("members", [])):
                    m_info = ensemble_card["members"][idx]
                    weight = float(m_info.get("weight", weight))
                    member_temp = float(m_info.get("member_temperature", member_temp))
                loaded.append(self._load_member(spec, weight=weight, member_temp=member_temp))

            ref = loaded[0]
            for other in loaded[1:]:
                if other.taxonomy != ref.taxonomy or other.classes != ref.classes:
                    raise ValueError("Ensemble members have mismatched taxonomy or classes")

            self.members = loaded
            self.taxonomy = ref.taxonomy
            self.classes = list(ref.classes)
            self.log_prior = ref.log_prior

            if ensemble_card is not None and len(loaded) > 1:
                self.selected_tau = float(ensemble_card["logit_adjustment"]["selected_tau"])
                self.calibration_temperature = float(ensemble_card["calibration"]["calibration_temperature"])
                self.abstain_threshold = float(ensemble_card["selective_abstention"]["threshold"])
            else:
                self.selected_tau = ref.selected_tau
                self.calibration_temperature = ref.calibration_temperature
                self.abstain_threshold = ref.abstain_threshold

            self.ready = True
            self.reason = None
            return True
        except Exception as exc:
            self.members = []
            self.ready = False
            self.reason = f"load_failed: {type(exc).__name__}: {exc}"
            return False

    def readiness_status(self) -> dict:
        return {
            "ready": self.ready,
            "clinical_approved": False,
            "model_version": self.model_version,
            "model_mode": self.mode,
            "taxonomy": self.taxonomy,
            "classes": self.classes,
            "abstain_threshold": self.abstain_threshold,
            "loaded_members": [m.arch for m in self.members],
            "missing_files": self.missing_files,
            "reason": self.reason,
        }

    def predict(
        self,
        pil_image: Image.Image,
        age: Any = None,
        sex: str | None = None,
        lesion_location: str | None = None,
    ) -> dict:
        if not self.ready or not self.members:
            raise RuntimeError(f"Skin inference service is not ready: {self.reason}")

        import torch
        import torch.nn.functional as F

        rgb = ImageOps.exif_transpose(pil_image).convert("RGB")
        total_weight = sum(m.weight for m in self.members) or 1.0
        combined_logits = None

        with torch.inference_mode():
            for member in self.members:
                img_tensor = member.transform(rgb).unsqueeze(0)
                meta_np, has_meta_flag = encode_patient_metadata(
                    member.preprocessor, age=age, sex=sex, lesion_location=lesion_location
                )
                meta_tensor = torch.from_numpy(meta_np)
                has_meta_tensor = torch.tensor([has_meta_flag], dtype=torch.bool)

                logits_orig = member.model(img_tensor, meta_tensor, has_meta_tensor).float()
                logits_flip = member.model(img_tensor.flip(-1), meta_tensor, has_meta_tensor).float()
                logits_tta = 0.5 * (logits_orig + logits_flip)

                norm_logits = logits_tta / member.member_temperature
                weighted = (member.weight / total_weight) * norm_logits
                combined_logits = weighted if combined_logits is None else (combined_logits + weighted)

            adjusted_logits = combined_logits - self.selected_tau * self.log_prior.unsqueeze(0)
            probs = F.softmax(adjusted_logits / self.calibration_temperature, dim=1)[0]

        probs_list = [float(p) for p in probs.tolist()]
        top_idx = int(np.argmax(probs_list))
        confidence = float(probs_list[top_idx])
        abstained = confidence < self.abstain_threshold
        triage_status = "uncertain_refer_to_clinician" if abstained else "research_triage_candidate"

        return {
            "predicted_class": self.classes[top_idx],
            "calibrated_probabilities": {
                cls_name: round(probs_list[i], 6) for i, cls_name in enumerate(self.classes)
            },
            "confidence": round(confidence, 6),
            "abstained": abstained,
            "abstain_threshold": self.abstain_threshold,
            "triage_status": triage_status,
            "taxonomy": self.taxonomy,
            "model_version": self.model_version,
            "model_mode": self.mode,
            "clinical_approved": False,
            "disclaimer": RESEARCH_DISCLAIMER,
        }
