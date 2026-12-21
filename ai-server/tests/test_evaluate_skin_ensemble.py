import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

import torch

AI_SERVER_ROOT = Path(__file__).resolve().parents[1]
TRAINING_DIR = AI_SERVER_ROOT / "training"
if str(TRAINING_DIR) not in sys.path:
    sys.path.insert(0, str(TRAINING_DIR))


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def write_logit_pair(
    model_dir: Path,
    taxonomy: str,
    classes: list[str],
    arch: str,
    val_logits: torch.Tensor,
    val_truth: list[int],
    val_sha: list[str],
    test_logits: torch.Tensor,
    test_truth: list[int],
    test_sha: list[str],
    log_prior: list[float],
) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    base = {
        "taxonomy": taxonomy,
        "classes": classes,
        "arch": arch,
        "img_size": 384,
        "log_prior": log_prior,
    }
    torch.save({**base, "split": "val", "logits": val_logits.float(), "truth": val_truth, "sha256": val_sha}, model_dir / "val_logits.pt")
    torch.save({**base, "split": "test", "logits": test_logits.float(), "truth": test_truth, "sha256": test_sha}, model_dir / "test_logits.pt")


class TestEvaluateSkinEnsemble(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ens = load_module("evaluate_skin_ensemble", TRAINING_DIR / "evaluate_skin_ensemble.py")

    def test_ensemble_calibration_and_scale_invariance(self) -> None:
        classes = [
            "Dermatitis / Eczema (DE)",
            "Scabies (SC)",
            "Seborrheic Dermatitis (SD)",
            "Tinea Corporis (TC)",
        ]
        log_prior = [-0.7, -1.6, -1.8, -1.5]
        val_truth = [0, 0, 1, 1, 2, 2, 3, 3]
        test_truth = [0, 1, 2, 3, 0, 1, 2, 3]
        val_sha = [f"v{i}" for i in range(8)]
        test_sha = [f"t{i}" for i in range(8)]

        base_val_a = torch.tensor([
            [3.0, -0.5, -0.5, -0.5],
            [2.0, 0.2, -0.4, -0.4],
            [-0.5, 2.8, -0.4, -0.5],
            [1.2, 0.5, -0.4, -0.5],
            [-0.5, -0.4, 2.6, -0.5],
            [-0.4, -0.5, 2.2, -0.3],
            [-0.5, -0.5, -0.4, 2.9],
            [-0.3, -0.4, -0.5, 1.8],
        ], dtype=torch.float32)
        base_val_b = torch.tensor([
            [2.5, -0.3, -0.4, -0.4],
            [2.2, -0.2, -0.3, -0.3],
            [-0.4, 2.4, -0.3, -0.4],
            [-0.2, 2.1, -0.3, -0.3],
            [-0.4, -0.3, 2.3, -0.4],
            [0.9, -0.2, 0.4, -0.4],
            [-0.4, -0.4, -0.3, 2.5],
            [-0.3, -0.3, -0.4, 2.0],
        ], dtype=torch.float32)
        base_test_a = base_val_a.clone()
        base_test_b = base_val_b.clone()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m1 = root / "m1"
            m2 = root / "m2"
            m2_scaled = root / "m2_scaled"

            write_logit_pair(m1, "4class", classes, "convnext_small.fb_in22k_ft_in1k_384", base_val_a, val_truth, val_sha, base_test_a, test_truth, test_sha, log_prior)
            write_logit_pair(m2, "4class", classes, "vit_base_patch14_dinov2.lvd142m", base_val_b, val_truth, val_sha, base_test_b, test_truth, test_sha, log_prior)
            write_logit_pair(m2_scaled, "4class", classes, "vit_base_patch14_dinov2.lvd142m", base_val_b * 5.0, val_truth, val_sha, base_test_b * 5.0, test_truth, test_sha, log_prior)

            out_unscaled = root / "ens_unscaled"
            out_scaled = root / "ens_scaled"

            card_unscaled = self.ens.evaluate_ensemble([m1, m2], out_unscaled, abstain_threshold=0.55)
            card_scaled = self.ens.evaluate_ensemble([m1, m2_scaled], out_scaled, abstain_threshold=0.55)

            self.assertFalse(card_unscaled["clinical_approved"])
            self.assertEqual(card_unscaled["taxonomy"], "4class")
            self.assertTrue((out_unscaled / "ensemble_model_card.json").is_file())
            saved = json.loads((out_unscaled / "ensemble_model_card.json").read_text(encoding="utf-8"))
            self.assertFalse(saved["clinical_approved"])
            self.assertLessEqual(card_unscaled["calibration"]["val_nll_after"], card_unscaled["calibration"]["val_nll_before"] + 1e-6)

            t_b = card_unscaled["members"][1]["member_temperature"]
            t_b_scaled = card_scaled["members"][1]["member_temperature"]
            self.assertAlmostEqual(t_b_scaled / t_b, 5.0, delta=0.05)
            self.assertAlmostEqual(
                card_unscaled["held_out_test_reports"]["logit_adjusted"]["balanced_accuracy"],
                card_scaled["held_out_test_reports"]["logit_adjusted"]["balanced_accuracy"],
                places=5,
            )

    def test_ensemble_alignment_guards(self) -> None:
        classes = ["DE", "SC", "SD", "TC"]
        log_prior = [-0.7, -1.6, -1.8, -1.5]
        val_logits = torch.randn(4, 4)
        test_logits = torch.randn(4, 4)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m1 = root / "m1"
            m_bad_tax = root / "m_bad_tax"
            m_bad_sha = root / "m_bad_sha"
            m_bad_truth = root / "m_bad_truth"
            m_bad_prior = root / "m_bad_prior"

            write_logit_pair(m1, "4class", classes, "convnext_tiny", val_logits, [0, 1, 2, 3], ["a", "b", "c", "d"], test_logits, [0, 1, 2, 3], ["e", "f", "g", "h"], log_prior)
            write_logit_pair(m_bad_tax, "6class", classes, "convnext_tiny", val_logits, [0, 1, 2, 3], ["a", "b", "c", "d"], test_logits, [0, 1, 2, 3], ["e", "f", "g", "h"], log_prior)
            write_logit_pair(m_bad_sha, "4class", classes, "convnext_tiny", val_logits, [0, 1, 2, 3], ["b", "a", "c", "d"], test_logits, [0, 1, 2, 3], ["e", "f", "g", "h"], log_prior)
            write_logit_pair(m_bad_truth, "4class", classes, "convnext_tiny", val_logits, [0, 1, 2, 3], ["a", "b", "c", "d"], test_logits, [1, 0, 2, 3], ["e", "f", "g", "h"], log_prior)
            write_logit_pair(m_bad_prior, "4class", classes, "convnext_tiny", val_logits, [0, 1, 2, 3], ["a", "b", "c", "d"], test_logits, [0, 1, 2, 3], ["e", "f", "g", "h"], [-1.0, -1.0, -1.0, -1.0])

            with self.assertRaisesRegex(ValueError, "at least 2"):
                self.ens.evaluate_ensemble([m1], root / "o1")
            with self.assertRaisesRegex(ValueError, "taxonomy mismatch"):
                self.ens.evaluate_ensemble([m1, m_bad_tax], root / "o2")
            with self.assertRaisesRegex(ValueError, "sha256 ordering"):
                self.ens.evaluate_ensemble([m1, m_bad_sha], root / "o3")
            with self.assertRaisesRegex(ValueError, "test ground-truth"):
                self.ens.evaluate_ensemble([m1, m_bad_truth], root / "o4")
            with self.assertRaisesRegex(ValueError, "log_prior"):
                self.ens.evaluate_ensemble([m1, m_bad_prior], root / "o5")

    def test_tune_class_bias_improves_val_respects_bounds_and_excludes_tau(self) -> None:
        classes = [
            "Dermatitis / Eczema (DE)",
            "Scabies (SC)",
            "Seborrheic Dermatitis (SD)",
            "Tinea Corporis (TC)",
        ]
        log_prior = [-0.7, -1.6, -1.8, -1.5]
        val_truth = [0, 0, 0, 1, 1, 2, 2, 3, 3]
        test_truth_a = [0, 1, 2, 3, 0, 1, 2, 3, 0]
        test_truth_b = [3, 2, 1, 0, 3, 2, 1, 0, 1]
        val_sha = [f"v{i}" for i in range(9)]
        test_sha = [f"t{i}" for i in range(9)]

        val_logits = torch.tensor([
            [2.4, 0.2, 0.1, 0.1],
            [2.2, 0.1, 0.2, 0.1],
            [2.0, 0.2, 0.2, 0.1],
            [1.1, 0.8, 0.1, 0.1],
            [0.2, 1.8, 0.1, 0.1],
            [1.2, 0.1, 0.9, 0.1],
            [0.2, 0.1, 1.9, 0.1],
            [1.0, 0.1, 0.1, 0.8],
            [0.2, 0.1, 0.1, 2.0],
        ], dtype=torch.float32)
        test_logits = val_logits.clone()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m1 = root / "m1"
            m2 = root / "m2"
            m1_alt = root / "m1_alt"
            m2_alt = root / "m2_alt"

            write_logit_pair(m1, "4class", classes, "convnext_small.fb_in22k_ft_in1k_384", val_logits, val_truth, val_sha, test_logits, test_truth_a, test_sha, log_prior)
            write_logit_pair(m2, "4class", classes, "vit_base_patch14_dinov2.lvd142m", val_logits, val_truth, val_sha, test_logits, test_truth_a, test_sha, log_prior)
            write_logit_pair(m1_alt, "4class", classes, "convnext_small.fb_in22k_ft_in1k_384", val_logits, val_truth, val_sha, test_logits, test_truth_b, test_sha, log_prior)
            write_logit_pair(m2_alt, "4class", classes, "vit_base_patch14_dinov2.lvd142m", val_logits, val_truth, val_sha, test_logits, test_truth_b, test_sha, log_prior)

            card_tau = self.ens.evaluate_ensemble([m1, m2], root / "out_tau", tune_class_bias=False)
            self.assertEqual(card_tau["adjustment_mode"], "scalar_tau")
            self.assertFalse(card_tau["class_logit_bias"]["enabled"])

            card_a = self.ens.evaluate_ensemble([m1, m2], root / "out_bias_a", tune_class_bias=True, bias_bound=1.5, bias_min_precision=0.25)
            card_b = self.ens.evaluate_ensemble([m1_alt, m2_alt], root / "out_bias_b", tune_class_bias=True, bias_bound=1.5, bias_min_precision=0.25)

            self.assertEqual(card_a["adjustment_mode"], "class_logit_bias")
            self.assertEqual(card_a["logit_adjustment"]["selected_tau"], 0.0)
            self.assertFalse(card_a["clinical_approved"])
            bias_info = card_a["class_logit_bias"]
            self.assertTrue(bias_info["enabled"])
            self.assertGreater(bias_info["val_balanced_accuracy_after"], bias_info["val_balanced_accuracy_before"])
            offsets = list(bias_info["offsets"].values())
            self.assertTrue(all(-1.5 <= v <= 1.5 for v in offsets))
            self.assertAlmostEqual(sum(offsets) / len(offsets), 0.0, places=5)
            self.assertEqual(bias_info["offsets"], card_b["class_logit_bias"]["offsets"])


if __name__ == "__main__":
    unittest.main()
