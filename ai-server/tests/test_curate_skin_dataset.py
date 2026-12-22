import csv
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "training" / "curate_skin_dataset.py"
SPEC = importlib.util.spec_from_file_location("curate_skin_dataset", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
curate = importlib.util.module_from_spec(SPEC)
sys.modules["curate_skin_dataset"] = curate
SPEC.loader.exec_module(curate)


def make_patterned_image(seed: int, size: tuple[int, int] = (160, 160)) -> Image.Image:
    rng = np.random.default_rng(seed)
    base = rng.integers(20, 235, size=(16, 16, 3), dtype=np.uint8)
    img = Image.fromarray(base, mode="RGB").resize(size, Image.Resampling.BILINEAR)
    return img


def write_mock_skindisnet_manifest(root: Path) -> tuple[Path, dict[str, Path]]:
    manifest_dir = root / "skindisnet"
    raw_dir = manifest_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    records = []
    saved_paths: dict[str, Path] = {}
    seed = 100
    for split in ("train", "val", "test"):
        for idx, cls in enumerate(curate.CANONICAL_CLASSES):
            seed += 17
            img_path = raw_dir / f"{split}_{idx}.png"
            make_patterned_image(seed).save(img_path, format="PNG")
            rel = img_path.relative_to(manifest_dir).as_posix()
            saved_paths[f"{split}:{cls}"] = img_path
            records.append({
                "path": rel,
                "label": cls,
                "split": split,
                "sha256": hashlib.sha256(img_path.read_bytes()).hexdigest(),
                "patient_group": f"{split}_patient_{idx}",
            })
    manifest_path = manifest_dir / "research_patient_manifest.json"
    manifest_path.write_text(
        json.dumps({"clinical_ready": False, "patient_mapping_complete": True, "records": records}),
        encoding="utf-8",
    )
    return manifest_path, saved_paths


class CurateSkinDatasetTests(unittest.TestCase):
    def test_exact_near_duplicate_and_mirrored_leakage_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, saved = write_mock_skindisnet_manifest(root)

            ext_dir = root / "ext_ad"
            ext_dir.mkdir()

            val_src = saved["val:Atopic Dermatitis (AD)"]
            (ext_dir / "exact_val_copy.png").write_bytes(val_src.read_bytes())

            test_src = saved["test:Atopic Dermatitis (AD)"]
            with Image.open(test_src) as img:
                rgb = img.convert("RGB")
                rgb.save(ext_dir / "near_test_jpeg.jpg", format="JPEG", quality=85)
                ImageOps.mirror(rgb).save(ext_dir / "mirrored_test.png", format="PNG")

            unique_img = make_patterned_image(9999)
            unique_img.save(ext_dir / "fresh_1.png", format="PNG")
            unique_img.save(ext_dir / "fresh_1_dup.jpg", format="JPEG", quality=90)

            out_dir = root / "curated"
            report = curate.curate_dataset(
                skindisnet_manifest=manifest_path,
                output_dir=out_dir,
                extra_class_specs=[f"AD:custom_ad:CC BY 4.0:{ext_dir}"],
            )

            self.assertEqual(report["leakage_blocked"], 3)
            self.assertEqual(report["duplicates_removed"], 1)
            self.assertEqual(report["split_totals"]["val"], 6)
            self.assertEqual(report["split_totals"]["test"], 6)
            self.assertEqual(report["split_totals"]["train"], 7)

    def test_mendeley_scabies_rejects_augmented_and_quality_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, _ = write_mock_skindisnet_manifest(root)

            scab_root = root / "mendeley_scabies"
            orig_dir = scab_root / "SCAB_original"
            aug_dir = scab_root / "SCAB_augmented"
            orig_dir.mkdir(parents=True)
            aug_dir.mkdir(parents=True)

            make_patterned_image(5001).save(orig_dir / "valid_scab.png")
            make_patterned_image(5002, size=(64, 64)).save(orig_dir / "too_small.png")
            Image.new("RGB", (160, 160), (120, 120, 120)).save(orig_dir / "monochrome.png")
            make_patterned_image(5003).save(aug_dir / "aug_scab.png")

            out_dir = root / "curated"
            report = curate.curate_dataset(
                skindisnet_manifest=manifest_path,
                output_dir=out_dir,
                external_dirs={"mendeley_scabies_v2": scab_root},
            )

            self.assertEqual(report["augmented_rejected"], 1)
            self.assertEqual(report["quality_rejected"], 2)
            self.assertEqual(report["per_class_split_counts"]["Scabies (SC)"]["train"], 2)

    def test_extra_class_spec_handles_windows_drive_paths(self):
        cls, src, lic, path = curate.parse_extra_class_spec("AD:derm_source:CC BY 4.0:C:\\Users\\Data\\AD_Folder")
        self.assertEqual(cls, "Atopic Dermatitis (AD)")
        self.assertEqual(src, "derm_source")
        self.assertEqual(lic, "CC BY 4.0")
        self.assertEqual(str(path), "C:\\Users\\Data\\AD_Folder")

    def test_round_robin_cap_and_atomic_force_and_export_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path, _ = write_mock_skindisnet_manifest(root)

            src_a = root / "src_a"
            src_b = root / "src_b"
            src_a.mkdir()
            src_b.mkdir()
            for i in range(4):
                make_patterned_image(7000 + i * 31).save(src_a / f"a_{i}.png")
                make_patterned_image(8000 + i * 37).save(src_b / f"b_{i}.png")

            out_dir = root / "curated_bundle"
            report = curate.curate_dataset(
                skindisnet_manifest=manifest_path,
                output_dir=out_dir,
                extra_class_specs=[
                    f"SD:source_a:CC BY 4.0:{src_a}",
                    f"SD:source_b:CC BY 4.0:{src_b}",
                ],
                max_external_per_class=4,
                seed=42,
                kaggle_username="mediscanuser",
            )

            self.assertEqual(report["capped_skipped"], 4)
            sd_sources = report["per_class_source_counts"]["Seborrheic Dermatitis (SD)"]
            self.assertEqual(sd_sources["source_a"], 2)
            self.assertEqual(sd_sources["source_b"], 2)
            self.assertFalse(report["clinical_approved"])
            self.assertIsNotNone(report["license_warning"])
            self.assertIn("CC BY-NC 4.0", report["license_warning"])

            manifest_csv = out_dir / "manifest.csv"
            self.assertTrue(manifest_csv.is_file())
            with manifest_csv.open(encoding="utf-8", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 22)
            self.assertEqual(
                list(rows[0].keys()),
                ["image_relpath", "split", "canonical_class", "source_dataset", "license_tag", "sha256", "dhash", "width", "height"],
            )

            kaggle_meta = json.loads((out_dir / "dataset-metadata.json").read_text(encoding="utf-8"))
            self.assertEqual(kaggle_meta["id"], "mediscanuser/curated-bundle")
            self.assertTrue(kaggle_meta["isPrivate"])
            self.assertGreaterEqual(len(kaggle_meta["title"]), 6)
            self.assertLessEqual(len(kaggle_meta["title"]), 50)

            for sample_name in (
                "mediscan_skin_6class_v1",
                "mediscan_skin_6class_v2_with_extremely_long_custom_suffix_name",
                "v2",
                "",
            ):
                formatted_title = curate.format_kaggle_title(sample_name)
                self.assertGreaterEqual(len(formatted_title), 6)
                self.assertLessEqual(len(formatted_title), 50)

            with self.assertRaises(FileExistsError):
                curate.curate_dataset(skindisnet_manifest=manifest_path, output_dir=out_dir)

            ghost_file = out_dir / "train" / "ghost_stale.jpg"
            ghost_file.write_bytes(b"stale")
            curate.curate_dataset(
                skindisnet_manifest=manifest_path,
                output_dir=out_dir,
                force=True,
            )
            self.assertFalse(ghost_file.exists())


if __name__ == "__main__":
    unittest.main()
