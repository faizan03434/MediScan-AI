"""Synthetic wound research tests. No private inputs."""

from dataclasses import replace
import io
from unittest.mock import patch
import numpy as np
from PIL import Image, ImageDraw
import pytest
import torch
from fastapi.testclient import TestClient
from main import app
from config import Settings
from routers import wound
from wound_research.measurement import Reference, frame_id, measure, summarize
from wound_research.model import CONTRACT, WoundUNet, load, digest, segment, tensor
from wound_research.data import qualify
from wound_research.experiment import overlap


def fixture():
    im = Image.new("RGB", (200, 150), "white")
    ImageDraw.Draw(im).ellipse((24, 24, 104, 104), fill="black")
    mask = np.zeros((150, 200), bool)
    mask[25:65, 120:160] = True
    return im, mask, Reference(frame_id(im), 64, 64, 80, 80, 25, "mm", True)


def test_phantom():
    im, mask, ref = fixture()
    assert measure(im, mask)["area_cm2"] is None
    stats = measure(im, mask, ref)
    assert stats["area_px"] == 1600
    assert stats["pixels_per_cm"] == 32
    assert stats["area_cm2"] == pytest.approx(1.5625)
    assert measure(im, mask, replace(ref, diameter=2.5, unit="cm")) == stats
    for args in [
        dict(same_plane_verified=False),
        dict(diameter=-1),
        dict(unit="inch"),
        dict(diameter=float("nan")),
        dict(center_y=1),
        dict(center_x=130),
        dict(diameter_y_px=64),
        dict(rgb_sha256="wrong"),
        dict(diameter=True),
    ]:
        out = measure(im, mask, replace(ref, **args))
        assert out["area_cm2"] is None and out["status"] == "uncalibrated"
    blank = Image.new("RGB", im.size)
    assert (
        measure(blank, mask, replace(ref, rgb_sha256=frame_id(blank)))["area_cm2"]
        is None
    )
    mask[64, 64] = True
    assert measure(im, mask, ref)["area_cm2"] is None
    mask[0, 0] = True
    assert summarize(mask)["mask_status"] == "border_contact"
    assert summarize(mask & False)["mask_status"] == "empty"
    with pytest.raises(ValueError):
        summarize(mask.astype("uint8"))
    with pytest.raises(ValueError):
        measure(im, mask[1:], ref)


def test_duplicate_quarantine():
    def row(rgb, split="train", label="x", phash=0):
        return dict(rgb=rgb, split=split, label=label, receipt=rgb, phash=phash)

    kept, bad, links = qualify(
        [
            row("a"),
            row("a", "val"),
            row("b"),
            row("b", label="bad"),
            row("c"),
            row("d", "val", phash=1),
            row("blocked"),
            row("good", phash=1023),
        ],
        {"blocked"},
    )
    assert [r["rgb"] for r in kept] == ["good"]
    assert links == 1 and bad == dict(
        cross_split_pixels=2,
        conflicting_masks=2,
        test_member_match=1,
        near_cross_split=2,
        exact_copies=0,
    )


def test_native_metrics():
    p = np.array([[True, True], [False, False]])
    y = p.T
    assert overlap(p, y)["dice"] == 0.5
    assert overlap(p, y)["iou"] == pytest.approx(1 / 3)
    assert overlap(p & False, y)["dice"] == 0
    with pytest.raises(ValueError):
        overlap(p, y[:1])


def test_pinned_checkpoint(tmp_path):
    path = tmp_path / "test.pt"
    obj = dict(
        state=WoundUNet().state_dict(), manifest="a" * 64, epoch=1, contract=CONTRACT
    )
    torch.save(obj, path)
    pin = digest(path.read_bytes())
    with patch("torch.load") as loader:
        with pytest.raises(ValueError):
            load(path, "0" * 64)
        loader.assert_not_called()
    model = load(path, pin)
    im, mask, _ = fixture()
    assert tensor(im).shape == (3, 96, 96)
    assert segment(model, im).shape == mask.shape
    with pytest.raises(ValueError):
        load(path, pin, "0" * 64)
    for contract in [
        dict(threshold=0.6),
        dict(clinical_approved=True),
        dict(labels=["x", "y"]),
    ]:
        torch.save(dict(obj, contract=CONTRACT | contract), path)
        with pytest.raises(ValueError):
            load(path, digest(path.read_bytes()))
    obj["state"]["output.bias"].fill_(float("nan"))
    torch.save(obj, path)
    with pytest.raises(ValueError):
        load(path, digest(path.read_bytes()))


def test_disabled():
    args = dict(wound_checkpoint_path="absent", wound_checkpoint_sha256="0" * 64)
    with patch("wound_research.model.load") as loader:
        assert (
            wound.initialize(
                Settings(_env_file=None, api_key="internal-dev-key", **args)
            )
            is None
        )
        assert (
            wound.initialize(
                Settings(
                    _env_file=None, api_key="k" * 50, environment="production", **args
                )
            )
            is None
        )
        loader.assert_not_called()


def test_demo(monkeypatch):
    client = TestClient(app)
    url = "/api/v1/research/wound/segment"
    auth = {"Authorization": "Bearer internal-dev-key"}
    headers = auth | {"X-Research-Input": "synthetic"}
    monkeypatch.setattr(app.state, "wound_research", None, raising=False)
    assert client.post(url).status_code == 401
    assert client.post(url, headers=auth).status_code == 403
    assert client.post(url, headers=headers).status_code == 503
    assert not client.get(url.replace("segment", "status"), headers=auth).json()[
        "segmentation_ready"
    ]
    monkeypatch.setattr(app.state, "wound_research", (WoundUNet().eval(), "b" * 64))

    def send(data, media="image/png"):
        return client.post(
            url, files={"image": ("private.png", data, media)}, headers=headers
        )

    assert send(b"x").status_code == 400
    assert send(b"x", "image/gif").status_code == 415
    assert (
        client.post(
            url, headers=headers | {"Content-Length": str(12000000)}, content=b"x"
        ).status_code
        == 413
    )
    stream = io.BytesIO()
    fixture()[0].save(stream, format="PNG")
    response = send(stream.getvalue())
    assert response.status_code == 200 and "private" not in response.text
    body = response.json()
    assert body["stage"] is body["area_cm2"] is None
    assert body["status"] == "uncalibrated" and body["stage_status"] == "unavailable"
    assert body["research_only"] and not body["clinical_approved"]
    assert response.headers["cache-control"] == "no-store"
    assert 0 <= body["area_px"] <= 30000


def test_stage_aliases_do_not_turn_healing_into_healed(tmp_path, monkeypatch):
    from training import train_wound as legacy

    for folder in ("Healing", "Fresh"):
        (tmp_path / folder).mkdir()
        Image.new("RGB", (32, 32)).save(tmp_path / folder / "fixture.png")
    monkeypatch.setitem(legacy.ALT_CLASS_DIRS, "Fresh", ["Fresh", "Fresh"])
    assert [label for _, label in legacy.load_samples(tmp_path)] == [1]
    with pytest.raises(ValueError, match="five"):
        legacy.train(tmp_path)


def test_offline_registration(tmp_path):
    from dataclasses import asdict
    import json
    from wound_research.calibrate import analyze

    im, mask, ref = fixture()
    source, label, meta = (
        tmp_path / name for name in ("im.png", "mask.png", "reference.json")
    )
    im.save(source)
    Image.fromarray(mask).save(label)
    report = analyze(source, label)
    assert report["area_cm2"] is None and report["rgb_sha256"] == ref.rgb_sha256
    meta.write_text(json.dumps(dict(asdict(ref), mask_sha256=report["mask_sha256"])))
    assert analyze(source, label, meta)["area_cm2"] == 1.5625
    mask[30, 123] = False
    Image.fromarray(mask).save(label)
    assert analyze(source, label, meta)["status"] == "uncalibrated"
    Image.fromarray(mask.astype("uint8") * 42).save(label)
    with pytest.raises(ValueError):
        analyze(source, label, meta)
