import csv
import io

import numpy as np
import pytest
from PIL import Image
import torch
from anemia_research.data import (
    FIELDS,
    LABELS,
    check,
    development,
    prepare,
    qualify,
    sha,
    validate,
)
from anemia_research.eyes import decode
from anemia_research.models import Head, backbone, load_head, meta, preprocess
from anemia_research.train import fit, metrics, predict, weights


def row(i=1):
    return dict(
        zip(
            FIELDS,
            [f"{i}.png", "one", LABELS[i % 2], "11", str(i // 2), "visit" + str(i)],
        )
    )


@pytest.mark.parametrize(
    "key,value",
    [
        ("patient_id", ""),
        ("patient_id", "unknown"),
        ("label", "Normal"),
        ("label", ""),
        ("source", ""),
        ("hb_g_dl", "nan"),
        ("hb_g_dl", "-1"),
    ],
)
def test_metadata(key, value):
    with pytest.raises(ValueError):
        validate(dict(row(), **{key: value}), "binary", "patient")


def test_targets():
    assert LABELS == ["Non-anemic", "Anemic"]
    validate(dict(row(), hb_g_dl=""), "binary", "patient")
    validate(dict(row(), label=""), "hb", "patient")
    with pytest.raises(ValueError):
        validate(dict(row(), hb_g_dl=""), "hb", "patient")


def test_conflicts_and_transitive_links():
    rows = [dict(row(i), pixel_sha256=str(i), phash=f"{i:016x}") for i in range(6)]
    rows[1]["pixel_sha256"] = "0"
    rows[1]["hb_g_dl"] = "12"
    kept, audit = qualify(rows)
    assert len(kept) == 4
    assert "hb_g_dl" in audit["conflicts"]["0"] and "label" in audit["conflicts"]["0"]
    assert len({r["group"] for r in kept}) == 1


@pytest.mark.parametrize(
    "k", ["session_id", "patient_id", "pixel_sha256", "group", "sha256"]
)
def test_no_leak(k):
    cols = ["path", "group", "patient_id", "session_id", "pixel_sha256", "sha256"]
    a, b = [dict.fromkeys(cols, str(i)) for i in range(2)]
    b[k] = a[k]
    with pytest.raises(ValueError, match="leakage"):
        check({"train": [a], "reserve": [b]})


def test_split_and_integrity(tmp_path):
    rng = np.random.default_rng(17)
    manifest = tmp_path / "m.csv"
    with manifest.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        for i in range(40):
            x = row(i)
            writer.writerow(x)
            Image.fromarray(rng.integers(0, 256, (32, 32, 3), dtype=np.uint8)).save(
                tmp_path / x["path"]
            )
    p = tmp_path / "first"
    prepare(manifest, p, "binary", "patient")
    prepare(manifest, tmp_path / "second", "binary", "patient")
    pin = sha(p / "freeze.json")
    assert pin == sha(tmp_path / "second/freeze.json")
    (p / "reserve.json").rename(p / "sealed")
    _, parts = development(tmp_path, p, pin)
    assert set(parts) == {"train", "validation"}
    with pytest.raises(ValueError):
        development(tmp_path, p, "wrong")
    img = tmp_path / parts["train"][0]["path"]
    original = img.read_bytes()
    img.write_bytes(b"changed")
    with pytest.raises(ValueError, match="image"):
        development(tmp_path, p, pin)
    img.write_bytes(original)
    (p / "validation.json").write_text("[]")
    with pytest.raises(ValueError, match="partition"):
        development(tmp_path, p, pin)


def test_roi():
    im = Image.new("RGBA", (64, 64))
    im.paste((180, 100, 80, 255), (10, 10, 40, 28))
    f = io.BytesIO()
    im.save(f, format="PNG")
    crop, bad = decode(f.getvalue())
    assert crop.size == (30, 18) and not bad
    x, c = preprocess(crop)
    assert x.shape == (3, 380, 380) and c[0] > c[1] > c[2]
    assert torch.equal(x, preprocess(crop)[0])
    raw = bytearray(f.getvalue())
    raw[raw.index(b"IDAT") + 5] ^= 1
    with pytest.raises(ValueError, match="checksum"):
        decode(bytes(raw))


def test_metrics():
    assert torch.allclose(
        weights(torch.tensor([0, 0, 0, 1])), torch.tensor([2 / 3, 2.0])
    )
    with pytest.raises(ValueError):
        weights(torch.tensor([0, 0]))
    m = metrics(
        [0, 0, 1, 1], np.array([[0.9, 0.1], [0.4, 0.6], [0.2, 0.8], [0.1, 0.9]])
    )
    assert m["confusion"] == [[1, 1], [0, 2]]
    assert (
        m["specificity"] == 0.5
        and m["sensitivity"] == 1
        and m["balanced_accuracy"] == 0.75
    )
    assert m["roc_auc"] == 1 and m["brier"] == pytest.approx(0.105)
    assert metrics([0], np.array([[1.0, 0.0]]))["roc_auc"] is None
    assert metrics([8.0, 12.0], [9.0, 11.0])["mae"] == 1


@pytest.mark.parametrize("arch", ["mobile", "b4", "mobile_color", "b4_color"])
def test_backbone_no_fallback(arch):
    spec = meta(arch, "hb", "pin")
    with pytest.raises(ValueError):
        backbone(spec, None)
    assert Head(spec)(torch.zeros(3, spec["features"])).shape == (3, 1)


def test_fit_and_restore(tmp_path):
    spec = meta("color", "binary", "pin")
    x = torch.eye(8).repeat(4, 1)
    y = torch.tensor([0, 1] * 16)
    head, epoch, _ = fit(spec, x, y, x[:8], y[:8], 3, 0.01)
    f = tmp_path / "test.pt"
    torch.save({"meta": spec, "state": head.state_dict()}, f)
    restored = load_head(f, sha(f), spec)
    assert epoch in range(1, 4)
    np.testing.assert_equal(predict(head, x, True), predict(restored, x, True))
    for bad in [
        dict(spec, architecture="mobile"),
        dict(spec, classes=LABELS[::-1]),
        dict(spec, clinical_approved=True),
    ]:
        with pytest.raises(ValueError):
            load_head(f, sha(f), bad)
    with pytest.raises(ValueError):
        load_head(f, "bad", spec)
    head.scale.fill_(float("nan"))
    torch.save({"meta": spec, "state": head.state_dict()}, f)
    with pytest.raises(ValueError):
        load_head(f, sha(f), spec)
