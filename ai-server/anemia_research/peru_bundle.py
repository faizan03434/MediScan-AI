"""Build an anonymous offline training dataset, preserving the Phase 3B grouping."""

import csv
import argparse
import collections
import hashlib
import json
import io
from pathlib import Path
import numpy as np
from PIL import Image

from .peru_expand import inventory, sha, PINS
from .conjunctiva import (
    load_tables,
    validate_polygons,
    rasterize_polygons,
    validate_mask,
    verify_record,
)
from .segmentation import ENCODER_SHA256

ATTRIBUTION = "Valles, Miguel; Injante, Richard; Farro-Roque, Maria Elena; Rodriguez, Ciro; Navarro-Cabrera, Jorge Raul (2026). Palpebral Conjunctiva Images, Polygon Segmentations, and Clinical Hemoglobin Records from Peruvian Pregnant Women for Anemia Detection. Mendeley Data v1. https://doi.org/10.17632/pvzy2yvk8s.1 CC BY 4.0 https://creativecommons.org/licenses/by/4.0/ . Changes: development subset, removed metadata and names, resized RGB, rasterized polygons. Private research only. No endorsement."
PARTS = ("train", "validation")


def save(path, obj):
    with path.open("x", encoding="utf8") as f:
        json.dump(obj, f, indent=2, sort_keys=True, allow_nan=False)


def assign(rows, previous):
    blocked = previous["test"]
    people = {r["patient_id"] for r in blocked}
    hashes = {r["sha256"] for r in blocked}
    seen = set()
    owners = {}
    for key in PARTS:
        for r in previous[key]:
            if owners.setdefault(r["patient_id"], key) != key:
                raise ValueError("existing crossing")
    for r in rows:
        h = r["sha256"]
        if r["patient_id"] in people or h in hashes or h in seen:
            raise ValueError("protected or duplicate identity")
        seen.add(h)
    required = {r["sha256"] for k in PARTS for r in previous[k]}
    if not required <= seen:
        raise ValueError("missing previous development row")
    all_ids = {r["patient_id"] for r in rows}
    remaining = sorted(
        all_ids - owners.keys(),
        key=lambda pid: hashlib.sha256(("42:" + pid).encode()).hexdigest(),
    )
    n = max(
        0, round(0.2 * len(all_ids)) - sum(k == "validation" for k in owners.values())
    )
    for i, pid in enumerate(remaining):
        owners[pid] = "validation" if i < n else "train"
    return owners


def mask_for(row, ann):
    w, h = int(row["width"]), int(row["height"])
    validate_polygons(ann, w, h, row["file_name"])
    if ann["image_id"] != int(row["image_id"]) or ann["category_id"] != 1:
        raise ValueError("COCO linkage")
    mask = rasterize_polygons((w, h), ann["segmentation"])
    validate_mask(mask)
    m = np.asarray(Image.fromarray(mask).resize((384, 384), Image.Resampling.NEAREST))
    if not (m > 127).any():
        raise ValueError("empty resized target")
    return m


def phase(root, v):
    rows, one, previous, ann, quarantine = inventory(root)
    owners = assign(rows, previous)
    if any(owners[r["patient_id"]] != k for k in PARTS for r in one[k]):
        raise ValueError("original assignment changed")
    local = v / "prepared2"
    local.mkdir(exist_ok=False)
    ordered = sorted(
        rows,
        key=lambda r: hashlib.sha256(("peru-v1:" + r["sha256"]).encode()).hexdigest(),
    )
    with (root / "phase2-v1/peru-metadata1/patients_clinical_data.csv").open(
        encoding="utf-8-sig"
    ) as stream:
        visits = {
            (r["patient_id"], r["visit_number"], r["visit_date"]): r
            for r in csv.DictReader(stream)
        }
    masks = []
    private = []
    for r in ordered:
        key = (r["patient_id"], r["visit_number"], r["visit_date"])
        if float(visits[key]["hemoglobina_gdl"]) != float(r["hemoglobina_gdl"]):
            raise ValueError("visit mismatch")
        masks.append(mask_for(r, ann[int(r["image_id"])]))
        private.append(
            {k: r[k] for k in ("file_name", "sha256", "patient_id", "image_id")}
            | {"split": owners[r["patient_id"]]}
        )
    np.save(local / "masks.npy", np.stack(masks), allow_pickle=False)
    save(
        local / "private.json",
        dict(
            pins=PINS,
            seed=42,
            development=private,
            quarantined_patients=sorted(quarantine),
            reserve_hash=PINS[0],
            reserve_count=len(previous["test"]),
            full_archive_verified=False,
        ),
    )
    print(
        "patients",
        collections.Counter(owners.values()),
        "images",
        collections.Counter(i["split"] for i in private),
    )


def pixels(root, v, row, tables, remote, report):
    for src in [root / "phase3-v1", root / "phase3b-v1", v]:
        path = src / "images_raw" / row["file_name"]
        if not path.exists():
            continue
        raw = path.read_bytes()
        verify_record(row, raw, tables)
        with Image.open(io.BytesIO(raw)) as im:
            return np.array(
                im.convert("RGB").resize((384, 384), Image.Resampling.BICUBIC)
            ), src.name
    digest = row["sha256"]
    if digest not in report or "error" in report[digest]:
        raise FileNotFoundError("pending acquisition")
    rec = report[digest]
    path = remote / (digest + ".png")
    if sha(path) != rec["resized"] or (rec["width"], rec["height"]) != (
        int(row["width"]),
        int(row["height"]),
    ):
        raise ValueError("remote verification mismatch")
    with Image.open(path) as im:
        if im.format != "PNG" or im.mode != "RGB" or im.size != (384, 384):
            raise ValueError("invalid remote RGB")
        return np.array(im), "remote_verified"


def assemble(root, v, out, remote):
    rows, _, previous, _, _ = inventory(root)
    owners = assign(rows, previous)
    lookup = {r["file_name"]: r for r in rows}
    prepared = v / "prepared2"
    data = json.loads((prepared / "private.json").read_text())
    masks = np.load(prepared / "masks.npy", allow_pickle=False)
    report = json.loads((remote / "range_report.json").read_text()) if remote else {}
    tables = load_tables(root / "phase2-v1/peru-metadata1")
    values = []
    records = []
    sources = []
    missing = []
    ids = {
        pid: i
        for i, pid in enumerate(
            sorted(
                owners, key=lambda x: hashlib.sha256(("unit:" + x).encode()).hexdigest()
            )
        )
    }
    by_pixel = set()
    if len(masks) != len(lookup) or len(data["development"]) != len(lookup):
        raise ValueError("incomplete inventory")
    for ref in data["development"]:
        r = lookup[ref["file_name"]]
        if ref["sha256"] != r["sha256"] or ref["split"] != owners[r["patient_id"]]:
            raise ValueError("source mismatch")
        try:
            x, source = pixels(root, v, r, tables, remote, report)
        except FileNotFoundError:
            missing.append(r["sha256"])
            continue
        digest = hashlib.sha256(x.tobytes()).hexdigest()
        if digest in by_pixel:
            raise ValueError("resized RGB collision")
        by_pixel.add(digest)
        records.append(dict(split=ref["split"], group=ids[r["patient_id"]], rgb=digest))
        values.append(x)
        sources.append(source)
    if missing:
        raise ValueError(f"{len(missing)} pending inputs")
    out.mkdir(exist_ok=False)
    with (out / "roi.npz").open("xb") as f:
        np.savez_compressed(f, images=np.stack(values), masks=masks)
    encoder = root / "phase3-v1/encoder_mobilenet_v3_small.pth"
    if sha(encoder) != ENCODER_SHA256:
        raise ValueError("bad encoder")
    (out / "encoder.pth").open("xb").write(encoder.read_bytes())
    save(
        out / "development.json",
        dict(
            rows=records,
            arrays=sha(out / "roi.npz"),
            encoder=ENCODER_SHA256,
            source=ATTRIBUTION,
        ),
    )
    (out / "NOTICE.txt").open("x").write(
        ATTRIBUTION
        + "\nEncoder: torchvision MobileNetV3 Small IMAGENET1K_V1, https://download.pytorch.org/models/mobilenet_v3_small-047dcff4.pth . No redistribution of this private training bundle.\n"
    )
    save(
        out.parent / "verification.json",
        dict(
            sources=sources,
            counts=collections.Counter(sources),
            inputs=sha(prepared / "private.json"),
            files={p.name: sha(p) for p in out.iterdir()},
        ),
    )
    print(
        "verified",
        collections.Counter(sources),
        "manifest",
        sha(out / "development.json"),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("phase", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--remote", type=Path)
    a = parser.parse_args()
    if a.out:
        assemble(a.root, a.phase, a.out, a.remote)
    else:
        phase(a.root, a.phase)
