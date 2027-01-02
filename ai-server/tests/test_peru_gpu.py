"""No private records or images are required."""

import numpy as np
import pytest
import torch
from anemia_research.peru_bundle import assign, mask_for
from anemia_research.peru_training import validate, report, restore, digest, CONFIG


def row(key, pid):
    return {"patient_id": str(pid), "sha256": str(key)}


def test_preserve_groups_and_order_independence():
    prev = {"train": [row(0, 0)], "validation": [row(1, 1)], "test": [row(99, 99)]}
    rows = [row(i, i % 10) for i in range(20)]
    a = assign(rows, prev)
    assert a == assign(rows[::-1], prev)
    assert a["0"] == "train" and a["1"] == "validation" and "99" not in a
    assert list(a.values()).count("validation") == 2


@pytest.mark.parametrize("bad", [row(3, 99), row(99, 3), row(1, 5)])
def test_reject_held_patient_or_duplicate(bad):
    prev = {"train": [row(0, 0)], "validation": [row(1, 1)], "test": [row(99, 99)]}
    with pytest.raises(ValueError):
        assign([row(0, 0), row(1, 1), bad], prev)


def test_mask_mapping():
    record = dict(width=100, height=100, image_id=3, file_name="fixture.png")
    ann = dict(
        image_id=3,
        category_id=1,
        bbox=[20, 20, 30, 30],
        area=900,
        segmentation=[[20, 20, 50, 20, 50, 50, 20, 50]],
    )
    mask = mask_for(record, ann)
    assert mask.shape == (384, 384) and mask[120, 120] == 255 and mask[0, 0] == 0
    with pytest.raises(ValueError):
        mask_for(record, dict(ann, image_id=5))


def test_private_schema_and_leakage():
    import hashlib

    x = np.zeros((2, 384, 384, 3), dtype=np.uint8)
    x[1] += 50
    y = np.zeros(x.shape[:3], dtype=np.uint8)
    y[:, 2:12, 6:35] = 255
    rows = [
        dict(group=i, rgb=hashlib.sha256(a.tobytes()).hexdigest(), split=s)
        for i, (s, a) in enumerate(zip(["train", "validation"], x))
    ]
    validate(rows, x, y)
    for change in [
        dict(group=0),
        dict(patient_id="unexpected"),
        dict(split="test"),
        dict(rgb="wrong"),
    ]:
        with pytest.raises(ValueError):
            validate([rows[0], dict(rows[1], **change)], x, y)
    with pytest.raises(ValueError):
        validate(rows, x, y * 0)


def test_empty_and_patient_weighting():
    yes = np.ones((4, 4), np.uint8) * 255
    no = np.zeros_like(yes)
    _, stats = report([yes, yes, no], [yes] * 3, [0, 0, 1])
    assert stats["empty_masks"] == 1 and stats["patient_mean_dice"] == 0.5
    assert stats["dice"] == pytest.approx(2 / 3)


def test_checkpoint_identity(tmp_path):
    f = tmp_path / "bad.pt"
    torch.save({"metadata": dict(CONFIG, manifest="other")}, f)
    with pytest.raises(ValueError, match="digest"):
        restore(f, "bad", "expected")
    with pytest.raises(ValueError, match="checkpoint mismatch"):
        restore(f, digest(f), "expected")


def test_private_kaggle_jobs():
    from anemia_research.peru_kaggle import kernel

    prep = kernel("user", "Private CPU Input", "prepare.py")
    gpu = kernel("user", "Private GPU Run", "train.py", "user/development")
    assert prep["is_private"] and gpu["is_private"]
    assert not prep["enable_gpu"] and gpu["enable_gpu"] and not gpu["enable_internet"]
    assert gpu["dataset_sources"] == ["user/development"]


def test_color_comparison():
    from anemia_research.peru_replay import contamination

    rgb = np.full((32, 32, 3), 128, dtype=np.uint8)
    rgb[:16, :, 0] = 200
    target = np.zeros((32, 32), dtype=np.uint8)
    target[:16] = 255
    exact = contamination(rgb, target, target)
    assert exact["outside"] == exact["excess_rgb_mae"] == 0
    excess = contamination(rgb, np.full_like(target, 255), target)
    assert excess["outside"] == 0.5 and excess["excess_rgb_mae"] > 0
    assert contamination(rgb, np.zeros_like(target), target) is None
