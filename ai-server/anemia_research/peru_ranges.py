"""Private bounded acquisition, via Kaggle CPU if the local link is slow."""

import concurrent.futures
import hashlib
import io
import json
import time
import numpy as np
from PIL import Image
import requests


def get_verified(spec, url, total):
    lo, hi, expected, width, height = spec
    for attempt in range(3):
        try:
            with requests.get(
                url,
                headers={"Range": f"bytes={lo}-{hi}"},
                stream=True,
                timeout=(12, 60),
            ) as response:
                if (
                    response.status_code != 206
                    or response.headers.get("Content-Range")
                    != f"bytes {lo}-{hi}/{total}"
                ):
                    raise ValueError("incorrect range")
                block = response.content
            if len(block) != hi - lo + 1 or block[:4] != b"PK\x03\x04":
                raise ValueError("not a ZIP member")
            start = (
                30
                + int.from_bytes(block[26:28], "little")
                + int.from_bytes(block[28:30], "little")
            )
            raw = block[start : start + int.from_bytes(block[18:22], "little")]
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError("incorrect digest")
            with Image.open(io.BytesIO(raw)) as im:
                if (
                    im.format != "PNG"
                    or im.getexif().get(274, 1) != 1
                    or im.size != (width, height)
                ):
                    raise ValueError("source geometry")
                im.load()
                return np.array(
                    im.convert("RGB").resize((384, 384), Image.Resampling.BICUBIC)
                )
        except Exception as e:
            reason = type(e).__name__
            time.sleep(attempt + 1)
    return reason


def fetch(items, url, total, output):
    report = {}
    for offset in range(0, len(items), 12):
        batch = items[offset : offset + 12]
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            futures = [pool.submit(get_verified, s, url, total) for s in batch]
            for spec, future in zip(batch, futures):
                result = future.result()
                if isinstance(result, str):
                    report[spec[2]] = dict(error=result)
                    continue
                dest = output / (spec[2] + ".png")
                with dest.open("xb") as f:
                    Image.fromarray(result).save(f)
                report[spec[2]] = dict(
                    width=spec[3],
                    height=spec[4],
                    resized=hashlib.sha256(dest.read_bytes()).hexdigest(),
                )
        print(
            offset + len(batch),
            "checked",
            sum("error" not in x for x in report.values()),
            "verified",
            flush=True,
        )
        if offset == 0 and all("error" in x for x in report.values()):
            break
    (output / "range_report.json").open("x").write(json.dumps(report))
