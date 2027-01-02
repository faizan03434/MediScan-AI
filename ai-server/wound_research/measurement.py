"""Offline planar area on controlled fixtures only. No camera-distance estimates."""

from dataclasses import dataclass
import math
import numpy as np
from PIL import Image
from .model import digest


@dataclass(frozen=True)
class Reference:
    # Manual annotation in the orientation-normalized, original-resolution RGB frame.
    rgb_sha256: str
    center_x: float
    center_y: float
    diameter_x_px: float
    diameter_y_px: float
    diameter: float
    unit: str
    same_plane_verified: bool


def summarize(mask):
    if (
        not isinstance(mask, np.ndarray)
        or mask.dtype != bool
        or mask.ndim != 2
        or not mask.size
    ):
        raise ValueError("binary mask required")
    count = int(mask.sum())
    edge = bool(mask[[0, -1], :].any() or mask[:, [0, -1]].any())
    return dict(
        width=mask.shape[1],
        height=mask.shape[0],
        area_px=count,
        mask_status="empty" if not count else "border_contact" if edge else "interior",
        area_cm2=None,
        status="uncalibrated",
    )


def frame_id(image):
    return digest(str(image.size).encode() + image.convert("RGB").tobytes())


def measure(image: Image.Image, mask, ref: Reference | None = None):
    """Estimate projected area only after manual verification plus geometric checks."""
    out = summarize(mask)
    if mask.shape != (image.height, image.width):
        raise ValueError("image/mask mismatch")
    if out["mask_status"] != "interior" or ref is None:
        return out
    if (
        not isinstance(ref, Reference)
        or ref.same_plane_verified is not True
        or ref.unit not in ("mm", "cm")
        or ref.rgb_sha256 != frame_id(image)
    ):
        return out
    x, y, dx, dy = ref.center_x, ref.center_y, ref.diameter_x_px, ref.diameter_y_px
    if not all(
        type(v) in (int, float) and 0 < v <= 1000000 and math.isfinite(v)
        for v in (x, y, dx, dy, ref.diameter)
    ):
        return out
    diameter_cm = ref.diameter / (10 if ref.unit == "mm" else 1)
    if (
        not 0.5 <= diameter_cm <= 5
        or min(dx, dy) < 32
        or max(dx, dy) / min(dx, dy) > 1.05
    ):
        return out
    radius = (dx + dy) / 4
    outer = radius * 1.12
    if min(x, y, image.width - 1 - x, image.height - 1 - y) < outer:
        return out
    yy, xx = np.ogrid[: image.height, : image.width]
    if np.any(mask & ((xx - x) ** 2 + (yy - y) ** 2 <= outer**2)):
        return out
    # Require a visible circular boundary at the annotated location. This does
    # not identify denomination, prove planarity or correct lens distortion.
    gray = np.asarray(image.convert("L"), dtype=np.float32)
    angle = np.arange(72) * math.tau / 72

    def ring(r):
        return gray[
            np.rint(y + r * np.sin(angle)).astype(int),
            np.rint(x + r * np.cos(angle)).astype(int),
        ]

    support = float((np.abs(ring(radius * 0.90) - ring(radius * 1.10)) >= 20).mean())
    if support < 0.8:
        return out
    px_per_cm = 2 * radius / diameter_cm
    return dict(
        out,
        status="manual_planar_reference",
        area_cm2=out["area_px"] / px_per_cm**2,
        pixels_per_cm=px_per_cm,
        reference_diameter_cm=diameter_cm,
        reference_diameter_px=2 * radius,
        edge_support=support,
        reference_frame=ref.rgb_sha256,
        limitation="Projected area only. Scale, perspective and mask error are unquantified.",
    )
