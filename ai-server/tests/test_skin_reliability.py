import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import torch
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError
from torch import nn

from main import app
from services.skin_inference import (
    InferenceValidationError,
    LoadedSkinMember,
    MetadataValidationError,
    SkinInferenceService,
    SkinTriageResponse,
    _ArtifactIntegrityError,
    encode_patient_metadata,
    encode_patient_metadata_details,
    validate_preprocessor_spec,
)
from training.skin_taxonomy import get_taxonomy_classes

HEADERS = {"Authorization": "Bearer internal-dev-key"}


def make_preprocessor_spec() -> dict:
    return {
        "meta_dim": 4,
        "age_median": 25.0,
        "age_mean": 25.0,
        "age_scale": 10.0,
        "sex_categories": ["Female", "Male"],
        "leision_location_categories": ["Arm"],
    }


def make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (180, 120, 110)).save(buf, format="PNG")
    return buf.getvalue()


class DummyFixedLogitsModel(nn.Module):
    def __init__(self, logits: list[float]) -> None:
        super().__init__()
        self._logits = torch.tensor(logits, dtype=torch.float32).unsqueeze(0)

    def forward(self, images: torch.Tensor, meta: torch.Tensor, has_metadata: torch.Tensor) -> torch.Tensor:
        return self._logits.expand(images.size(0), -1)


def build_fixture_service(logits: list[float] | None = None) -> SkinInferenceService:
    classes4 = list(get_taxonomy_classes("4class"))
    spec = make_preprocessor_spec()
    svc = SkinInferenceService(version="4class", mode="ensemble")
    svc.taxonomy = "4class"
    svc.classes = classes4
    svc.model_version = "skin-4class-v0.4-champion"
    svc.log_prior = torch.tensor([-0.7, -1.6, -1.8, -1.5], dtype=torch.float32)
    svc.selected_tau = 0.25
    svc.calibration_temperature = 0.9
    svc.abstain_threshold = 0.55
    from torchvision import transforms

    tf = transforms.Compose([transforms.Resize((32, 32)), transforms.ToTensor()])
    values = logits if logits is not None else [4.0, -1.0, -1.0, -1.0]
    svc.members = [
        LoadedSkinMember(
            name="convnext",
            arch="convnext_small.fb_in22k_ft_in1k_384",
            img_size=384,
            weight=0.65,
            member_temperature=1.35,
            model=DummyFixedLogitsModel(values),
            transform=tf,
            preprocessor=spec,
            log_prior=svc.log_prior,
            selected_tau=0.25,
            calibration_temperature=1.0,
            abstain_threshold=0.55,
            taxonomy="4class",
            classes=classes4,
            member_id="skin-4class-convnext-small-384",
        ),
        LoadedSkinMember(
            name="dinov2",
            arch="vit_base_patch14_dinov2.lvd142m",
            img_size=280,
            weight=0.35,
            member_temperature=1.45,
            model=DummyFixedLogitsModel(values),
            transform=tf,
            preprocessor=spec,
            log_prior=svc.log_prior,
            selected_tau=0.25,
            calibration_temperature=1.0,
            abstain_threshold=0.55,
            taxonomy="4class",
            classes=classes4,
            member_id="skin-4class-dinov2-280",
        ),
    ]
    svc.ready = True
    svc.reason = None
    return svc


class SkinReliabilityTests(unittest.TestCase):
    def test_metadata_contract_is_strict_and_explicit(self) -> None:
        spec = make_preprocessor_spec()
        arr, has_meta = encode_patient_metadata(spec, age="6 months", sex="male")
        self.assertTrue(has_meta)
        self.assertAlmostEqual(float(arr[0, 0]), (0.5 - 25.0) / 10.0, places=5)
        self.assertEqual(float(arr[0, 1]), 0.0)
        self.assertEqual(float(arr[0, 2]), 1.0)
        self.assertEqual(float(arr[0, 3]), 0.0)

        details = encode_patient_metadata_details(spec, age="6 months", sex="male")
        self.assertEqual(details["provided_fields"], ["age", "sex"])
        self.assertEqual(details["missing_fields"], ["lesion_location"])
        self.assertEqual(details["imputed_fields"], ["lesion_location"])

        empty, empty_has = encode_patient_metadata(spec, age="NA", sex=" ", lesion_location="unknown")
        self.assertFalse(empty_has)
        self.assertEqual(float(empty.sum()), 0.0)

        invalid_cases = [
            {"age": "nan"},
            {"age": "inf"},
            {"age": "-5"},
            {"age": "131"},
            {"age": "not-an-age"},
            {"age": True},
            {"sex": "unsupported"},
            {"lesion_location": "unsupported"},
        ]
        for kwargs in invalid_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(MetadataValidationError):
                    encode_patient_metadata(spec, **kwargs)

        bad_spec = dict(spec, meta_dim=5)
        with self.assertRaises(ValueError):
            validate_preprocessor_spec(bad_spec)
        incomplete_spec = dict(spec)
        incomplete_spec.pop("age_scale")
        with self.assertRaises(ValueError):
            validate_preprocessor_spec(incomplete_spec)
        with self.assertRaises(MetadataValidationError):
            encode_patient_metadata(spec, age=float("nan"))
        with self.assertRaises(MetadataValidationError):
            encode_patient_metadata(spec, age=float("inf"))

    def test_invalid_configuration_and_effective_model_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = {
                ("4class", "auto"): "ensemble",
                ("4class", "ensemble"): "ensemble",
                ("4class", "single_convnext"): "single_model",
                ("6class", "auto"): "single_model",
                ("6class", "single_convnext"): "single_model",
            }
            for (version, mode), effective in expected.items():
                with self.subTest(version=version, mode=mode):
                    svc = SkinInferenceService(models_root=root, version=version, mode=mode)
                    self.assertIsNone(svc.config_error)
                    self.assertEqual(svc.model_mode, effective)
                    status = svc.readiness_status()
                    self.assertEqual(status["model_mode"], effective)
                    self.assertEqual(status["requested_mode"], mode)

            for version, mode in [
                ("bogus", "auto"),
                ("4class", "bogus"),
                ("6class", "ensemble"),
            ]:
                with self.subTest(version=version, mode=mode):
                    svc = SkinInferenceService(models_root=root, version=version, mode=mode)
                    self.assertFalse(svc.load())
                    status = svc.readiness_status()
                    self.assertFalse(status["ready"])
                    self.assertEqual(status["reason"], "invalid_configuration")
                    self.assertEqual(status["state"], "failed")

    def test_checkpoint_identity_failures_and_unverified_integrity(self) -> None:
        classes6 = list(get_taxonomy_classes("6class"))
        base_spec = make_preprocessor_spec()

        class TinyNet(nn.Module):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__()
                self.backbone = nn.Identity()
                self.fc = nn.Linear(1, len(classes6))

            def forward(self, images: torch.Tensor, meta: torch.Tensor, has_metadata: torch.Tensor) -> torch.Tensor:
                return torch.tensor([[3.0, 0.0, 0.0, 0.0, 0.0, 0.0]], dtype=torch.float32).expand(images.size(0), -1)

        def build_bundle(
            *,
            arch: str = "convnext_tiny",
            classes: list[str] | None = None,
            meta_dim: int = 4,
        ) -> dict:
            return {
                "state_dict": TinyNet().state_dict(),
                "arch": arch,
                "img_size": 288,
                "meta_dim": meta_dim,
                "classes": classes if classes is not None else classes6,
                "calibration_temperature": 1.2,
                "selected_tau": 0.25,
                "abstain_threshold": 0.55,
                "log_prior": [-1.8] * len(classes if classes is not None else classes6),
            }

        def write_case(
            root: Path,
            *,
            bundle: dict,
            spec: dict | None = None,
            include_preprocessor: bool = True,
        ) -> None:
            model_dir = root / "skindisnet-v4-v2-goldilocks"
            model_dir.mkdir(parents=True)
            if include_preprocessor:
                (model_dir / "metadata_preprocessor.json").write_text(
                    json.dumps(base_spec if spec is None else spec), encoding="utf-8"
                )
            torch.save(bundle, model_dir / "weights.pt")

        with patch("training.train_skin_v4_twostage.SkinMultimodalNet", TinyNet), patch(
            "timm.data.resolve_model_data_config",
            return_value={"mean": (0.485, 0.456, 0.406), "std": (0.229, 0.224, 0.225)},
        ):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                write_case(root, bundle=build_bundle())
                svc = SkinInferenceService(models_root=root, version="6class", mode="auto")
                self.assertTrue(svc.load())
                self.assertEqual(svc.integrity_status, "unverified")
                self.assertEqual(svc.manifest_status, "unverified")

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                write_case(root, bundle=build_bundle(arch="not-a-real-arch"))
                svc = SkinInferenceService(models_root=root, version="6class", mode="auto")
                self.assertFalse(svc.load())
                self.assertTrue(svc.reason.startswith("load_failed"))
                self.assertFalse(svc.readiness_status()["ready"])

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                write_case(root, bundle=build_bundle(classes=list(reversed(classes6))))
                svc = SkinInferenceService(models_root=root, version="6class", mode="auto")
                self.assertFalse(svc.load())
                self.assertTrue(svc.reason.startswith("load_failed"))

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                bad_spec = dict(base_spec)
                bad_spec.pop("age_scale")
                write_case(root, bundle=build_bundle(), spec=bad_spec)
                svc = SkinInferenceService(models_root=root, version="6class", mode="auto")
                self.assertFalse(svc.load())
                self.assertTrue(svc.reason.startswith("load_failed"))

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                write_case(root, bundle=build_bundle(meta_dim=5))
                svc = SkinInferenceService(models_root=root, version="6class", mode="auto")
                self.assertFalse(svc.load())
                self.assertTrue(svc.reason.startswith("load_failed"))

    def test_runtime_parameter_and_nonfinite_output_fail_closed(self) -> None:
        image = Image.new("RGB", (64, 64), (150, 100, 90))
        for mutation in (
            lambda svc: setattr(svc, "calibration_temperature", 0.0),
            lambda svc: setattr(svc, "calibration_temperature", float("nan")),
            lambda svc: setattr(svc, "selected_tau", float("nan")),
            lambda svc: setattr(svc, "abstain_threshold", 1.5),
            lambda svc: setattr(svc, "log_prior", torch.tensor([float("nan")] * 4)),
            lambda svc: setattr(svc.members[0], "weight", 0.0),
            lambda svc: setattr(svc.members[0], "member_temperature", 0.0),
            lambda svc: setattr(svc.members[0], "log_prior", torch.tensor([1.0] * 4)),
        ):
            with self.subTest(mutation=mutation):
                svc = build_fixture_service()
                mutation(svc)
                with self.assertRaises(InferenceValidationError):
                    svc.predict(image)

        nan_service = build_fixture_service([float("nan"), 0.0, 0.0, 0.0])
        with self.assertRaises(InferenceValidationError):
            nan_service.predict(image)

        with TestClient(app) as client:
            app.state.skin_inference = nan_service
            response = client.post(
                "/api/v1/research/skin/triage",
                headers=HEADERS,
                files={"image": ("skin.png", make_png_bytes(), "image/png")},
            )
            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json()["detail"]["clinical_approved"])

            invalid_metadata_service = build_fixture_service()
            app.state.skin_inference = invalid_metadata_service
            for form in (
                {"age": "6 months"},
                {"age": "nan"},
                {"age": "131"},
                {"sex": "unsupported"},
                {"lesion_location": "unsupported"},
            ):
                with self.subTest(form=form):
                    metadata_response = client.post(
                        "/api/v1/research/skin/triage",
                        headers=HEADERS,
                        data=form,
                        files={"image": ("skin.png", make_png_bytes(), "image/png")},
                    )
                    expected = 200 if form == {"age": "6 months"} else 422
                    self.assertEqual(metadata_response.status_code, expected)
                    if expected == 200:
                        body = metadata_response.json()
                        self.assertTrue(body["has_metadata"])
                        self.assertEqual(body["metadata"]["missing_fields"], ["sex", "lesion_location"])

    def test_ensemble_card_binds_by_member_identity_not_position(self) -> None:
        svc = SkinInferenceService(version="4class", mode="ensemble")
        classes4 = list(get_taxonomy_classes("4class"))
        card = {
            "taxonomy": "4class",
            "classes": classes4,
            "clinical_approved": False,
            "commercial_release_allowed": False,
            "members": [
                {
                    "model_dir": "/content/drive/MyDrive/skin-4class-dinov2-280",
                    "arch": "vit_base_patch14_dinov2.lvd142m",
                    "weight": 0.35,
                    "member_temperature": 1.4,
                },
                {
                    "model_dir": "/content/drive/MyDrive/skin-4class-convnext-small-384",
                    "arch": "convnext_small.fb_in22k_ft_in1k_384",
                    "weight": 0.65,
                    "member_temperature": 1.3,
                },
            ],
            "logit_adjustment": {"selected_tau": 0.25},
            "calibration": {"calibration_temperature": 0.9},
            "selective_abstention": {"threshold": 0.55},
        }
        specs, _ = svc._resolve_plan()
        binding = svc._parse_ensemble_card(card, specs, None)
        self.assertEqual(binding["members"]["skin-4class-convnext-small-384"]["weight"], 0.65)
        self.assertEqual(binding["members"]["skin-4class-dinov2-280"]["member_temperature"], 1.4)

        bad_card = dict(card, members=[dict(card["members"][0], model_dir="/tmp/unknown-dir")])
        with self.assertRaises(_ArtifactIntegrityError):
            svc._parse_ensemble_card(bad_card, specs, None)

    def test_manifest_verification_and_tamper_failure(self) -> None:
        classes6 = list(get_taxonomy_classes("6class"))
        spec = make_preprocessor_spec()

        class TinyNet(nn.Module):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__()
                self.backbone = nn.Identity()
                self.fc = nn.Linear(1, len(classes6))

            def forward(self, images: torch.Tensor, meta: torch.Tensor, has_metadata: torch.Tensor) -> torch.Tensor:
                return torch.tensor([[3.0, 0.0, 0.0, 0.0, 0.0, 0.0]], dtype=torch.float32).expand(images.size(0), -1)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model_dir = root / "skindisnet-v4-v2-goldilocks"
            model_dir.mkdir(parents=True)
            (model_dir / "metadata_preprocessor.json").write_text(
                json.dumps(spec), encoding="utf-8"
            )
            card = {
                "taxonomy": "6class",
                "clinical_approved": False,
                "commercial_release_allowed": False,
                "arch": "convnext_tiny",
                "img_size": 288,
                "classes": classes6,
                "meta_dim": 4,
                "calibration_temperature": 1.2,
                "abstain_threshold": 0.55,
                "logit_adjustment": {"selected_tau": 0.25},
            }
            (model_dir / "model_card.json").write_text(json.dumps(card), encoding="utf-8")
            tiny = TinyNet()
            torch.save(
                {
                    "state_dict": tiny.state_dict(),
                    "arch": "convnext_tiny",
                    "img_size": 288,
                    "meta_dim": 4,
                    "classes": classes6,
                    "calibration_temperature": 1.2,
                    "selected_tau": 0.25,
                    "abstain_threshold": 0.55,
                    "log_prior": [-1.8] * 6,
                },
                model_dir / "weights.pt",
            )

            def artifact_record(path: Path) -> dict:
                return {
                    "bytes": path.stat().st_size,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }

            manifest = {
                "schema_version": 1,
                "versions": {
                    "6class": {
                        "model_version": "skin-6class-v0.3-champion",
                        "taxonomy": "6class",
                        "classes": classes6,
                        "members": {
                            "skindisnet-v4-v2-goldilocks": {
                                "name": "convnext_tiny_288",
                                "arch": "convnext_tiny",
                                "img_size": 288,
                                "meta_dim": 4,
                                "calibration": {
                                    "calibration_temperature": 1.2,
                                    "selected_tau": 0.25,
                                    "abstain_threshold": 0.55,
                                    "log_prior": [-1.8] * 6,
                                },
                                "artifacts": {
                                    name: artifact_record(model_dir / name)
                                    for name in (
                                        "weights.pt",
                                        "metadata_preprocessor.json",
                                        "model_card.json",
                                    )
                                },
                            }
                        },
                    }
                },
            }
            manifest_path = root / "skin_research_manifest.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            with patch("training.train_skin_v4_twostage.SkinMultimodalNet", TinyNet), patch(
                "timm.data.resolve_model_data_config",
                return_value={"mean": (0.485, 0.456, 0.406), "std": (0.229, 0.224, 0.225)},
            ):
                svc = SkinInferenceService(models_root=root, version="6class", mode="auto")
                self.assertTrue(svc.load())
                status = svc.readiness_status()
                self.assertEqual(status["integrity_status"], "verified")
                self.assertEqual(status["manifest_status"], "verified")
                self.assertEqual(status["model_version"], "skin-6class-v0.3-champion")

                weights_path = model_dir / "weights.pt"
                weights_path.write_bytes(weights_path.read_bytes() + b"tamper")
                tampered = SkinInferenceService(models_root=root, version="6class", mode="auto")
                self.assertFalse(tampered.load())
                self.assertEqual(tampered.reason, "artifact_integrity_mismatch")
                self.assertEqual(tampered.integrity_status, "mismatch")

            manifest["versions"]["6class"]["members"]["skindisnet-v4-v2-goldilocks"]["artifacts"]["weights.pt"].pop("sha256")
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with patch("training.train_skin_v4_twostage.SkinMultimodalNet", TinyNet), patch(
                "timm.data.resolve_model_data_config",
                return_value={"mean": (0.485, 0.456, 0.406), "std": (0.229, 0.224, 0.225)},
            ):
                missing_hash = SkinInferenceService(models_root=root, version="6class", mode="auto")
                self.assertFalse(missing_hash.load())
                self.assertEqual(missing_hash.reason, "artifact_integrity_mismatch")

    def test_readiness_and_status_endpoints_agree_with_active_service(self) -> None:
        ready_svc = build_fixture_service()
        with TestClient(app) as client:
            app.state.skin_inference = ready_svc
            unauth = client.get("/health/ready")
            self.assertIn(unauth.status_code, (401, 403))
            ready_resp = client.get("/health/ready", headers=HEADERS)
            self.assertEqual(ready_resp.status_code, 200)
            ready_body = ready_resp.json()
            self.assertTrue(ready_body["ready"])
            self.assertEqual(ready_body["model_mode"], "ensemble")
            self.assertFalse(ready_body["clinical_approved"])

            health = client.get("/health", headers=HEADERS).json()
            self.assertEqual(health["status"], "healthy")
            self.assertTrue(health["ready"])
            self.assertEqual(health["skin_triage"]["model_mode"], ready_body["model_mode"])

            models_status = client.get("/api/v1/models/status", headers=HEADERS).json()
            self.assertTrue(models_status["skin_research"]["ready"])
            self.assertEqual(
                models_status["skin_research"]["model_mode"], ready_body["model_mode"]
            )
            self.assertIn("legacy_research_artifacts", models_status)
            self.assertIn("active_skin_research", client.get("/models/status", headers=HEADERS).json())

            with tempfile.TemporaryDirectory() as tmp:
                unready_svc = SkinInferenceService(
                    models_root=Path(tmp), version="4class", mode="ensemble"
                )
                unready_svc.load()
                app.state.skin_inference = unready_svc
                unready_resp = client.get("/health/ready", headers=HEADERS)
                self.assertEqual(unready_resp.status_code, 503)
                self.assertFalse(unready_resp.json()["ready"])
                self.assertEqual(unready_resp.json()["state"], "incomplete")
                health_unready = client.get("/health", headers=HEADERS).json()
                self.assertFalse(health_unready["ready"])
                self.assertFalse(health_unready["skin_triage"]["ready"])
                active_status = client.get("/api/v1/models/status", headers=HEADERS).json()
                self.assertFalse(active_status["skin_research"]["ready"])
                self.assertEqual(active_status["skin_research"]["reason"], "weights_not_downloaded")

    def test_response_model_rejects_nonfinite_values(self) -> None:
        with self.assertRaises(ValidationError):
            SkinTriageResponse(
                predicted_class="Dermatitis / Eczema (DE)",
                calibrated_probabilities={
                    "Dermatitis / Eczema (DE)": float("nan"),
                    "Scabies (SC)": 0.0,
                    "Seborrheic Dermatitis (SD)": 0.0,
                    "Tinea Corporis (TC)": 0.0,
                },
                confidence=1.0,
                abstained=False,
                abstain_threshold=0.55,
                triage_status="research_triage_candidate",
                taxonomy="4class",
                model_version="skin-4class-v0.4-champion",
                model_mode="ensemble",
                requested_mode="auto",
                clinical_approved=False,
                disclaimer="research",
                has_metadata=False,
                metadata={
                    "has_metadata": False,
                    "provided_fields": [],
                    "missing_fields": ["age", "sex", "lesion_location"],
                    "imputed_fields": [],
                },
                integrity_status="unverified",
            )


if __name__ == "__main__":
    unittest.main()
