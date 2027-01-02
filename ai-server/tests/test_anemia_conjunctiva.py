"""Focused Phase 3 conjunctiva segmentation, split, ROI and endpoint tests (research-only)."""
from __future__ import annotations

import base64
import io
import json
import os
import sys
from pathlib import Path
from unittest import mock

import numpy as np
import pytest
import torch
from PIL import Image
from torch import nn
from fastapi.testclient import TestClient

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

import main  # noqa: E402
from anemia_research import conjunctiva as cj  # noqa: E402
from anemia_research import segmentation as seg  # noqa: E402
from anemia_research import conjunctiva_service as roi_service_module  # noqa: E402
from anemia_research.conjunctiva_service import (  # noqa: E402
    ConjunctivaRoi, ConjunctivaRoiError, ConjunctivaRoiService, roi_color_features,
)

AUTH = {"Authorization": "Bearer internal-dev-key", "X-Research-Input": "synthetic"}


def _rows():
    return [
        {"file_name": f"PAT_{pid:02d}_V{v}_{k}.png", "patient_id": f"PAT_{pid:02d}",
         "sha256": cj.sha256_bytes(f"{pid}-{v}-{k}".encode())}
        for pid in range(1, 5) for v in range(2) for k in range(2)
    ]


def _synthetic_pair(seed: int, size: int = 64):
    rng = np.random.default_rng(seed)
    image = np.full((size, size, 3), 30, dtype=np.uint8)
    x0, y0, x1, y1 = 18, 14, 46, 42
    image[y0:y1, x0:x1] = rng.integers(160, 240, (y1 - y0, x1 - x0, 3), dtype=np.uint8)
    mask = cj.rasterize_polygons((size, size), [[x0, y0, x1, y0, x1, y1, x0, y1]])
    return Image.fromarray(image, "RGB"), Image.fromarray(mask, "L")


def test_patient_grouping_no_leakage_and_deterministic_splits():
    rows = _rows()
    a = cj.patient_grouped_split(rows, seed=42)
    b = cj.patient_grouped_split(rows, seed=42)
    assert a["hashes"] == b["hashes"]
    assert sum(a["image_counts"].values()) == len(rows)
    seen = {}
    for name in cj.SPLIT_NAMES:
        for r in a["splits"][name]:
            assert r["patient_id"] not in seen or seen[r["patient_id"]] == name
            seen[r["patient_id"]] = name
    assert all(a["image_counts"][n] > 0 for n in cj.SPLIT_NAMES)
    assert all(a["patient_counts"][n] > 0 for n in cj.SPLIT_NAMES)


def test_duplicate_hash_conflict_quarantine(tmp_path):
    hashed = "a" * 64
    rows = [
        {"file_name": "PAT_0001_Visita1.png", "image_id": "1", "patient_id": "PAT_0001",
         "visit_number": "1", "visit_date": "2026-01-01", "width": "10", "height": "10",
         "hemoglobina_gdl": "12.5", "has_segmentation": "True", "sha256": hashed},
        {"file_name": "PAT_0001_Visita2.png", "image_id": "2", "patient_id": "PAT_0001",
         "visit_number": "2", "visit_date": "2026-02-01", "width": "10", "height": "10",
         "hemoglobina_gdl": "12.2", "has_segmentation": "False", "sha256": hashed},
    ]
    tables = cj.PeruTables(
        images=rows,
        visits=[{k: r[k] for k in ("patient_id", "visit_number", "visit_date", "hemoglobina_gdl")} for r in rows],
        coco={"images": [], "annotations": []},
        coco_images={},
        annotations={},
        conflicts={hashed: rows},
    )
    report = cj.conflict_records(tables)[0]
    assert report["different_visits"] and report["different_hb"]
    assert "quarantine" in report["action"]
    with pytest.raises(cj.ConjunctivaDataError):
        cj.patient_grouped_split(rows)


def test_coco_rasterization_and_image_mask_alignment():
    poly = [10.0, 5.0, 30.0, 5.0, 30.0, 15.0, 10.0, 15.0]
    ann = {"segmentation": [poly], "bbox": [10.0, 5.0, 20.0, 10.0], "area": 200.0, "category_id": 1}
    cj.validate_polygons(ann, 40, 20, "fixture.png")
    mask = cj.rasterize_polygons((40, 20), [poly])
    assert mask.shape == (20, 40)
    assert int((mask > 127).sum()) >= 190
    stats = cj.validate_mask(mask)
    assert 0.001 <= stats["foreground_fraction"] <= 0.60
    rgb, resized = cj.aligned_resize(Image.new("RGB", (40, 20)), mask, 32)
    assert rgb.size == (32, 32) and resized.shape == (32, 32)
    assert set(np.unique(resized)).issubset({0, 1})
    with pytest.raises(cj.ConjunctivaDataError):
        cj.aligned_resize(Image.new("RGB", (41, 20)), mask, 32)


def test_expanded_split_preserves_reserved_test_and_groups_new_patients():
    original_records = [
        {"file_name": f"PAT_{pid:02d}_V1.png", "patient_id": f"PAT_{pid:02d}",
         "sha256": cj.sha256_bytes(f"orig-{pid}".encode())}
        for pid in range(1, 10)
    ]
    original = cj.patient_grouped_split(original_records, seed=42)
    original_map = {r["patient_id"]: name for name in cj.SPLIT_NAMES for r in original["splits"][name]}
    test_patient = next(p for p, n in original_map.items() if n == "test")
    # Development acquisition never supplies reserved-test records, even by metadata.
    eligible = [dict(r) for r in original_records if r["patient_id"] != test_patient]
    train_patient = next(p for p, n in original_map.items() if n == "train")
    val_patient = next(p for p, n in original_map.items() if n == "validation")
    extra = [
        {"file_name": "extra_train_patient.png", "patient_id": train_patient,
         "sha256": cj.sha256_bytes(b"extra-train")},
        {"file_name": "extra_val_patient.png", "patient_id": val_patient,
         "sha256": cj.sha256_bytes(b"extra-val")},
    ]
    for i in range(8):
        extra.append({
            "file_name": f"new_{i}.png", "patient_id": f"NEW_{i:02d}",
            "sha256": cj.sha256_bytes(f"new-{i}".encode()),
        })
    eligible.extend(extra)
    first = cj.expanded_patient_grouped_split(original, eligible, seed=42, new_val_fraction=0.25)
    second = cj.expanded_patient_grouped_split(original, list(reversed(eligible)), seed=42, new_val_fraction=0.25)
    assert first["hashes"] == second["hashes"]
    assert first["hashes"]["test"] == original["hashes"]["test"]
    assert first["splits"]["test"] == original["splits"]["test"]
    assert {r["file_name"] for r in original["splits"]["train"]}.issubset(
        {r["file_name"] for r in first["splits"]["train"]}
    )
    assert {r["file_name"] for r in original["splits"]["validation"]}.issubset(
        {r["file_name"] for r in first["splits"]["validation"]}
    )
    by_name = {r["file_name"]: name for name in cj.SPLIT_NAMES for r in first["splits"][name]}
    assert by_name["extra_train_patient.png"] == "train"
    assert by_name["extra_val_patient.png"] == "validation"
    assert first["protocol"]["new_patient_assignment"]["new_validation_patients"]
    test_new = {"file_name": "new_test_patient.png", "patient_id": test_patient,
                "sha256": cj.sha256_bytes(b"new-test")}
    with pytest.raises(cj.ConjunctivaDataError):
        cj.expanded_patient_grouped_split(original, eligible + [test_new], seed=42)
    duplicate = dict(extra[0])
    duplicate["file_name"] = "duplicate_hash.png"
    with pytest.raises(cj.ConjunctivaDataError):
        cj.expanded_patient_grouped_split(original, eligible + [duplicate], seed=42)


def test_manual_polygon_roi_matches_preprocess_colour_contract():
    from anemia_research import conjunctiva_roi_eval as roi_eval
    from anemia_research.models import preprocess

    image, mask_img = _synthetic_pair(31, size=96)
    mask = np.asarray(mask_img)
    manual = roi_eval.manual_roi_from_polygon(
        image, mask, image_sha256=cj.sha256_bytes(image.tobytes())
    )
    assert manual.mask.size == image.size
    assert manual.crop.size == (manual.bbox[2] - manual.bbox[0], manual.bbox[3] - manual.bbox[1])
    features = roi_color_features(manual)
    _, color = preprocess(roi_service_module.masked_crop(manual))
    assert np.allclose(features, color.tolist(), atol=1e-6)
    assert len(features) == 8 and all(np.isfinite(features))


def test_near_duplicate_flags_without_auto_exclusion():
    rng = np.random.default_rng(21)
    base = Image.fromarray(rng.integers(0, 255, (64, 64, 3), dtype=np.uint8), "RGB")
    same = base.copy()
    other = Image.fromarray(rng.integers(0, 255, (64, 64, 3), dtype=np.uint8), "RGB")
    records = [
        {"file_name": "a.png", "patient_id": "PAT_1", "sha256": "a" * 64, "split": "train"},
        {"file_name": "b.png", "patient_id": "PAT_2", "sha256": "b" * 64, "split": "validation"},
        {"file_name": "c.png", "patient_id": "PAT_3", "sha256": "c" * 64, "split": "train"},
    ]
    fps = {}
    for name, image in (("a.png", base), ("b.png", same), ("c.png", other)):
        phash, pixel_sha = cj.image_phash_and_pixel_hash(image)
        fps[name] = {"phash": phash, "pixel_sha256": pixel_sha}
    audit = cj.near_duplicate_candidates(records, fps, radius=4)
    assert audit["exact_pixel_duplicate_groups"] == [["a.png", "b.png"]]
    pair = audit["near_duplicate_pairs"][0]
    assert pair["left"] in {"a.png", "b.png"} and pair["right"] in {"a.png", "b.png"}
    assert "not_auto_excluded" in pair["action"]
    assert audit["cross_split_near_duplicate_pairs"]


def test_tversky_loss_and_oversegmentation_metrics():
    target = torch.zeros((1, 1, 32, 32))
    target[:, :, 8:16, 8:16] = 1.0
    good_logits = torch.where(target > 0, torch.tensor(8.0), torch.tensor(-8.0))
    assert float(seg.segmentation_loss(good_logits, target, loss_name="bce_tversky")) < 0.1
    bad_logits = torch.where(target > 0, torch.tensor(-8.0), torch.tensor(8.0))
    with pytest.raises(ValueError):
        seg.segmentation_loss(good_logits, target, loss_name="unknown")
    assert float(seg.segmentation_loss(bad_logits, target, loss_name="bce_tversky")) > 0.5
    pred = np.zeros((64, 64), dtype=np.uint8)
    gt = np.zeros((64, 64), dtype=np.uint8)
    gt[20:40, 20:40] = 255
    pred[20:40, 20:40] = 255
    pred[20:40, 40:60] = 255
    base = seg.binary_metrics(pred, gt)
    over = seg.oversegmentation_metrics(pred, gt, boundary_radius=3)
    assert base["area_ratio"] == 2.0
    assert over["far_fp_pixels"] > 0
    assert 0.0 < over["far_fp_fraction_of_prediction"] < 1.0


def test_empty_mask_and_metric_edge_cases():
    empty = np.zeros((32, 32), dtype=np.uint8)
    with pytest.raises(cj.ConjunctivaDataError):
        cj.validate_mask(empty)
    metrics = seg.binary_metrics(empty, empty)
    assert metrics["empty_prediction"] == 1 and metrics["dice"] == 0.0
    target = np.zeros((32, 32), dtype=np.uint8)
    target[8:24, 8:24] = 255
    missed = seg.binary_metrics(empty, target)
    assert missed["recall"] == 0.0 and missed["fn"] == 16 * 16


def test_training_evaluation_and_safe_checkpoint_loading(tmp_path):
    examples = [
        seg.TrainingExample(f"synthetic_{i}.png", *_synthetic_pair(i))
        for i in range(6)
    ]
    val = examples[4:]
    res = seg.train_segmentation(
        examples[:4], val, tmp_path / "run",
        encoder_weights=None, seed=42, size=64, epochs=2, batch_size=2,
    )
    assert res.checkpoint.is_file()
    assert res.metadata["clinical_approved"] is False
    digest = res.metadata["checkpoint_sha256"]
    assert cj.sha256_file(res.checkpoint) == digest
    model, meta = seg.load_segmentation_model(res.checkpoint, expected_sha256=digest)
    assert meta["loaded_sha256"] == digest
    with pytest.raises(seg.ConjunctivaSegmentationError):
        seg.load_segmentation_model(res.checkpoint, expected_sha256="0" * 64)
    bad = tmp_path / "bad.pt"
    bad.write_bytes(b"not a torch checkpoint")
    with pytest.raises(seg.ConjunctivaSegmentationError):
        seg.load_segmentation_model(bad)
    ev = seg.evaluate_segmentation(model, val, tmp_path / "eval", size=64, save_overlays=True)
    assert ev["count"] == 2 and ev["latency_ms_mean"] > 0
    assert 0.0 <= ev["mean_dice"] <= 1.0 and 0.0 <= ev["mean_iou"] <= 1.0
    assert len(list((tmp_path / "eval/overlays").glob("*.png"))) == 2


class _CenterRectangleModel(nn.Module):
    def forward(self, x):
        h, w = x.shape[-2:]
        logits = torch.full((x.shape[0], 1, h, w), -6.0)
        logits[:, :, int(h * 0.3):int(h * 0.7), int(w * 0.3):int(w * 0.7)] = 6.0
        return logits


def _make_roi_service(tmp_path):
    ckpt = tmp_path / "roi.pt"
    ckpt.write_bytes(b"research checkpoint fixture")
    meta = {
        "architecture": seg.ARCHITECTURE,
        "checkpoint_sha256": cj.sha256_file(ckpt),
        "research_only": True,
        "clinical_approved": False,
    }
    with mock.patch.object(roi_service_module, "load_segmentation_model", return_value=(_CenterRectangleModel(), meta)):
        return ConjunctivaRoiService(ckpt), meta["checkpoint_sha256"]


def test_roi_extraction_and_safe_failures(tmp_path):
    service, digest = _make_roi_service(tmp_path)
    rng = np.random.default_rng(7)
    arr = rng.integers(40, 230, (128, 128, 3), dtype=np.uint8)
    raw = io.BytesIO()
    Image.fromarray(arr, "RGB").save(raw, format="PNG")
    roi = service.extract_roi(raw.getvalue())
    assert isinstance(roi, ConjunctivaRoi)
    assert roi.model_sha256 == digest and roi.research_only and not roi.clinical_approved
    assert roi.bbox[0] >= 0 and roi.bbox[2] <= 128 and roi.crop_size[0] <= 1024
    prov = roi.provenance()
    assert not any(k in prov for k in (
        "hb_g_dl", "hemoglobin", "predicted_hb", "anaemia_label", "diagnosis", "advice"
    ))
    assert len(roi_color_features(roi)) == 8
    assert all(np.isfinite(roi_color_features(roi)))
    with pytest.raises(ConjunctivaRoiError):
        service.extract_roi(b"corrupt bytes")
    with pytest.raises(ConjunctivaRoiError):
        service.extract_roi(Image.new("RGB", (8, 8)))
    blank = io.BytesIO()
    Image.new("RGB", (128, 128), (10, 10, 10)).save(blank, format="PNG")
    with mock.patch.object(seg, "predict_probability", return_value=np.zeros((128, 128), dtype=np.float32)):
        with pytest.raises(ConjunctivaRoiError):
            service.extract_roi(blank.getvalue())


def test_roi_color_features_with_offset_bbox_and_resized_crop(tmp_path):
    service, _ = _make_roi_service(tmp_path)
    rng = np.random.default_rng(13)
    arr = rng.integers(40, 230, (128, 128, 3), dtype=np.uint8)
    raw = io.BytesIO()
    Image.fromarray(arr, "RGB").save(raw, format="PNG")
    roi = service.extract_roi(raw.getvalue())
    assert roi.bbox[0] > 0 and roi.bbox[1] > 0
    feats = roi_color_features(roi)
    assert len(feats) == 8 and all(np.isfinite(feats))
    masked = roi_service_module.masked_crop(roi)
    assert masked.size == roi.crop.size
    mask_arr = np.asarray(roi.mask.convert("L"))
    x0, y0, x1, y1 = roi.bbox
    local = mask_arr[y0:y1, x0:x1] > 127
    if local.shape != (roi.crop.height, roi.crop.width):
        local = np.asarray(Image.fromarray(local.astype(np.uint8) * 255, "L").resize(
            roi.crop.size, Image.Resampling.NEAREST
        )) > 127
    assert int((np.asarray(masked) == 0).all(axis=2)[~local].sum()) == int((~local).sum())
    # Checkpoint metadata size must control ROI inference when no explicit size is passed.
    meta = {
        "architecture": seg.ARCHITECTURE,
        "checkpoint_sha256": service.model_sha256,
        "size": 384,
        "research_only": True,
        "clinical_approved": False,
    }
    with mock.patch.object(roi_service_module, "load_segmentation_model", return_value=(_CenterRectangleModel(), meta)):
        sized = ConjunctivaRoiService(tmp_path / "roi.pt")
    assert sized.size == 384


def test_real_trained_checkpoint_roi_and_reserved_split():
    root_env = os.getenv("MEDISCAN_ANEMIA_EXPERIMENT_ROOT")
    if not root_env:
        pytest.skip("MEDISCAN_ANEMIA_EXPERIMENT_ROOT not set")
    phase = Path(root_env) / "phase3-v1"
    ckpt = phase / "run1/best.pt"
    encoder = phase / "encoder_mobilenet_v3_small.pth"
    if not (ckpt.is_file() and encoder.is_file()):
        pytest.skip("no trained checkpoint yet")
    result = json.loads((phase / "results.json").read_text())
    assert result["training"]["research_only"] is True
    assert result["training"]["clinical_approved"] is False
    service = ConjunctivaRoiService(
        ckpt, expected_sha256=result["training"]["checkpoint_sha256"],
        encoder_weights=encoder,
    )
    from anemia_research.peru_expand import PINS
    assert cj.sha256_file(phase/"splits/splits.json") == PINS[0]
    manifest = cj.load_split_manifest(phase / "splits/splits.json")
    reserved = {r["file_name"] for r in manifest["splits"]["test"]}
    assert reserved and reserved.isdisjoint({r["file_name"] for r in manifest["splits"]["train"]})
    first = manifest["splits"]["validation"][0]["file_name"]
    roi = service.extract_roi((phase / "images_raw" / first).read_bytes())
    assert roi.bbox[2] <= roi.input_size[0] and roi.bbox[3] <= roi.input_size[1]
    assert roi.model_sha256 == result["training"]["checkpoint_sha256"]
    assert len(roi_color_features(roi)) == 8


def test_fastapi_research_roi_endpoint_fail_closed_and_ready(tmp_path):
    client = TestClient(main.app)
    previous = getattr(main.app.state, "anemia_conjunctiva_roi", None)
    try:
        main.app.state.anemia_conjunctiva_roi = None
        assert client.get("/api/v1/research/anemia/conjunctiva-roi/status").status_code in (401, 403)
        status = client.get("/api/v1/research/anemia/conjunctiva-roi/status", headers=AUTH)
        assert status.status_code == 200 and status.json()["ready"] is False
        rng = np.random.default_rng(11)
        arr = rng.integers(40, 230, (128, 128, 3), dtype=np.uint8)
        png = io.BytesIO()
        Image.fromarray(arr, "RGB").save(png, format="PNG")
        r = client.post(
            "/api/v1/research/anemia/conjunctiva-roi", headers=AUTH,
            files={"image": ("fixture.png", png.getvalue(), "image/png")},
        )
        assert r.status_code == 503
        service, _ = _make_roi_service(tmp_path)
        main.app.state.anemia_conjunctiva_roi = service
        assert client.get("/api/v1/research/anemia/conjunctiva-roi/status", headers=AUTH).json()["ready"] is True
        url="/api/v1/research/anemia/conjunctiva-roi"
        assert client.post(url,files={"image":("a.png",b"bad","image/png")}).status_code in (401,403)
        assert client.post(url,headers=AUTH|{"Content-Length":str(12*1024*1024)},content=b"x").status_code==413
        assert client.post(url,headers=AUTH,files={"wrong":("x",b"x","image/png")}).status_code==422
        ok = client.post(
            "/api/v1/research/anemia/conjunctiva-roi", headers=AUTH,
            files={"image": ("fixture.png", png.getvalue(), "image/png")},
        )
        assert ok.status_code == 200
        assert ok.headers["Cache-Control"]=="no-store"
        body = ok.json()
        assert body["research_only"] is True and body["clinical_approved"] is False
        assert body["provenance"]["image_sha256"] == cj.sha256_bytes(png.getvalue())
        summary = client.post(
            url + "?summary=true", headers=AUTH,
            files={"image": ("fixture.png", png.getvalue(), "image/png")},
        )
        assert summary.status_code == 200
        assert summary.json() == {
            "research_only": True, "clinical_approved": False,
            "input_size": body["provenance"]["input_size"], "bbox": body["provenance"]["bbox"],
            "foreground_fraction": body["provenance"]["foreground_fraction"],
            "checkpoint_sha256": body["provenance"]["model_sha256"],
        }
        decoded = Image.open(io.BytesIO(base64.b64decode(body["crop_png_base64"])))
        assert decoded.width > 0 and decoded.height > 0
        bad_type = client.post(
            "/api/v1/research/anemia/conjunctiva-roi", headers=AUTH,
            files={"image": ("fixture.gif", b"GIF89a", "image/gif")},
        )
        assert bad_type.status_code == 415
        corrupt = client.post(
            "/api/v1/research/anemia/conjunctiva-roi", headers=AUTH,
            files={"image": ("bad.png", b"not a png", "image/png")},
        )
        assert corrupt.status_code == 422
    finally:
        if previous is None:
            if hasattr(main.app.state, "anemia_conjunctiva_roi"):
                delattr(main.app.state, "anemia_conjunctiva_roi")
        else:
            main.app.state.anemia_conjunctiva_roi = previous


def test_real_acquired_peruvian_fixture_if_present():
    root_env = os.getenv("MEDISCAN_ANEMIA_EXPERIMENT_ROOT")
    if not root_env:
        pytest.skip("MEDISCAN_ANEMIA_EXPERIMENT_ROOT not set")
    root = Path(root_env)
    phase = root / "phase3-v1"
    manifest = phase / "splits/splits.json"
    if not manifest.is_file():
        pytest.skip("no acquisition manifest yet")
    from anemia_research.peru_expand import PINS
    assert cj.sha256_file(manifest) == PINS[0]
    verified = cj.load_split_manifest(manifest)["splits"]["train"]
    if not verified:
        pytest.skip("no acquired images yet")
    tables = cj.load_tables(root / "phase2-v1/peru-metadata1")
    rec = next(r for r in tables.images if r["file_name"] == verified[0]["file_name"])
    raw = (phase / "images_raw" / rec["file_name"]).read_bytes()
    info = cj.verify_record(rec, raw, tables)
    assert info["sha256"] == rec["sha256"].lower()
    assert info["has_segmentation"] and info["polygon_count"] >= 3
    ann = tables.annotations[info["image_id"]]
    with Image.open(phase / "images_raw" / rec["file_name"]) as im:
        mask = cj.rasterize_polygons(im.size, ann["segmentation"])
        assert mask.shape == (info["height"], info["width"])
        assert cj.validate_mask(mask)["foreground_fraction"] > 0
        rgb, small = cj.aligned_resize(im, mask, 128)
        assert rgb.size == (128, 128) and small.shape == (128, 128)
