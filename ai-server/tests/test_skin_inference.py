import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import torch
from fastapi.testclient import TestClient
from PIL import Image
from torch import nn

from main import app
from scripts.fetch_research_models import get_release_plan
from services.skin_inference import SkinInferenceService, encode_patient_metadata
from training.skin_taxonomy import get_taxonomy_classes


class DummyFixedLogitsModel(nn.Module):
    def __init__(self, logits: list[float]) -> None:
        super().__init__()
        self._logits = torch.tensor(logits, dtype=torch.float32).unsqueeze(0)

    def forward(self, images: torch.Tensor, meta: torch.Tensor, has_metadata: torch.Tensor) -> torch.Tensor:
        return self._logits.expand(images.size(0), -1)


def make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (96, 96), (180, 120, 110)).save(buf, format="PNG")
    return buf.getvalue()


def make_preprocessor_spec() -> dict:
    return {
        "meta_dim": 4,
        "age_median": 25.0,
        "age_mean": 25.0,
        "age_scale": 10.0,
        "sex_categories": ["Female", "Male"],
        "leision_location_categories": ["Arm"],
    }


class SkinInferenceTests(unittest.TestCase):
    def test_fetcher_release_plans_for_4class_and_6class(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tag4, assets4 = get_release_plan("4class", root=root)
            self.assertEqual(tag4, "skin-4class-v0.4-champion")
            self.assertEqual(len(assets4), 2)
            self.assertEqual(assets4[0][0], "skin_4class_convnext_small_384_weights.pt")
            self.assertEqual(assets4[1][0], "skin_4class_dinov2_280_weights.pt")

            tag6, assets6 = get_release_plan("6class", root=root)
            self.assertEqual(tag6, "skin-6class-v0.3-champion")
            self.assertEqual(len(assets6), 1)
            self.assertEqual(assets6[0][0], "weights.pt")

    def test_metadata_encoding_omitted_vs_provided(self) -> None:
        spec = make_preprocessor_spec()
        arr_empty, has_meta_empty = encode_patient_metadata(spec)
        self.assertFalse(has_meta_empty)
        self.assertEqual(arr_empty.shape, (1, 4))
        self.assertEqual(float(arr_empty.sum()), 0.0)

        arr_val, has_meta_val = encode_patient_metadata(spec, age=35, sex="Male", lesion_location="Arm")
        self.assertTrue(has_meta_val)
        self.assertAlmostEqual(float(arr_val[0, 0]), 1.0, places=5)
        self.assertEqual(float(arr_val[0, 1]), 0.0)
        self.assertEqual(float(arr_val[0, 2]), 1.0)
        self.assertEqual(float(arr_val[0, 3]), 1.0)

    def test_graceful_missing_weights_returns_503_without_crashing_startup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_service = SkinInferenceService(models_root=Path(tmp), version="4class", mode="ensemble")
            self.assertFalse(empty_service.load())
            status = empty_service.readiness_status()
            self.assertFalse(status["ready"])
            self.assertFalse(status["clinical_approved"])
            self.assertEqual(status["reason"], "weights_not_downloaded")
            self.assertGreater(len(status["missing_files"]), 0)

            headers = {"Authorization": "Bearer internal-dev-key"}
            with TestClient(app) as client:
                app.state.skin_inference = empty_service
                unauth = client.post(
                    "/api/v1/research/skin/triage",
                    files={"image": ("skin.png", make_png_bytes(), "image/png")},
                )
                self.assertIn(unauth.status_code, (401, 403))

                resp = client.post(
                    "/api/v1/research/skin/triage",
                    headers=headers,
                    files={"image": ("skin.png", make_png_bytes(), "image/png")},
                )
                self.assertEqual(resp.status_code, 503)
                self.assertFalse(resp.json()["detail"]["clinical_approved"])

                health = client.get("/health", headers=headers)
                self.assertEqual(health.status_code, 200)
                self.assertFalse(health.json()["skin_triage"]["ready"])

    def test_calibrated_4class_ensemble_endpoint_and_abstention(self) -> None:
        classes4 = list(get_taxonomy_classes("4class"))
        spec = make_preprocessor_spec()

        def make_service_with_logits(logits_a: list[float], logits_b: list[float]) -> SkinInferenceService:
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
            from services.skin_inference import LoadedSkinMember
            svc.members = [
                LoadedSkinMember(
                    name="convnext",
                    arch="convnext_small.fb_in22k_ft_in1k_384",
                    img_size=384,
                    weight=0.65,
                    member_temperature=1.35,
                    model=DummyFixedLogitsModel(logits_a),
                    transform=tf,
                    preprocessor=spec,
                    log_prior=svc.log_prior,
                    selected_tau=0.25,
                    calibration_temperature=1.0,
                    abstain_threshold=0.55,
                    taxonomy="4class",
                    classes=classes4,
                ),
                LoadedSkinMember(
                    name="dinov2",
                    arch="vit_base_patch14_dinov2.lvd142m",
                    img_size=280,
                    weight=0.35,
                    member_temperature=1.45,
                    model=DummyFixedLogitsModel(logits_b),
                    transform=tf,
                    preprocessor=spec,
                    log_prior=svc.log_prior,
                    selected_tau=0.25,
                    calibration_temperature=1.0,
                    abstain_threshold=0.55,
                    taxonomy="4class",
                    classes=classes4,
                ),
            ]
            svc.ready = True
            svc.reason = None
            return svc

        headers = {"Authorization": "Bearer internal-dev-key"}
        confident_svc = make_service_with_logits([4.0, -1.0, -1.0, -1.0], [3.5, -1.0, -1.0, -1.0])
        uncertain_svc = make_service_with_logits([0.2, 0.1, 0.1, 0.1], [0.1, 0.2, 0.1, 0.1])

        with TestClient(app) as client:
            app.state.skin_inference = confident_svc
            resp = client.post(
                "/api/v1/research/skin/triage",
                headers=headers,
                data={"age": "28", "sex": "Male", "lesion_location": "Arm"},
                files={"image": ("skin.png", make_png_bytes(), "image/png")},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertFalse(body["clinical_approved"])
            self.assertEqual(body["taxonomy"], "4class")
            self.assertEqual(body["model_version"], "skin-4class-v0.4-champion")
            self.assertEqual(body["predicted_class"], "Dermatitis / Eczema (DE)")
            self.assertFalse(body["abstained"])
            self.assertEqual(body["triage_status"], "research_triage_candidate")
            self.assertGreaterEqual(body["confidence"], 0.55)
            self.assertAlmostEqual(sum(body["calibrated_probabilities"].values()), 1.0, places=4)

            app.state.skin_inference = uncertain_svc
            resp_abstain = client.post(
                "/api/v1/research/skin/triage",
                headers=headers,
                files={"image": ("skin.png", make_png_bytes(), "image/png")},
            )
            self.assertEqual(resp_abstain.status_code, 200)
            body_abs = resp_abstain.json()
            self.assertFalse(body_abs["clinical_approved"])
            self.assertTrue(body_abs["abstained"])
            self.assertEqual(body_abs["triage_status"], "uncertain_refer_to_clinician")
            self.assertLess(body_abs["confidence"], 0.55)

            health = client.get("/health", headers=headers)
            self.assertEqual(health.status_code, 200)
            self.assertTrue(health.json()["skin_triage"]["ready"])

    def test_6class_rollback_load_from_weights_only_bundle(self) -> None:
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
            (model_dir / "metadata_preprocessor.json").write_text(json.dumps(spec), encoding="utf-8")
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
            with patch("training.train_skin_v4_twostage.SkinMultimodalNet", TinyNet), patch(
                "timm.data.resolve_model_data_config",
                return_value={"mean": (0.485, 0.456, 0.406), "std": (0.229, 0.224, 0.225)},
            ):
                svc = SkinInferenceService(models_root=root, version="6class", mode="single_convnext")
                self.assertTrue(svc.load())
                self.assertEqual(svc.taxonomy, "6class")
                self.assertEqual(svc.model_version, "skin-6class-v0.3-champion")
                pred = svc.predict(Image.new("RGB", (64, 64), (150, 100, 90)))
                self.assertEqual(pred["taxonomy"], "6class")
                self.assertEqual(pred["model_version"], "skin-6class-v0.3-champion")
                self.assertFalse(pred["clinical_approved"])
                self.assertEqual(len(pred["calibrated_probabilities"]), 6)


if __name__ == "__main__":
    unittest.main()
