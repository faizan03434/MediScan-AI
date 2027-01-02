import io
from zipfile import ZipFile

import numpy as np
from PIL import Image
import pytest
import torch

from anemia_research.cross_site import chroma, describe, folds, ridge, CHROMA
from anemia_research.models import meta
from anemia_research.recovery import metadata, recover, segment


def fixture():
    yy, xx = np.indices((80, 100))
    src = np.stack([120 + xx, 20 + yy, xx + yy], axis=2).astype(np.uint8)
    src[40:43, 40:44] = 255
    matte = np.full_like(src, 255)
    matte[30:50, 25:70] = src[30:50, 25:70]
    return matte, Image.fromarray(src)


@pytest.mark.parametrize("alpha", [None, 191, 255])
def test_white_border_preserves_enclosed_highlight(alpha):
    matte, src = fixture()
    if alpha is not None:
        matte = np.dstack((matte, np.full(matte.shape[:2], alpha, np.uint8)))
    crop, mae = recover(matte, src)
    assert mae == 0
    np.testing.assert_array_equal(np.array(crop), np.array(src)[30:50, 25:70])


def test_no_guessing_or_mismatched_photo():
    matte, src = fixture()
    for bad in [
        np.full_like(matte, 255),
        np.array(src),
        np.dstack((matte, np.zeros(matte.shape[:2], np.uint8))),
    ]:
        with pytest.raises(ValueError):
            recover(bad, src)
    with pytest.raises(ValueError):
        recover(matte, Image.new("RGB", src.size, "blue"))
    matte[0:15, 2:20] = 1
    with pytest.raises(ValueError, match="fragmented"):
        recover(matte, src)


def test_segment_crc():
    b = io.BytesIO()
    Image.fromarray(fixture()[0]).save(b, "PNG")
    data = bytearray(b.getvalue())
    assert not segment(bytes(data))[1]
    bad = data[:33] + b"\x00\x00\x00\x01iCCPZ\x00\x00\x00\x00" + data[33:]
    assert segment(bytes(bad))[1]
    data[data.index(b"IDAT") + 5] ^= 1
    with pytest.raises(ValueError, match="corrupt"):
        segment(bytes(data))
    with pytest.raises(ValueError):
        segment(bytes(data[:33]))


def test_only_allowlisted_measurements(tmp_path):
    book = tmp_path / "synthetic.xlsx"
    with ZipFile(book, "w") as z:
        z.writestr(
            "xl/sharedStrings.xml", "<sst><si><t>11,6</t></si><si><t>_</t></si></sst>"
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            """<sheet>
        <row r="2"><c r="A2"><v>1</v></c><c r="B2" t="s"><v>0</v></c></row>
        <row r="3"><c r="A3"><v>2</v></c><c r="B3"><v>do-not-parse</v></c></row>
        <row r="4"><c r="A4"><v>3</v></c><c r="B4" t="s"><v>1</v></c></row>
        </sheet>""",
        )
    assert metadata(book, {1, 3}) == {1: 11.6, 3: None}
    with pytest.raises(ValueError):
        metadata(book, {4})


def cohort():
    def row(i):
        return dict(
            path=str(i),
            group=str(i),
            source="India" if i % 2 else "Italy",
            sha256=str(i),
            pixel_sha256=str(i),
            patient_id="",
            session_id="",
        )

    return {"train": [row(i) for i in range(4)], "validation": [row(4), row(5)]}


def test_cross_site_splits():
    parts = cohort()
    rows = parts["train"] + parts["validation"]
    for site, train, stop, test in list(folds(parts))[:2]:
        assert all(rows[i]["source"] == site for i in train + stop)
        assert all(rows[i]["source"] != site for i in test)
        assert sorted(train + stop + test) == list(range(len(rows)))
        assert all(i < 4 for i in train) and all(i >= 4 for i in stop)


@pytest.mark.parametrize(
    "key", ["group", "session_id", "patient_id", "pixel_sha256", "sha256"]
)
def test_site_leakage(key):
    parts = cohort()
    for r in parts["train"][:2]:
        r[key] = "shared"
    with pytest.raises(ValueError, match="link"):
        list(folds(parts))


def test_ridge_train_only_statistics_and_gain():
    cfg = dict(meta("color", "hb", "split"), architecture=CHROMA, features=3)
    x = torch.tensor([[0.5, 0.1, 0.3], [0.6, 0.2, 0.3], [0.7, 0.2, 0.4]])
    torch.testing.assert_close(chroma(x), chroma(1.5 * x))
    head = ridge(chroma(x[:2]), torch.tensor([9.0, 11.0]), cfg)
    torch.testing.assert_close(head.center, chroma(x[:2]).mean(0))
    assert head.offset.item() == 10
    with pytest.raises(ValueError):
        chroma(torch.zeros_like(x))


def test_paired_groups_and_bias():
    result = describe([8, 9, 12], [10, 10, 12], [10, 10, 12], ["a", "a", "b"], [9, 11])
    assert result["mae"] == result["bias"] == 1 and result["groups"] == 2
    assert (
        result["delta_interval"] == [0, 0] and result["above"] == result["below"] == 1
    )


def test_attenuation_is_foreground_channel_scaling():
    from anemia_research.diagnostics import attenuate
    from anemia_research.models import preprocess

    rgb = Image.new("RGB", (32, 32), (200, 50, 80))
    x = preprocess(rgb)[1][None]
    expected = preprocess(Image.new("RGB", (32, 32), (190, 50, 80)))[1][None]
    torch.testing.assert_close(attenuate(x, [0.95, 1, 1]), expected)
    with pytest.raises(ValueError):
        attenuate(x, [2, 1, 1])


def test_recovered_link_unassigned_and_reviewed(tmp_path):
    from anemia_research.diagnostics import bind
    import json

    parts = {
        "train": [dict(path="a", group="old", hb_g_dl=11)],
        "validation": [dict(path="b", group="val", hb_g_dl=10)],
    }
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "development": {"a": "train", "b": "validation"},
                "recovered_unassigned": [dict(path="c", hb_g_dl=9)],
            }
        )
    )
    links = [dict(left="a", right="c")]
    (tmp_path / "audit.json").write_text(json.dumps({"near": links}))
    record = bind(parts, tmp_path)["rows"][-1]
    assert (
        record["partition"] is None
        and record["review"]
        and record["linked_partition"] == "train"
    )
    links.append(dict(left="c", right="b"))
    (tmp_path / "audit.json").write_text(json.dumps({"near": links}))
    with pytest.raises(ValueError, match="crosses"):
        bind(parts, tmp_path)
