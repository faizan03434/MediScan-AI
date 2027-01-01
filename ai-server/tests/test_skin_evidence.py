"""Synthetic regression checks for aggregate-only skin reporting and linkage."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from audit_skin_sources import compare  # noqa: E402
from report_skin_predictions import CLASSES, summarize  # noqa: E402


def example(i):
    row = dict(true_index=i, predicted_index=i, true_label=CLASSES[i],
               predicted_label=CLASSES[i], confidence=0.8)
    row.update({f"prob_{c}": 0.8 if j == i else 0.05 for j, c in enumerate(CLASSES)})
    return row


class SkinEvidenceTests(unittest.TestCase):
    def test_calibration_and_rankings(self):
        data = summarize([example(i) for i in range(5)])
        self.assertAlmostEqual(data["ece10"], 0.2)
        self.assertAlmostEqual(data["brier_sum"], 0.05)
        self.assertEqual(data["auc"], [1.0]*5)
        self.assertEqual(data["ap"], [1.0]*5)
        self.assertEqual(data["melanoma_missed"], 0)
        self.assertAlmostEqual(data["accuracy_ci"][0], 0.5655175352)

    def test_missed_melanoma_and_matrix_orientation(self):
        rows = [example(i) for i in range(5)]
        rows[1].update(predicted_index=0, predicted_label="Eczema", prob_Eczema=.8, prob_Melanoma=.05)
        data = summarize(rows)
        self.assertEqual(data["melanoma_missed"], 1)
        self.assertEqual(data["matrix"][1], [1, 0, 0, 0, 0])
        self.assertEqual(data["recall"][1], 0)
        self.assertEqual(data["precision"][0], .5)

    def test_rejects_invalid_rows(self):
        for change in (dict(prob_NV=float("nan")), dict(true_label="unknown"),
                       dict(confidence=.9), dict(predicted_index=1), dict(prob_BCC=.7)):
            rows = [example(i) for i in range(5)]
            rows[0].update(change)
            with self.assertRaises(ValueError):
                summarize(rows)

    def test_different_images_same_lesion_and_unmatched_isic(self):
        def record(i):
            return dict(proposed_class="NV", relative_path=f"folder/ISIC_{i:07d}.jpg",
                        width=600, height=450)
        metadata = [dict(image_id=f"ISIC_{i:07d}", lesion_id="shared", dx="nv") for i in [1, 2]]
        result = compare([record(1)], [record(2), record(3)], metadata)
        self.assertEqual(result["shared_lesions"], 1)
        self.assertEqual(result["shared_image_ids"], 0)
        self.assertEqual(result["validation"]["exact_stems"], {"NV": 1})
        self.assertEqual(result["validation_rows_with_training_lesion"], {"NV": 1})
        with self.assertRaises(ValueError):
            compare([], [], metadata*2)
