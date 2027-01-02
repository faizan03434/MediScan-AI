"""Bounded developer-only acquisition from the published Peruvian archive."""

import csv
import hashlib
import io
import json
import sys
import zipfile
import collections
import time
import concurrent.futures
from pathlib import Path
import requests
from PIL import Image

PINS = [
    "b7aa758759c6ad8dd16c00d78339a0a3c4c7565f4a19f2f617e6cbd7439c0fcc",
    "c990918e681d67548eb1dac181b5688ec8942e59d9b33982cdfb568647122430",
    "bfe1464282da937f1f335ca2b4aa2e3154e4239abeb37efcf14ee1a884573e1e",
    "a20820c0faa45aa45c2716c498715e6949284255d8336ba34406a22879aa44e8",
    "1c32d27d4847348d56f7e4112c03f4bc8cde093d3522ed51d3d579fd15c4e489",
    "5756887d26899598e0f487a271fc3ec976f0b74c7597c60f4ae4b62f5cc0b598",
]
SIZE = 4322477090
URL = "https://prod-dcd-datasets-public-files-eu-west-1.s3.eu-west-1.amazonaws.com/eb354813-76ef-48b8-bd75-ee12a4e25a35"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(root):
    m = root / "phase2-v1/peru-metadata1"
    paths = [
        root / "phase3-v1/splits/splits.json",
        root / "phase3b-v1/splits/splits.json",
        m / "images_metadata.csv",
        m / "patients_clinical_data.csv",
        m / "conjunctiva_segmentation_coco.json",
        root / "phase2-v1/peru-tail.bin",
    ]
    if [sha(f) for f in paths] != PINS:
        raise ValueError("intake identity mismatch")
    one, two = [json.loads(f.read_text())["splits"] for f in paths[:2]]

    def ident(r):
        return (r["patient_id"], r["file_name"], r["sha256"], int(r["image_id"]))

    sealed = set(map(ident, one["test"]))
    if sealed != set(map(ident, two["test"])) or len(sealed) != 7:
        raise ValueError("seal changed")
    people, files, digests, ids = map(set, zip(*sealed))

    def table(path):
        with path.open(encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))

    images = table(paths[2])
    counts = collections.Counter(r["sha256"] for r in images)
    quarantine = {r["patient_id"] for r in images if counts[r["sha256"]] > 1}
    coco = json.loads(paths[4].read_text())
    ann = {r["image_id"]: r for r in coco["annotations"]}
    refs = {r["id"]: r for r in coco["images"]}
    if len(ann) != 202 or len(refs) != 202 or len(quarantine) != 1:
        raise ValueError("inventory changed")
    selected = []
    for r in images:
        pid, name, h, i = ident(r)
        if pid in people | quarantine or name in files or h in digests or i in ids:
            continue
        if r["has_segmentation"].lower() != "true":
            continue
        ref = refs[i]
        if (
            Path(name).name != name
            or Path(ref["file_name"]).name != name
            or ref["width"] != int(r["width"])
            or ref["height"] != int(r["height"])
            or ann[i]["category_id"] != 1
        ):
            raise ValueError("mapping")
        selected.append(r)
    return selected, one, two, ann, quarantine


def acquire(root, v):
    selected, one, two, ann, quarantine = inventory(root)
    print(
        "eligible",
        len(selected),
        "patients",
        len({r["patient_id"] for r in selected}),
        flush=True,
    )
    raw = v / "images_raw"
    raw.mkdir(exist_ok=True, parents=True)
    tail = (root / "phase2-v1/peru-tail.bin").read_bytes()
    with zipfile.ZipFile(io.BytesIO(tail)) as z:
        entries = z.infolist()
    ranges = {
        Path(f.filename).name: (
            f.header_offset + SIZE - len(tail),
            g.header_offset + SIZE - len(tail) - 1,
            f,
        )
        for f, g in zip(entries, entries[1:])
        if f.filename.endswith(".png")
    }

    def worker(r):
        name = r["file_name"]
        lo, hi, info = ranges[name]
        if (
            info.compress_type != 0
            or not info.file_size <= hi - lo + 1 < info.file_size + 2048
        ):
            raise ValueError("unexpected member layout")
        dest = raw / name

        def verify(f):
            if sha(f) != r["sha256"]:
                raise ValueError("SHA mismatch")
            with Image.open(f) as im:
                if (
                    im.format != "PNG"
                    or im.size != (int(r["width"]), int(r["height"]))
                    or im.getexif().get(274, 1) != 1
                ):
                    raise ValueError("dimensions")
                im.load()

        for f in (
            root / "phase3-v1/images_raw" / name,
            root / "phase3b-v1/images_raw" / name,
            dest,
        ):
            if f.exists():
                verify(f)
                return "verified", str(f.relative_to(root))
        part = raw / (name + ".part")
        for attempt in range(3):
            try:
                start = lo + (part.stat().st_size if part.exists() else 0)
                if start <= hi:
                    with requests.get(
                        URL,
                        headers={"Range": f"bytes={start}-{hi}"},
                        stream=True,
                        timeout=(12, 40),
                    ) as res:
                        if (
                            res.status_code != 206
                            or res.headers.get("Content-Range")
                            != f"bytes {start}-{hi}/{SIZE}"
                        ):
                            raise ValueError("range " + str(res.status_code))
                        with part.open("ab") as out:
                            for buf in res.iter_content(131072):
                                out.write(buf)
                if part.stat().st_size != hi - lo + 1:
                    raise ValueError("truncated")
                block = part.read_bytes()
                offset = (
                    30
                    + int.from_bytes(block[26:28], "little")
                    + int.from_bytes(block[28:30], "little")
                )
                data = block[offset : offset + info.file_size]
                if hashlib.sha256(data).hexdigest() != r["sha256"]:
                    return "rejected", "SHA mismatch"
                with dest.open("xb") as f:
                    f.write(data)
                verify(dest)
                return "downloaded", str(dest.relative_to(root))
            except Exception as ex:
                error = type(ex).__name__ + (
                    " " + str(ex) if isinstance(ex, ValueError) else ""
                )
                time.sleep(attempt + 1)
        return "missing", error

    stats = collections.Counter()
    with (v / ("acquisition-" + str(time.time_ns()) + ".jsonl")).open(
        "x"
    ) as log, concurrent.futures.ThreadPoolExecutor(12) as pool:
        pending = {pool.submit(worker, r): r for r in selected}
        for task in concurrent.futures.as_completed(pending):
            try:
                state, note = task.result()
            except Exception as ex:
                state, note = "rejected", type(ex).__name__
            stats[state] += 1
            print(
                json.dumps(
                    dict(name=pending[task]["file_name"], state=state, note=note)
                ),
                file=log,
                flush=True,
            )
            if sum(stats.values()) % 15 == 0:
                print(stats, flush=True)
    print(stats)


if __name__ == "__main__":
    acquire(*map(Path, sys.argv[1:]))
