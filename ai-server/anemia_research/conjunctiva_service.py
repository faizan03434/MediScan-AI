"""Research-only conjunctiva ROI extraction from ordinary photographs.

Never emits Hb estimates, anaemia labels or medical advice. Colour characteristics of an
extracted ROI are NOT assumed equivalent to Eyes-Defy-Anemia provider segments.
"""
from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
import torch

from .conjunctiva import sha256_file
from .segmentation import (
    DEFAULT_SIZE,
    DISCLAIMER,
    load_segmentation_model,
    predict_probability,
    sha256_bytes,
    THRESHOLD,
)

MAX_INPUT_BYTES = 20 * 1024 * 1024
MIN_INPUT_SIDE = 64
MAX_INPUT_SIDE = 8000
MIN_CROP_SIDE = 16
MAX_CROP_SIDE = 1024
MIN_CROP_ASPECT = 0.05
MAX_CROP_ASPECT = 8.0
MIN_CROP_CONTRAST = 5.0
MIN_CROP_EDGE_ENERGY = 1.0


class ConjunctivaRoiError(RuntimeError):
    """Safe, redacted failure for ROI extraction."""


@dataclass
class ConjunctivaRoi:
    crop: Image.Image
    mask: Image.Image
    bbox: tuple[int, int, int, int]
    foreground_fraction: float
    largest_component_fraction: float
    mean_probability: float
    image_sha256: str
    model_sha256: str
    input_size: tuple[int, int]
    crop_size: tuple[int, int]
    quality: dict[str, float]
    research_only: bool = True
    clinical_approved: bool = False
    disclaimer: str = DISCLAIMER

    def provenance(self) -> dict[str, Any]:
        return {
            "bbox": list(self.bbox),
            "foreground_fraction": self.foreground_fraction,
            "largest_component_fraction": self.largest_component_fraction,
            "mean_probability": self.mean_probability,
            "image_sha256": self.image_sha256,
            "model_sha256": self.model_sha256,
            "input_size": list(self.input_size),
            "crop_size": list(self.crop_size),
            "quality": self.quality,
            "research_only": self.research_only,
            "clinical_approved": self.clinical_approved,
            "disclaimer": self.disclaimer,
        }

    def crop_png(self) -> bytes:
        buf = io.BytesIO()
        self.crop.save(buf, format="PNG")
        return buf.getvalue()


def _largest_component(binary: np.ndarray) -> tuple[np.ndarray, float]:
    try:
        import cv2
        count, labels, stats, _ = cv2.connectedComponentsWithStats(binary.astype(np.uint8), 4)
        if count <= 1:
            return np.zeros_like(binary, dtype=bool), 0.0
        largest = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        area = float(binary.sum())
        return labels == largest, float(stats[largest, cv2.CC_STAT_AREA]) / area if area else 0.0
    except ImportError:
        h, w = binary.shape
        seen = np.zeros_like(binary, dtype=bool)
        best: list[tuple[int, int]] = []
        for y in range(h):
            for x in range(w):
                if binary[y, x] and not seen[y, x]:
                    stack = [(y, x)]
                    seen[y, x] = True
                    comp = []
                    while stack:
                        cy, cx = stack.pop()
                        comp.append((cy, cx))
                        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            ny, nx = cy + dy, cx + dx
                            if 0 <= ny < h and 0 <= nx < w and binary[ny, nx] and not seen[ny, nx]:
                                seen[ny, nx] = True
                                stack.append((ny, nx))
                    if len(comp) > len(best):
                        best = comp
        out = np.zeros_like(binary, dtype=bool)
        for y, x in best:
            out[y, x] = True
        return out, len(best) / float(binary.sum()) if binary.sum() else 0.0


def _quality_metrics(crop: Image.Image) -> dict[str, float]:
    gray = np.asarray(crop.convert("L"), dtype=np.float32)
    contrast = float(gray.std())
    gx = np.abs(np.diff(gray, axis=1)).mean() if gray.shape[1] > 1 else 0.0
    gy = np.abs(np.diff(gray, axis=0)).mean() if gray.shape[0] > 1 else 0.0
    return {"luminance_std": contrast, "edge_energy": float(gx + gy)}


class ConjunctivaRoiService:
    """Reusable research component that extracts a bounded conjunctiva ROI."""

    def __init__(
        self,
        checkpoint_path: Path,
        *,
        expected_sha256: str | None = None,
        encoder_weights: Path | None = None,
        size: int | None = None,
    ) -> None:
        self.checkpoint_path = Path(checkpoint_path)
        self.model, self.metadata = load_segmentation_model(
            self.checkpoint_path, expected_sha256=expected_sha256, encoder_weights=encoder_weights
        )
        self.size = int(size if size is not None else self.metadata.get("size", DEFAULT_SIZE))
        self.model_sha256 = self.metadata.get("loaded_sha256") or sha256_file(self.checkpoint_path)

    @property
    def ready(self) -> bool:
        return True

    def status(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "architecture": self.metadata["architecture"],
            "checkpoint_sha256": self.model_sha256,
            "size": self.size,
            "research_only": True,
            "clinical_approved": False,
            "disclaimer": DISCLAIMER,
        }

    @torch.no_grad()
    def extract_roi(self, source: Image.Image | bytes) -> ConjunctivaRoi:
        if isinstance(source, bytes):
            if not source or len(source) > MAX_INPUT_BYTES:
                raise ConjunctivaRoiError("image missing or exceeds size limit")
            sha = sha256_bytes(source)
            try:
                with Image.open(io.BytesIO(source)) as probe:
                    if (probe.format not in {"JPEG","PNG","WEBP"} or getattr(probe,"n_frames",1)!=1
                        or max(probe.size)>MAX_INPUT_SIDE or probe.width*probe.height>20_000_000):
                        raise ValueError("unsupported image")
                    probe.load()
                    image = probe.copy()
            except Exception as exc:
                raise ConjunctivaRoiError("image could not be decoded") from exc
        elif isinstance(source, Image.Image):
            image = source.copy()
            sha = sha256_bytes(image.tobytes())
        else:
            raise ConjunctivaRoiError("unsupported image input")

        from PIL import ImageOps
        image = ImageOps.exif_transpose(image).convert("RGB")
        w, h = image.size
        if w < MIN_INPUT_SIDE or h < MIN_INPUT_SIDE or w > MAX_INPUT_SIDE or h > MAX_INPUT_SIDE:
            raise ConjunctivaRoiError("image dimensions outside supported bounds")

        prob = predict_probability(self.model, image, size=self.size)
        if (prob.shape != (h,w) or not np.isfinite(prob).all() or (prob < 0).any() or (prob > 1).any()):
            raise ConjunctivaRoiError("invalid segmentation output")
        binary = prob >= THRESHOLD
        component, largest_fraction = _largest_component(binary)
        foreground = int(component.sum())
        fraction = foreground / float(binary.size)
        if foreground == 0 or fraction < 0.001:
            raise ConjunctivaRoiError("empty or tiny conjunctiva region")
        if fraction > 0.60 or largest_fraction < 0.80:
            raise ConjunctivaRoiError("implausible or fragmented conjunctiva region")
        ys, xs = np.where(component)
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        y0, y1 = int(ys.min()), int(ys.max()) + 1
        if (x1 - x0) < MIN_CROP_SIDE or (y1 - y0) < MIN_CROP_SIDE:
            raise ConjunctivaRoiError("predicted region too small for ROI extraction")
        aspect = (x1 - x0) / max(1, (y1 - y0))
        if not (MIN_CROP_ASPECT <= aspect <= MAX_CROP_ASPECT):
            raise ConjunctivaRoiError("predicted region aspect ratio implausible")

        mx = int(round((x1 - x0) * 0.10))
        my = int(round((y1 - y0) * 0.10))
        x0, y0 = max(0, x0 - mx), max(0, y0 - my)
        x1, y1 = min(w, x1 + mx), min(h, y1 + my)
        bbox = (x0, y0, x1, y1)
        crop = image.crop(bbox)
        quality = _quality_metrics(crop)
        if quality["luminance_std"] < MIN_CROP_CONTRAST or quality["edge_energy"] < MIN_CROP_EDGE_ENERGY:
            raise ConjunctivaRoiError("low-quality or featureless conjunctiva region")
        if max(crop.size) > MAX_CROP_SIDE:
            scale = MAX_CROP_SIDE / max(crop.size)
            new = (max(1, int(crop.width * scale)), max(1, int(crop.height * scale)))
            crop = crop.resize(new, Image.Resampling.BICUBIC)
        crop.info.clear()
        mask = Image.fromarray((component.astype(np.uint8) * 255), mode="L")
        return ConjunctivaRoi(
            crop=crop,
            mask=mask,
            bbox=bbox,
            foreground_fraction=fraction,
            largest_component_fraction=largest_fraction,
            mean_probability=float(prob[component].mean()),
            image_sha256=sha,
            model_sha256=self.model_sha256,
            input_size=(w, h),
            crop_size=crop.size,
            quality=quality,
        )


def masked_crop(roi: ConjunctivaRoi) -> Image.Image:
    """RGB crop with pixels outside the ROI mask set to black (preprocess-compatible input)."""
    x0, y0, x1, y1 = roi.bbox
    full_mask = np.asarray(roi.mask.convert("L"))
    local_mask_arr = full_mask[y0:y1, x0:x1]
    if local_mask_arr.shape[:2] != (roi.crop.height, roi.crop.width):
        local_mask_arr = np.asarray(
            Image.fromarray(local_mask_arr, mode="L").resize(
                roi.crop.size, Image.Resampling.NEAREST
            )
        )
    local_mask = local_mask_arr > 127
    rgb = np.asarray(roi.crop.convert("RGB"), dtype=np.uint8)
    padded = np.zeros_like(rgb)
    padded[local_mask] = rgb[local_mask]
    return Image.fromarray(padded, mode="RGB")


def roi_color_features(roi: ConjunctivaRoi) -> list[float]:
    """8-feature colour vector compatible with anemia_research.models.preprocess input contract.

    Produces research features only; no Hb calibration or clinical interpretation is applied.
    """
    from .models import preprocess
    _, color = preprocess(masked_crop(roi))
    return [float(v) for v in color.tolist()]
