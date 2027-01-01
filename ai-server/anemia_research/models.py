"""Offline models. Never load arbitrary pickled modules or infer architecture."""

import hashlib
import io
import numpy as np
from PIL import Image, ImageOps
import torch
from torch import nn
from torchvision import models
from torchvision.transforms.functional import normalize, to_tensor
from .data import LABELS

WEIGHTS = {
    "mobile": (
        models.mobilenet_v3_small,
        "047dcff4addef86ea5bc2eff13c9614dc11f47ab1160d0a71a25e7db994f4e1f",
        576,
    ),
    "b4": (
        models.efficientnet_b4,
        "23ab8bcd5bdbef61a7a43b91adcad81f622fd7f36fb4935a569828d77888c44e",
        1792,
    ),
}
ARCHS = ["color", "mobile", "b4", "mobile_color", "b4_color"]
RECIPE = "rgb-foreground-black-pad380-bicubic-imagenet-v1"


def read_pinned(path, digest):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("SHA-256 mismatch")
    return torch.load(io.BytesIO(raw), map_location="cpu", weights_only=True)


def meta(arch, target, pin):
    if arch not in ARCHS or target not in ("binary", "hb"):
        raise ValueError("unsupported task")
    base = arch.split("_")[0]
    size = (WEIGHTS[base][2] if base != "color" else 0) + (8 if "color" in arch else 0)
    return dict(
        version=1,
        architecture=arch,
        target=target,
        classes=LABELS if target == "binary" else [],
        units="g/dL" if target == "hb" else None,
        recipe=RECIPE,
        features=size,
        freeze=pin,
        backbone_sha256=WEIGHTS[base][1] if base != "color" else None,
        research_only=True,
        clinical_approved=False,
    )


def backbone(spec, weights):
    if not spec["backbone_sha256"]:
        if weights:
            raise ValueError("unexpected weights")
        return None
    if not weights:
        raise ValueError("missing ImageNet weights")
    factory, digest, _ = WEIGHTS[spec["architecture"].split("_")[0]]
    model = factory(weights=None)
    model.load_state_dict(read_pinned(weights, digest), strict=True)
    model.classifier = nn.Identity()
    return model.requires_grad_(False).eval()


def preprocess(image):
    rgb = ImageOps.exif_transpose(image).convert("RGB")
    a = np.asarray(rgb, dtype=np.float32) / 255
    roi = a[a.max(axis=2) > 0]
    if len(roi) < 64:
        raise ValueError("insufficient foreground")
    red, green, blue = roi.mean(axis=0)
    color = torch.tensor(
        [red, green, blue, *roi.std(axis=0), red - green, red / (red + green + blue)],
        dtype=torch.float32,
    )
    image = ImageOps.pad(
        rgb, (380, 380), method=Image.Resampling.BICUBIC, color="black"
    )
    return normalize(
        to_tensor(image), [0.485, 0.456, 0.406], [0.229, 0.224, 0.225]
    ), color


@torch.no_grad()
def features(rows, root, net, arch, train, device):
    values = []
    for start in range(0, len(rows), 8):
        batch = []
        for r in rows[start : start + 8]:
            with Image.open(root / r["path"]) as im:
                batch.append(preprocess(im))
        x, c = map(torch.stack, zip(*batch))
        if train and net is not None:
            x = torch.cat([x, x.flip(-1)])
            c = c.repeat(2, 1)
        vec = []
        if net is not None:
            vec.append(net(x.to(device)).cpu())
        if "color" in arch:
            vec.append(c)
        block = torch.cat(vec, 1)
        if train and net is not None:
            block = torch.stack(block.chunk(2), dim=1).flatten(0, 1)
        values.append(block)
    return torch.cat(values)


class Head(nn.Module):
    def __init__(self, spec):
        super().__init__()
        d = spec["features"]
        self.register_buffer("center", torch.zeros(d))
        self.register_buffer("scale", torch.ones(d))
        self.register_buffer("offset", torch.zeros(1))
        self.register_buffer("spread", torch.ones(1))
        self.fc = nn.Sequential(
            nn.Dropout(0 if spec["architecture"] == "color" else 0.3),
            nn.Linear(d, 1 if spec["target"] == "hb" else 2),
        )
        nn.init.zeros_(self.fc[1].weight)
        nn.init.zeros_(self.fc[1].bias)

    def forward(self, x):
        return self.fc((x - self.center) / self.scale) * self.spread + self.offset


def load_head(path, digest, spec):
    payload = read_pinned(path, digest)
    if (
        not isinstance(payload, dict)
        or set(payload) != {"meta", "state"}
        or payload["meta"] != spec
    ):
        raise ValueError("checkpoint metadata mismatch")
    head = Head(spec)
    for key, ref in head.state_dict().items():
        x = payload["state"].get(key)
        if (
            not isinstance(x, torch.Tensor)
            or x.shape != ref.shape
            or x.dtype != ref.dtype
            or not torch.isfinite(x).all()
        ):
            raise ValueError("invalid state")
    head.load_state_dict(payload["state"], strict=True)
    if (head.scale <= 0).any() or (head.spread <= 0).any():
        raise ValueError("invalid scale")
    return head.eval()
