import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import torch
from fastapi.testclient import TestClient
from PIL import Image
from torch import nn

import main
from config import Settings
from proposal_five_class.config import CLASS_NAMES
from routers.model_status import research_skin_status
from services.five_class_skin_inference import (
    DISCLAIMER,
    EXPECTED_CHECKPOINT_SHA256,
    FiveClassPredictionResponse,
    FiveClassSkinInferenceError,
    FiveClassSkinInferenceService,
)

EXPECTED_LABEL_STATUS = "DATASET_PROVIDED_FOLDER_LABEL_NOT_INDEPENDENTLY_VERIFIED"

CLASS_DISPLAY_NAMES = {
    "Eczema": "Eczema",
    "Melanoma": "Melanoma",
    "BCC": "Basal Cell Carcinoma (BCC)",
    "NV": "Melanocytic Nevus",
    "BKL": "Benign Keratosis-like Lesion (BKL)",
}
DISPLAY_CLASS_ORDER = [CLASS_DISPLAY_NAMES[name] for name in CLASS_NAMES]

FAKE_RESPONSE = {
    "predicted_class": "Basal Cell Carcinoma (BCC)",
    "top_class": "Basal Cell Carcinoma (BCC)",
    "probabilities": {
        "Eczema": 0.093494,
        "Melanoma": 0.103327,
        "Basal Cell Carcinoma (BCC)": 0.625089,
        "Melanocytic Nevus": 0.093494,
        "Benign Keratosis-like Lesion (BKL)": 0.084597,
    },
    "class_order": DISPLAY_CLASS_ORDER,
    "top_probability": 0.625089,
    "research_only": True,
    "clinical_approved": False,
    "status": "research_only_human_review_required",
    "disclaimer": DISCLAIMER,
    "label_status": EXPECTED_LABEL_STATUS,
}


def make_image_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (120, 80, 60)).save(buf, format="PNG")
    return buf.getvalue()


class DummyFiveClassModel(nn.Module):
    def __init__(self, logits: list[float]) -> None:
        super().__init__()
        self.logits = torch.tensor(logits, dtype=torch.float32).reshape(1, -1)
        self.captured: torch.Tensor | None = None

    def forward(self, images: torch.Tensor) -> torch.Tensor:
        self.captured = images
        return self.logits.expand(images.size(0), -1)


class FiveClassSkinServiceTests(unittest.TestCase):
    def setUp(self):
        self._had_service = hasattr(main.app.state, "five_class_skin_inference")
        if self._had_service:
            self._original_service = main.app.state.five_class_skin_inference

    def tearDown(self):
        if self._had_service:
            main.app.state.five_class_skin_inference = self._original_service
        elif hasattr(main.app.state, "five_class_skin_inference"):
            delattr(main.app.state, "five_class_skin_inference")

    def test_load_success_and_predict_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "best_model.pth"
            checkpoint.write_bytes(b"dummy")
            service = FiveClassSkinInferenceService(checkpoint_path=checkpoint)
            payload = {
                "label_status": EXPECTED_LABEL_STATUS,
                "class_names": list(CLASS_NAMES),
            }
            model = DummyFiveClassModel([0.1, 0.2, 2.0, 0.1, 0.0])

            with patch(
                "services.five_class_skin_inference._sha256_file",
                return_value=EXPECTED_CHECKPOINT_SHA256,
            ), patch(
                "proposal_five_class.safe_checkpoint.safe_load_checkpoint_payload",
                return_value=payload,
            ), patch(
                "proposal_five_class.safe_checkpoint.load_five_class_model_from_checkpoint",
                return_value=(model, None),
            ):
                self.assertTrue(service.load())
            self.assertTrue(service.ready)
            self.assertEqual(service.classes, list(CLASS_NAMES))
            self.assertEqual(service.display_classes, DISPLAY_CLASS_ORDER)
            self.assertEqual(service.label_status, EXPECTED_LABEL_STATUS)

            image = Image.new("RGB", (64, 64), (120, 80, 60))
            result = service.predict(image)
            self.assertTrue(result["research_only"])
            self.assertFalse(result["clinical_approved"])
            self.assertEqual(result["status"], "research_only_human_review_required")
            self.assertEqual(list(result["probabilities"].keys()), DISPLAY_CLASS_ORDER)
            self.assertEqual(result["predicted_class"], "Basal Cell Carcinoma (BCC)")
            self.assertEqual(result["top_class"], "Basal Cell Carcinoma (BCC)")
            self.assertAlmostEqual(result["top_probability"], 0.625089, places=5)
            self.assertIsNotNone(model.captured)
            self.assertEqual(tuple(model.captured.shape), (1, 3, 300, 300))
            self.assertEqual(model.captured.dtype, torch.float32)
            response = FiveClassPredictionResponse(**result)
            self.assertEqual(list(response.probabilities.keys()), DISPLAY_CLASS_ORDER)

    def test_load_rejects_missing_checkpoint_configuration(self) -> None:
        for checkpoint_path in (None, "", "   "):
            with self.subTest(checkpoint_path=checkpoint_path):
                service = FiveClassSkinInferenceService(checkpoint_path=checkpoint_path)
                self.assertFalse(service.load())
                self.assertFalse(service.ready)
                self.assertIsNone(service.model)
                self.assertIsNone(service.transform)
                self.assertEqual(service.reason, "checkpoint_not_configured")
                status = service.readiness_status()
                self.assertEqual(status["status"], "not_ready")
                self.assertEqual(status["state"], "failed")
                self.assertEqual(status["reason"], "checkpoint_not_configured")
                self.assertEqual(
                    status["expected_checkpoint_sha256"], EXPECTED_CHECKPOINT_SHA256
                )
                self.assertNotIn("checkpoint_path", status)
                self.assertNotIn("error_detail", status)

    def test_load_rejects_missing_checkpoint_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "private-machine-dir" / "best_model.pth"
            service = FiveClassSkinInferenceService(checkpoint_path=checkpoint)
            self.assertFalse(service.load())
            self.assertFalse(service.ready)
            self.assertIsNone(service.model)
            self.assertEqual(service.reason, "checkpoint_not_found")
            status = service.readiness_status()
            self.assertNotIn("checkpoint_path", status)
            self.assertNotIn("private-machine-dir", str(status))
            self.assertNotIn("best_model.pth", str(status))

    def test_load_rejects_wrong_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "best_model.pth"
            checkpoint.write_bytes(b"dummy")
            service = FiveClassSkinInferenceService(checkpoint_path=checkpoint)
            with patch(
                "services.five_class_skin_inference._sha256_file",
                return_value="0" * 64,
            ):
                self.assertFalse(service.load())
            self.assertFalse(service.ready)
            self.assertIsNone(service.model)
            self.assertIsNone(service.transform)
            self.assertEqual(service.reason, "checkpoint_sha256_mismatch")

    def test_load_rejects_wrong_class_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "best_model.pth"
            checkpoint.write_bytes(b"dummy")
            service = FiveClassSkinInferenceService(checkpoint_path=checkpoint)
            payload = {
                "label_status": EXPECTED_LABEL_STATUS,
                "class_names": list(CLASS_NAMES[:-1]),
            }
            with patch(
                "services.five_class_skin_inference._sha256_file",
                return_value=EXPECTED_CHECKPOINT_SHA256,
            ), patch(
                "proposal_five_class.safe_checkpoint.safe_load_checkpoint_payload",
                return_value=payload,
            ), patch(
                "proposal_five_class.safe_checkpoint.load_five_class_model_from_checkpoint",
                return_value=(None, None),
            ):
                self.assertFalse(service.load())
            self.assertFalse(service.ready)
            self.assertEqual(service.reason, "checkpoint_load_failed: ValueError")

    def test_response_model_rejects_bad_probability_sum(self) -> None:
        bad = dict(FAKE_RESPONSE)
        bad["probabilities"] = dict(FAKE_RESPONSE["probabilities"])
        bad["probabilities"]["Eczema"] = 0.5
        with self.assertRaises(Exception):
            FiveClassPredictionResponse(**bad)

    def test_endpoint_requires_auth(self) -> None:
        client = TestClient(main.app)
        response = client.post(
            "/api/v1/research/skin/five-class",
            files={"image": ("skin.png", make_image_bytes(), "image/png")},
        )
        self.assertIn(response.status_code, (401, 403))

    def test_endpoint_rejects_corrupt_upload_with_ready_service(self) -> None:
        class FakeService:
            ready = True

            def predict(self, image):
                return FAKE_RESPONSE

        main.app.state.five_class_skin_inference = FakeService()
        client = TestClient(main.app)
        response = client.post(
            "/api/v1/research/skin/five-class",
            headers={"Authorization": "Bearer internal-dev-key", "X-Research-Input": "synthetic"},
            files={"image": ("skin.png", b"not an image", "image/png")},
        )
        self.assertEqual(response.status_code, 400)

    def test_endpoint_rejects_unsupported_content_type(self) -> None:
        class FakeService:
            ready = True

            def predict(self, image):
                return FAKE_RESPONSE

        main.app.state.five_class_skin_inference = FakeService()
        client = TestClient(main.app)
        response = client.post(
            "/api/v1/research/skin/five-class",
            headers={"Authorization": "Bearer internal-dev-key", "X-Research-Input": "synthetic"},
            files={"image": ("skin.png", make_image_bytes(), "image/gif")},
        )
        self.assertEqual(response.status_code, 415)

    def test_endpoint_accepts_content_type_case_and_parameters(self) -> None:
        class FakeService:
            ready = True

            def predict(self, image):
                return FAKE_RESPONSE

        main.app.state.five_class_skin_inference = FakeService()
        client = TestClient(main.app)
        response = client.post(
            "/api/v1/research/skin/five-class",
            headers={"Authorization": "Bearer internal-dev-key", "X-Research-Input": "synthetic"},
            files={"image": ("skin.png", make_image_bytes(), "IMAGE/PNG; charset=binary")},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["predicted_class"], "Basal Cell Carcinoma (BCC)")

    def test_endpoint_returns_503_when_service_not_ready(self) -> None:
        class FakeService:
            ready = False

            def readiness_status(self):
                return {"ready": False, "reason": "not_initialized"}

        main.app.state.five_class_skin_inference = FakeService()
        client = TestClient(main.app)
        response = client.post(
            "/api/v1/research/skin/five-class",
            headers={"Authorization": "Bearer internal-dev-key", "X-Research-Input": "synthetic"},
            files={"image": ("skin.png", make_image_bytes(), "image/png")},
        )
        self.assertEqual(response.status_code, 503)

    def test_endpoint_returns_503_when_checkpoint_not_configured(self) -> None:
        service = FiveClassSkinInferenceService(checkpoint_path=None)
        self.assertFalse(service.load())
        previous = getattr(main.app.state, "five_class_skin_inference", None)
        main.app.state.five_class_skin_inference = service
        try:
            client = TestClient(main.app)
            response = client.post(
                "/api/v1/research/skin/five-class",
                headers={"Authorization": "Bearer internal-dev-key", "X-Research-Input": "synthetic"},
                files={"image": ("skin.png", make_image_bytes(), "image/png")},
            )
            self.assertEqual(response.status_code, 503)
            detail = response.json()["detail"]
            self.assertEqual(detail["reason"], "checkpoint_not_configured")
            self.assertFalse(detail["clinical_approved"])
            self.assertTrue(detail["research_only"])
        finally:
            if previous is None:
                delattr(main.app.state, "five_class_skin_inference")
            else:
                main.app.state.five_class_skin_inference = previous

    def test_endpoint_returns_503_on_inference_error(self) -> None:
        class FakeService:
            ready = True

            def predict(self, image):
                raise FiveClassSkinInferenceError("boom")

        main.app.state.five_class_skin_inference = FakeService()
        client = TestClient(main.app)
        response = client.post(
            "/api/v1/research/skin/five-class",
            headers={"Authorization": "Bearer internal-dev-key", "X-Research-Input": "synthetic"},
            files={"image": ("skin.png", make_image_bytes(), "image/png")},
        )
        self.assertEqual(response.status_code, 503)

        self.assertNotIn("boom", response.text)

    def test_response_checks_identity_and_winner_independent_of_map_order(self):
        reversed_scores = dict(reversed(list(FAKE_RESPONSE["probabilities"].items())))
        FiveClassPredictionResponse(**{**FAKE_RESPONSE, "probabilities": reversed_scores})
        for change in [
            {"predicted_class": "Eczema", "top_class": "Eczema"},
            {"label_status": "verified"},
            {"class_order": DISPLAY_CLASS_ORDER[::-1]},
            {"disclaimer": "private"},
        ]:
            with self.assertRaises(ValueError):
                FiveClassPredictionResponse(**{**FAKE_RESPONSE, **change})

    def test_rejects_extreme_aspect_ratio_and_multiple_uploads(self):
        service = FiveClassSkinInferenceService(None)
        service.ready = True
        main.app.state.five_class_skin_inference = service
        client = TestClient(main.app)
        raw = io.BytesIO()
        Image.new("RGB", (1, 9000)).save(raw, format="PNG")
        item = ("image", ("skin.png", raw.getvalue(), "image/png"))
        for files, status in [([item], 413), ([item, item], 400)]:
            response = client.post("/api/v1/research/skin/five-class",
                                   headers={"Authorization": "Bearer internal-dev-key", "X-Research-Input": "synthetic"}, files=files)
            self.assertEqual(response.status_code, status)

    def test_endpoint_valid_request_returns_five_class_response(self) -> None:
        class FakeService:
            ready = True

            def predict(self, image):
                return FAKE_RESPONSE

        main.app.state.five_class_skin_inference = FakeService()
        client = TestClient(main.app)
        response = client.post(
            "/api/v1/research/skin/five-class",
            headers={"Authorization": "Bearer internal-dev-key", "X-Research-Input": "synthetic"},
            files={"image": ("skin.png", make_image_bytes(), "image/png")},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["predicted_class"], "Basal Cell Carcinoma (BCC)")
        self.assertEqual(list(body["probabilities"].keys()), DISPLAY_CLASS_ORDER)
        self.assertEqual(body["class_order"], DISPLAY_CLASS_ORDER)
        self.assertTrue(body["research_only"])
        self.assertFalse(body["clinical_approved"])

    def test_settings_configure_checkpoint_only_through_environment(self) -> None:
        self.assertEqual(Settings.model_fields["five_class_skin_checkpoint_path"].default, "")
        with tempfile.TemporaryDirectory() as tmp:
            configured = str(Path(tmp) / "best_model.pth")
            with patch.dict(os.environ, {"AI_FIVE_CLASS_SKIN_CHECKPOINT_PATH": configured}):
                settings = Settings(_env_file=None)
            self.assertEqual(settings.five_class_skin_checkpoint_path, configured)

    def test_status_endpoints_do_not_expose_checkpoint_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "private-machine-dir" / "best_model.pth"
            service = FiveClassSkinInferenceService(checkpoint_path=checkpoint)
            self.assertFalse(service.load())
            previous = getattr(main.app.state, "five_class_skin_inference", None)
            main.app.state.five_class_skin_inference = service
            try:
                client = TestClient(main.app)
                headers = {"Authorization": "Bearer internal-dev-key"}
                for path in ("/health", "/models/status", "/api/v1/models/status"):
                    response = client.get(path, headers=headers)
                    self.assertEqual(response.status_code, 200)
                    status = response.json()["skin_five_class_research"]
                    serialized = str(status)
                    self.assertNotIn("checkpoint_path", status)
                    self.assertNotIn("error_detail", status)
                    self.assertNotIn("private-machine-dir", serialized)
                    self.assertNotIn("best_model.pth", serialized)
                    self.assertNotIn(tmp, serialized)
                    self.assertEqual(status["state"], "failed")
                    self.assertEqual(status["reason"], "checkpoint_not_found")
                    self.assertEqual(
                        status["expected_checkpoint_sha256"], EXPECTED_CHECKPOINT_SHA256
                    )
                    self.assertIsNone(status["checkpoint_sha256"])
                    self.assertTrue(status["research_only"])
                    self.assertFalse(status["clinical_approved"])
            finally:
                if previous is None:
                    delattr(main.app.state, "five_class_skin_inference")
                else:
                    main.app.state.five_class_skin_inference = previous

    def test_disabled_preview_starts_without_ml_packages(self):
        import subprocess
        import sys

        script = """
import os, sys
sys.modules.update(torch=None, torchvision=None, sklearn=None)
os.environ.update(AI_FIVE_CLASS_SKIN_CHECKPOINT_PATH="", AI_API_KEY="fixture",
                  SKIN_MODEL_VERSION="disabled", AI_ENVIRONMENT="development")
from fastapi.testclient import TestClient
import main
with TestClient(main.app) as client:
    response = client.get("/health", headers={"Authorization": "Bearer fixture"})
    assert response.status_code == 200
    status = response.json()
    assert status["gpu_available"] is False
    assert status["skin_five_class_research"]["ready"] is False
    assert status["clinical_inference_enabled"] is False
"""
        subprocess.run([sys.executable, "-c", script], check=True,
                       cwd=Path(__file__).resolve().parents[1], timeout=90)

    def test_configured_checkpoint_stays_disabled_with_default_key(self):
        settings = Settings(_env_file=None, api_key="internal-dev-key",
                            five_class_skin_checkpoint_path="private.pth")
        with patch.object(main, "get_settings", return_value=settings), TestClient(main.app):
            service = main.app.state.five_class_skin_inference
            self.assertFalse(service.ready)
            self.assertEqual(service.reason, "strong_internal_key_required")

    def test_startup_loads_five_class_service_once(self) -> None:
        class FakeFiveClassService:
            instances = []

            def __init__(self, checkpoint_path):
                self.checkpoint_path = checkpoint_path
                self.loaded = False
                self.ready = False
                self.reason = None
                FakeFiveClassService.instances.append(self)

            def load(self):
                self.loaded = True
                self.ready = True
                return True

            def readiness_status(self):
                return {"ready": True, "state": "ready", "reason": None}

        with tempfile.TemporaryDirectory() as tmp:
            expected_path = Path(tmp) / "best_model.pth"
            settings = Settings(
                _env_file=None,
                api_key="x" * 40,
                five_class_skin_checkpoint_path=str(expected_path),
            )
            with patch.object(main, "FiveClassSkinInferenceService", FakeFiveClassService):
                with patch.object(main, "get_settings", return_value=settings):
                    with TestClient(main.app):
                        self.assertEqual(len(FakeFiveClassService.instances), 1)
                        instance = FakeFiveClassService.instances[0]
                        self.assertTrue(instance.loaded)
                        self.assertIsNotNone(
                            getattr(main.app.state, "five_class_skin_inference", None)
                        )
                        self.assertEqual(instance.checkpoint_path, expected_path)


class ModelStatusResearchCardTests(unittest.TestCase):
    def test_non_dict_model_card_is_invalid_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "model_card.json").write_text(json.dumps([1, 2]))
            (root / "weights.pt").write_bytes(b"research fixture")
            result = research_skin_status(root)
            self.assertEqual(result["status"], "invalid_metadata")


if __name__ == "__main__":
    unittest.main()
