import csv
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from torch import nn

AI_SERVER_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = AI_SERVER_ROOT / "training" / "train_skin_v4_twostage.py"


def load_v4_module():
    spec = importlib.util.spec_from_file_location("train_skin_v4_twostage", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def make_synthetic_image(path: Path, seed: int) -> str:
    rng = np.random.default_rng(seed)
    arr = rng.integers(20, 235, size=(144, 144, 3), dtype=np.uint8)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(arr, mode="RGB").save(path, format="JPEG", quality=92)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_synthetic_fixture(root: Path, v4, omit_one_json_sha: bool = False):
    skin_root = root / "skindisnet"
    curated_root = root / "curated"
    classes = list(v4.CANONICAL_CLASSES)
    manifest_records = []
    meta_rows = []
    curated_rows = []

    seed_counter = 100
    for split_idx, split in enumerate(("train", "val", "test")):
        for cls_idx, cls in enumerate(classes):
            seed_counter += 1
            folder = f"folder_{cls_idx}"
            image_id = f"{split}_{cls_idx}"
            rel_raw = f"raw/SkinDisNet_3/Processed/{folder}/{image_id}.jpg"
            raw_path = skin_root / rel_raw
            raw_sha = make_synthetic_image(raw_path, seed_counter)

            exported_rel = f"{split}/{cls}/skindisnet_{raw_sha[:16]}.jpg"
            exported_path = curated_root / exported_rel
            exported_path.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(raw_path) as img:
                img.convert("RGB").save(exported_path, format="JPEG", quality=85)

            rec = {
                "path": rel_raw,
                "label": cls,
                "split": split,
                "patient_group": f"pg_{split}_{cls_idx}",
            }
            if not (omit_one_json_sha and split == "train" and cls_idx == 0):
                rec["sha256"] = raw_sha
            manifest_records.append(rec)

            age_val = str(20 + cls_idx * 5) if split == "train" else "99"
            loc_val = f"Arm_{cls_idx}" if split == "train" else "ScalpOnlyInHoldout"
            meta_rows.append({
                "Folder_name": folder,
                "Image_id": image_id,
                "Age": age_val,
                "Sex": "M" if cls_idx % 2 == 0 else "F",
                "Leision_location": loc_val,
            })

            curated_rows.append({
                "image_relpath": exported_rel,
                "split": split,
                "canonical_class": cls,
                "source_dataset": "skindisnet",
                "license_tag": "CC BY-NC 4.0",
                "sha256": raw_sha,
                "dhash": "0" * 16,
                "width": "144",
                "height": "144",
            })

            if split == "train":
                seed_counter += 1
                ext_rel = f"train/{cls}/ext_src_{seed_counter}.jpg"
                ext_sha = make_synthetic_image(curated_root / ext_rel, seed_counter)
                curated_rows.append({
                    "image_relpath": ext_rel,
                    "split": "train",
                    "canonical_class": cls,
                    "source_dataset": "figshare_ringworm_scabies",
                    "license_tag": "CC BY 4.0",
                    "sha256": ext_sha,
                    "dhash": "1" * 16,
                    "width": "144",
                    "height": "144",
                })

    skin_manifest_path = skin_root / "research_patient_manifest.json"
    skin_manifest_path.write_text(
        json.dumps({"clinical_ready": False, "patient_mapping_complete": True, "records": manifest_records}),
        encoding="utf-8",
    )

    csv_path = skin_root / "raw/SkinDisNet_3/SkinDisNet_Metadata.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["Folder_name", "Image_id", "Age", "Sex", "Leision_location"])
        writer.writeheader()
        writer.writerows(meta_rows)

    curated_csv = curated_root / "manifest.csv"
    with curated_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["image_relpath", "split", "canonical_class", "source_dataset", "license_tag", "sha256", "dhash", "width", "height"],
        )
        writer.writeheader()
        writer.writerows(curated_rows)

    return curated_root, skin_manifest_path, csv_path


class DummyConvNeXtBackbone(nn.Module):
    def __init__(self) -> None:
        super().__init__()
        self.num_features = 8
        self.stem = nn.Sequential(nn.Conv2d(3, 4, 3, padding=1), nn.BatchNorm2d(4))
        self.stages = nn.Sequential(
            nn.Sequential(nn.Conv2d(4, 4, 3, padding=1), nn.BatchNorm2d(4)),
            nn.Sequential(nn.Conv2d(4, 4, 3, padding=1), nn.BatchNorm2d(4)),
            nn.Sequential(nn.Conv2d(4, 8, 3, padding=1), nn.BatchNorm2d(8)),
            nn.Sequential(nn.Conv2d(8, 8, 3, padding=1), nn.BatchNorm2d(8)),
        )
        self.head = nn.Identity()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = self.stem(x)
        x = self.stages(x)
        return x.mean(dim=(2, 3))


class TestTrainSkinV4TwoStage(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.v4 = load_v4_module()

    def test_sha256_join_with_fallback_and_train_only_preprocessor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            curated_root, skin_manifest, csv_path = build_synthetic_fixture(Path(tmp), self.v4, omit_one_json_sha=True)
            curated_splits = self.v4.load_curated_manifest(curated_root)
            self.assertEqual(len(curated_splits["train"]), 12)
            self.assertEqual(len(curated_splits["val"]), 6)
            self.assertEqual(len(curated_splits["test"]), 6)

            meta_lookup, _ = self.v4.load_metadata_lookup(csv_path)
            sha_index = self.v4.build_skindisnet_sha256_index(skin_manifest, meta_lookup)
            self.assertEqual(len(sha_index), 18)

            stage2_splits = self.v4.join_skindisnet_splits(curated_splits, sha_index)
            self.assertEqual(len(stage2_splits["train"]), 6)
            self.assertTrue(all(r["source_dataset"] == "skindisnet" for r in stage2_splits["train"]))

            encoded, spec = self.v4.fit_and_transform_metadata(stage2_splits)
            self.assertEqual(spec["fitted_on_split"], "skindisnet_train")
            self.assertAlmostEqual(spec["age_median"], 32.5, places=4)
            self.assertNotIn("ScalpOnlyInHoldout", spec["leision_location_categories"])
            self.assertEqual(encoded["train"].shape[0], 6)
            self.assertEqual(encoded["val"].shape[1], spec["meta_dim"])
            self.assertEqual(encoded["test"].shape[1], spec["meta_dim"])

    def test_rejects_sha_and_patient_and_source_leakage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            curated_root, skin_manifest, csv_path = build_synthetic_fixture(Path(tmp), self.v4)
            curated_splits = self.v4.load_curated_manifest(curated_root)
            meta_lookup, _ = self.v4.load_metadata_lookup(csv_path)
            sha_index = self.v4.build_skindisnet_sha256_index(skin_manifest, meta_lookup)

            bad_sha_splits = {k: [dict(r) for r in v] for k, v in curated_splits.items()}
            bad_sha_splits["train"][0]["sha256"] = bad_sha_splits["test"][0]["sha256"]
            with self.assertRaisesRegex(ValueError, "SHA-256 leakage"):
                self.v4.verify_curated_splits(bad_sha_splits)

            bad_src_splits = {k: [dict(r) for r in v] for k, v in curated_splits.items()}
            bad_src_splits["val"][0]["source_dataset"] = "figshare_ringworm_scabies"
            with self.assertRaisesRegex(ValueError, "non-SkinDisNet"):
                self.v4.verify_curated_splits(bad_src_splits)

            bad_patient_index = {k: dict(v) for k, v in sha_index.items()}
            test_sha = curated_splits["test"][0]["sha256"]
            train_skin_sha = [r["sha256"] for r in curated_splits["train"] if r["source_dataset"] == "skindisnet"][0]
            bad_patient_index[test_sha]["patient_group"] = bad_patient_index[train_skin_sha]["patient_group"]
            with self.assertRaisesRegex(ValueError, "Patient leakage"):
                self.v4.join_skindisnet_splits(curated_splits, bad_patient_index)

            bad_split_index = {k: dict(v) for k, v in sha_index.items()}
            bad_split_index[test_sha]["split"] = "val"
            with self.assertRaisesRegex(ValueError, "Split mismatch"):
                self.v4.join_skindisnet_splits(curated_splits, bad_split_index)

    def test_freeze_policy_eval_mode_zero_meta_ablation_and_output_guard(self) -> None:
        backbone = DummyConvNeXtBackbone()
        unfrozen_params, frozen_modules = self.v4.freeze_early_backbone_stages(backbone)
        self.assertGreater(len(unfrozen_params), 0)
        self.assertEqual(len(frozen_modules), 3)
        self.assertFalse(any(p.requires_grad for p in backbone.stem.parameters()))
        self.assertFalse(any(p.requires_grad for p in backbone.stages[0].parameters()))
        self.assertFalse(any(p.requires_grad for p in backbone.stages[1].parameters()))
        self.assertTrue(all(p.requires_grad for p in backbone.stages[2].parameters()))
        self.assertTrue(all(p.requires_grad for p in backbone.stages[3].parameters()))

        self.v4.set_train_mode_with_frozen_eval(backbone, frozen_modules)
        self.assertFalse(backbone.stem.training)
        self.assertFalse(backbone.stages[0].training)
        self.assertFalse(backbone.stages[1].training)
        self.assertTrue(backbone.stages[2].training)
        self.assertTrue(backbone.stages[3].training)

        net = self.v4.SkinMultimodalNet.__new__(self.v4.SkinMultimodalNet)
        nn.Module.__init__(net)
        net.backbone = backbone
        net.visual_dim = backbone.num_features
        net.meta_dim = 5
        net.meta_dropout = 0.5
        net.meta_mlp = nn.Sequential(nn.Linear(5, 64), nn.LayerNorm(64), nn.GELU(), nn.Dropout(0.2), nn.Linear(64, 64))
        net.fusion_head = nn.Sequential(nn.Dropout(0.4), nn.Linear(backbone.num_features + 64, 6))
        net.eval()

        imgs = torch.randn(2, 3, 16, 16)
        meta_a = torch.randn(2, 5) * 10.0
        meta_b = torch.zeros(2, 5)
        no_meta = torch.zeros(2, dtype=torch.bool)
        with torch.no_grad():
            logits_a = net(imgs, meta_a, no_meta)
            logits_b = net(imgs, meta_b, no_meta)
        self.assertTrue(torch.allclose(logits_a, logits_b, atol=1e-6))

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "run_out"
            out_dir.mkdir()
            (out_dir / "weights.pt").write_bytes(b"stub")
            with self.assertRaisesRegex(ValueError, "already contains weights.pt"):
                self.v4.check_output_dir(out_dir)


if __name__ == "__main__":
    unittest.main()
