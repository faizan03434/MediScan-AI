"""Synthetic controls for the high-resolution study and offline scale checks."""

from dataclasses import replace
import json

import numpy as np
from PIL import Image, ImageDraw
import pytest
import torch

from wound_research import phase2
from wound_research.compare import breakdown, source_digest
from wound_research.measurement import Reference, measure, frame_id
from wound_research.model import load, digest, segment
from wound_research.phantom import experiment


def test_size_boundaries_and_empty_predictions():
    rows = [
        dict(
            dice=d,
            iou=d,
            precision=d,
            recall=d,
            relative_pixel_error=1 - d,
            empty=d == 0,
        )
        for d in (0, 1, 1)
    ]
    report = breakdown(rows, [0.0099, 0.01, 0.05])
    assert report["under_1pct"]["empty"] == 1
    assert report["1_to_under_5pct"]["n"] == report["5pct_plus"]["n"] == 1
    assert report["all"]["dice"] == dict(mean=2 / 3, median=1)
    with pytest.raises(ValueError):
        breakdown(rows, [0.5])


def test_mount_only_reads_qualified_pairs(tmp_path):
    for name in ("imgs", "masks"):
        d = tmp_path / name
        d.mkdir()
        (d / "allowed.png").write_bytes(name.encode())
        (d / "other.png").write_bytes(b"other")
    assert list(phase2.mounted(tmp_path, [phase2.key("allowed")])) == [
        (b"imgs", b"masks")
    ]
    with pytest.raises(ValueError):
        list(phase2.mounted(tmp_path, ["invalid"]))
    with pytest.raises(ValueError):
        phase2.prepare([], digest(b""))


def test_candidate_contract(tmp_path):
    path = tmp_path / "fixture.pt"
    with pytest.raises(ValueError):
        phase2.Candidate(b"wrong")
    im = Image.new("RGB", (104, 70), "white")
    assert torch.allclose(
        phase2.normalize(phase2.pixels(im))[0], torch.tensor((1 - 0.485) / 0.229)
    )
    payload = dict(
        state=phase2.Candidate().state_dict(),
        manifest=phase2.MANIFEST,
        contract=phase2.CONTRACT,
        epoch=1,
    )
    torch.save(payload, path)
    model = load(path, digest(path.read_bytes()))
    assert model.input_size == 256
    assert segment(model, im).shape == (70, 104)
    for bad in [
        dict(manifest="0" * 64),
        dict(contract=dict(phase2.CONTRACT, threshold=0.6)),
        dict(epoch=True),
    ]:
        torch.save(payload | bad, path)
        with pytest.raises(ValueError):
            load(path, digest(path.read_bytes()))


def test_calibration_edges_and_units():
    im = Image.new("RGB", (180, 160), "white")
    ImageDraw.Draw(im).ellipse((20, 20, 100, 100), fill="black")
    ref = Reference(frame_id(im), 60, 60, 80, 80, 25, "mm", True)
    mask = np.zeros((160, 180), bool)
    assert measure(im, mask, ref)["area_cm2"] is None
    mask[70:80, 120:140] = True
    assert measure(im, mask, ref)["area_cm2"] is not None
    for loc in [(0, 130), (-1, 130), (100, 0), (100, -1)]:
        trial = mask.copy()
        trial[loc] = True
        assert measure(im, trial, ref)["area_cm2"] is None
    for invalid in [
        None,
        replace(ref, unit="cm"),
        replace(ref, unit="px"),
        replace(ref, diameter=10**400),
        replace(ref, diameter_x_px=0),
        replace(ref, center_x=float("inf")),
    ]:
        result = measure(im, mask, invalid)
        assert result["area_cm2"] is None and result["status"] == "uncalibrated"


def test_planar_phantom_sensitivity():
    s = experiment()["summary"]
    assert s["0"]["n"] == 9
    assert 0 < s["0"]["mae_cm2"] < s["1"]["mae_cm2"]


def test_source_digest_accepts_normalized_newlines(tmp_path):
    lf = tmp_path / "lf.py"
    crlf = tmp_path / "crlf.py"
    lf.write_bytes(b"a = 1\nb = 2\n")
    crlf.write_bytes(b"a = 1\r\nb = 2\r\n")
    assert source_digest(lf) == source_digest(crlf)


def test_bundle_generates_private_compilable_kernel(tmp_path):
    spec = dict(keys=["a" * 24], content="b" * 64)
    out = tmp_path / "bundle"
    phase2.bundle(out, "owner/private-wound-smoke", spec)
    code = (out / "train.py").read_text(encoding="utf-8")
    assignments = [line for line in code.splitlines() if line.startswith("BUNDLE = ")]
    assert assignments == ["BUNDLE = " + repr(spec)]
    compile(code, "train.py", "exec")
    assert phase2.BUNDLE is None
    metadata = json.loads((out / "kernel-metadata.json").read_text(encoding="utf-8"))
    assert metadata == dict(
        id="owner/private-wound-smoke",
        title="Private Wound Smoke",
        code_file="train.py",
        language="python",
        kernel_type="script",
        is_private=True,
        enable_gpu=True,
        enable_internet=True,
        dataset_sources=[phase2.MIRROR],
        competition_sources=[],
        kernel_sources=[],
    )
    with pytest.raises(FileExistsError):
        phase2.bundle(out, "owner/private-wound-smoke", spec)
