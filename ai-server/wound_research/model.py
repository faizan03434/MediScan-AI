"""Frozen binary segmentation contract. Never infer a healing stage."""

import hashlib
import io
import re
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from training.train_wound_unet_research import WoundUNet

ARCH = "WoundUNet-96-rgb-v1"
SIZE = 96
CONTRACT = dict(
    architecture=ARCH,
    labels=["background", "wound"],
    size=SIZE,
    transform="RGB-bicubic-square-div255",
    threshold=0.5,
    projection="bilinear-logits-align-corners-false",
    research_only=True,
    clinical_approved=False,
)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def tensor(image):
    pixels = np.asarray(
        image.convert("RGB").resize((SIZE, SIZE), Image.Resampling.BICUBIC),
        dtype=np.float32,
    )
    return torch.from_numpy(pixels.transpose(2, 0, 1).copy()) / 255


def load(path, pin, manifest=None):
    if not isinstance(pin, str) or not re.fullmatch("[a-f0-9]{64}", pin):
        raise ValueError("missing wound checkpoint pin")
    with Path(path).open("rb") as f:
        raw = f.read(15_000_001)
    if len(raw) > 15_000_000 or digest(raw) != pin:
        raise ValueError("checkpoint integrity")
    payload = torch.load(io.BytesIO(raw), map_location="cpu", weights_only=True)
    expected = CONTRACT
    if isinstance(payload, dict) and payload.get("contract") != CONTRACT:
        from .phase2 import Candidate, CONTRACT as expected, MANIFEST

        if payload.get("manifest") != MANIFEST:
            raise ValueError("candidate split mismatch")
    if (
        not isinstance(payload, dict)
        or set(payload) != {"contract", "state", "manifest", "epoch"}
        or payload["contract"] != expected
        or payload["contract"]["clinical_approved"] is not False
        or payload["contract"]["research_only"] is not True
        or not isinstance(payload["manifest"], str)
        or not re.fullmatch("[a-f0-9]{64}", payload["manifest"])
        or type(payload["epoch"]) is not int
        or payload["epoch"] < 1
    ):
        raise ValueError("checkpoint contract")
    if manifest is not None and payload["manifest"] != manifest:
        raise ValueError("manifest mismatch")
    model = WoundUNet() if expected is CONTRACT else Candidate()
    model.input_size = expected["size"]
    model.selected_epoch = payload["epoch"]
    template = model.state_dict()
    state = payload["state"]
    if (
        not isinstance(state, dict)
        or set(state) != set(template)
        or any(
            not isinstance(x, torch.Tensor)
            or x.dtype != template[name].dtype
            or x.shape != template[name].shape
            or x.layout != torch.strided
            or not torch.isfinite(x).all()
            for name, x in state.items()
        )
    ):
        raise ValueError("invalid weights")
    model.load_state_dict(state, strict=True)
    return model.eval()


@torch.inference_mode()
def segment(model, image):
    w, h = image.size
    if (
        min(w, h) < 32
        or max(w, h) > 4096
        or w * h > 8_000_000
        or max(w, h) > 5 * min(w, h)
    ):
        raise ValueError("unsupported segmentation geometry")
    size = getattr(model, "input_size", SIZE)
    if size == 256:
        from .phase2 import pixels, normalize

        data = normalize(pixels(image))
    elif size == SIZE:
        data = tensor(image)
    else:
        raise ValueError("unsupported resolution")
    logits = model(data.unsqueeze(0))
    if logits.shape != (1, 1, size, size) or not torch.isfinite(logits).all():
        raise ValueError("invalid logits")
    native = torch.nn.functional.interpolate(
        logits, size=(h, w), mode="bilinear", align_corners=False
    )
    return (native[0, 0].sigmoid() >= 0.5).numpy()
