"""Digital planar phantoms. Isolate rasterization and reference-size error."""

import json
import math

import numpy as np
from PIL import Image

from .measurement import Reference, frame_id, measure


def experiment():
    cases = []
    for scale in (16, 32, 64):
        y, x = np.ogrid[: 6 * scale, : 9 * scale]
        radius = 1.25 * scale
        coin = (x - 2 * scale) ** 2 + (y - 3 * scale) ** 2 <= radius**2
        u, v = (x - 6 * scale - 0.35) / scale, (y - 3 * scale - 0.2) / scale
        for a, b in ((0.25, 0.25), (0.75, 0.45), (1.5, 1.0)):
            mask = (u / a) ** 2 + (v / b) ** 2 <= 1
            image = Image.fromarray(
                np.where(coin, 10, np.where(mask, 100, 240)).astype(np.uint8)
            ).convert("RGB")
            for error in (0, 1):
                d = 2 * radius + error
                ref = Reference(
                    frame_id(image), 2 * scale, 3 * scale, d, d, 25, "mm", True
                )
                area = measure(image, mask, ref)["area_cm2"]
                if area is None:
                    raise ValueError("fixture rejected")
                target = math.pi * a * b
                cases.append(
                    dict(
                        px_per_cm=scale,
                        axes_cm=[2 * a, 2 * b],
                        diameter_error_px=error,
                        expected_cm2=target,
                        measured_cm2=area,
                        relative_error=abs(area - target) / target,
                    )
                )
    summary = {}
    for error in (0, 1):
        rows = [r for r in cases if r["diameter_error_px"] == error]
        summary[str(error)] = dict(
            n=len(rows),
            mae_cm2=float(
                np.mean([abs(r["expected_cm2"] - r["measured_cm2"]) for r in rows])
            ),
            mape_percent=float(np.mean([r["relative_error"] for r in rows])) * 100,
            max_percent=max(r["relative_error"] for r in rows) * 100,
        )
    return dict(synthetic=True, cases=cases, summary=summary)


if __name__ == "__main__":
    print(json.dumps(experiment(), indent=2))
