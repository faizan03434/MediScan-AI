"""Synthetic Phase 3C linkage, ROI and paired statistical checks."""

from unittest.mock import patch
import numpy as np
import pytest
from PIL import Image

from anemia_research import phase3c_roi_hb_pipeline as pipeline
from anemia_research.conjunctiva_roi_eval import manual_roi_from_polygon
from anemia_research.conjunctiva_service import roi_color_features
from anemia_research.segmentation import (
    load_segmentation_model,
    ConjunctivaSegmentationError,
)


def test_color_and_manual_mask():
    arr = np.zeros((16, 16, 3), dtype=np.uint8)
    arr[:8] = [150, 80, 40]
    arr[8:] = 255
    mask = np.zeros((16, 16), bool)
    mask[:8] = True
    image = Image.fromarray(arr)
    expected = np.array([150, 80, 40, 0, 0, 0, 70, 150 / 270 * 255]) / 255
    for variant in (mask, mask.astype("uint8"), mask.astype("uint8") * 255):
        np.testing.assert_allclose(
            pipeline._color_from_mask(image, variant), expected, atol=1e-5
        )
        roi = manual_roi_from_polygon(image, variant, image_sha256="synthetic")
        np.testing.assert_allclose(roi_color_features(roi), expected, atol=1e-5)
    assert pipeline._color_from_mask(image, mask & False) is None
    for bad in (
        None,
        mask[:1],
        np.full(mask.shape, np.nan),
        np.full(mask.shape, 3, np.uint8),
    ):
        with pytest.raises(ValueError):
            pipeline._color_from_mask(image, bad)
        with pytest.raises(ValueError):
            manual_roi_from_polygon(image, bad, image_sha256="synthetic")


def sample(name, pid="a", shift=1):
    return dict(
        file_name=name,
        patient_id=pid,
        linked_hb_g_dl=11,
        split="validation",
        dice=0.8,
        hb_head_predictions={
            s: dict(manual_hb_g_dl=11 + shift, predicted_hb_g_dl=11 - shift * i)
            for i, s in enumerate(pipeline.HEADS, 1)
        },
    )


def rejected():
    return dict(
        file_name="failed",
        patient_id="c",
        linked_hb_g_dl=9,
        split="validation",
        predicted_roi_error="empty",
    )


def test_paired_denominators():
    stats = pipeline.aggregate(
        [sample("x"), sample("y"), sample("z", "b", 4), rejected()]
    )
    assert (
        stats["validation_images"],
        stats["validation_patients"],
        stats["accepted_patients"],
    ) == (4, 3, 2)
    assert (stats["n_roi_compared"], stats["roi_failures"], stats["n_hb_compared"]) == (
        3,
        1,
        6,
    )
    assert stats["mean_dice"] == pytest.approx(0.8)
    assert stats["change_in_mae_g_dl"] == 1
    assert stats["mean_abs_predicted_minus_manual_hb_g_dl"] == 5
    india = stats["by_head_g_dl"]["India"]
    assert india["manual_mae"] == 2 and india["patient_macro_manual_mae"] == 2.5
    assert india["by_reference_g_dl"]["<10"]["automatic_mae"] is None
    assert stats["by_head_g_dl"]["Italy"]["automatic_mae"] == 4
    assert pipeline.aggregate([rejected()])["mean_dice"] is None
    with pytest.raises(ValueError):
        pipeline.aggregate([sample("x"), sample("x", "b")])


@pytest.mark.parametrize(
    "bad",
    [
        dict(dice=None),
        dict(split="test"),
        dict(predicted_roi_error="failed"),
        dict(hb_head_predictions={}),
        dict(linked_hb_g_dl=float("nan")),
        dict(patient_id=""),
    ],
)
def test_invalid_comparison(bad):
    with pytest.raises(ValueError):
        pipeline.aggregate([sample("x") | bad])


def test_linkage():
    row = dict(group=0, split="validation")
    ref = dict(
        patient_id="unit",
        file_name="image",
        sha256="abc",
        image_id="1",
        split="validation",
    )
    source = ref | dict(visit_number="1", visit_date="today", hemoglobina_gdl="11")

    def link(rows=[row], records=[ref], metadata=[source], visits=[source]):
        return pipeline._link(rows, records, metadata, visits)

    assert link() == {"image": 11}
    for change in (
        dict(rows=[row | dict(group=1)]),
        dict(records=[ref | dict(split="train")]),
        dict(metadata=[source | dict(sha256="xyz")]),
        dict(metadata=[source] * 2),
        dict(visits=[]),
        dict(visits=[source] * 2),
        dict(visits=[source | dict(hemoglobina_gdl="12")]),
    ):
        with pytest.raises(ValueError):
            link(**change)


def test_pin_checked_before_loading(tmp_path):
    checkpoint = tmp_path / "untrusted.pt"
    checkpoint.write_bytes(b"not weights")
    with patch("torch.load") as load:
        for bad in (None, "0" * 64):
            with pytest.raises(ConjunctivaSegmentationError):
                load_segmentation_model(checkpoint, bad)
        load.assert_not_called()


@pytest.mark.parametrize(
    "strong,pin,enabled",
    [(False, True, False), (True, False, False), (True, True, True)],
)
def test_roi_startup_gate(monkeypatch, tmp_path, strong, pin, enabled):
    from fastapi.testclient import TestClient
    import main
    from config import Settings

    key = "k" * 48 if strong else "internal-dev-key"
    options = Settings(
        _env_file=None,
        api_key=key,
        models_dir=str(tmp_path),
        environment="development",
        five_class_skin_checkpoint_path="",
        anemia_conjunctiva_checkpoint_path="synthetic.pt",
        anemia_conjunctiva_checkpoint_sha256="b" * 64 if pin else "",
    )
    monkeypatch.setattr(main, "get_settings", lambda: options)
    monkeypatch.setattr(main.app.state, "anemia_conjunctiva_roi", None, raising=False)
    with patch("anemia_research.conjunctiva_service.ConjunctivaRoiService") as factory:
        with TestClient(main.app):
            assert bool(factory.called) is enabled
            assert (main.app.state.anemia_conjunctiva_roi is not None) is enabled
            if enabled:
                assert factory.call_args.kwargs["expected_sha256"] == "b" * 64
