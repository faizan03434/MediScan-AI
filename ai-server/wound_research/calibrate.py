"""Offline controlled-phantom measurement. Only accept registered masks and manual scale."""

import argparse
import json
from pathlib import Path
import numpy as np
from PIL import Image, ImageOps

from .measurement import Reference, measure, frame_id
from .model import digest


def analyze(image_path, mask_path, reference_path=None):
    with Image.open(image_path) as source, Image.open(mask_path) as label:
        if any(
            max(x.size) > 4096
            or x.width * x.height > 8_000_000
            or getattr(x, "n_frames", 1) != 1
            for x in (source, label)
        ):
            raise ValueError("unsupported dimensions or animation")
        image = ImageOps.exif_transpose(source).convert("RGB")
        if (
            label.format != "PNG"
            or label.mode not in ("1", "L")
            or label.getexif().get(274, 1) != 1
        ):
            raise ValueError("expected a registered binary PNG in the normalized frame")
        values = np.array(label)
        codes = set(np.unique(values))
        if not (codes <= {0, 1} or codes <= {0, 255}):
            raise ValueError("non-binary mask")
    ref = None
    if reference_path:
        info = json.loads(reference_path.read_bytes())
        if info.pop("mask_sha256", None) == digest(values.tobytes()):
            ref = Reference(**info)
    result = measure(image, values > 0, ref)
    return dict(
        result,
        rgb_sha256=frame_id(image),
        mask_sha256=digest(values.tobytes()),
        research_only=True,
        clinical_approved=False,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("mask", type=Path)
    parser.add_argument("--reference", type=Path)
    args = parser.parse_args()
    print(json.dumps(analyze(args.image, args.mask, args.reference), allow_nan=False))
