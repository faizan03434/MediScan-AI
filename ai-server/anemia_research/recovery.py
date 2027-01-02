"""Strict second intake of previously excluded Eyes-Defy-Anemia records only."""

import argparse
import io
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile
import zlib

import cv2
import numpy as np
from PIL import Image, ImageOps

from training.skin_data_audit import image_fingerprints, find_near_duplicates
from .data import development, save, sha

INTAKE = "4022ec446c115cfac7b66d44ef35a52461b5e8ce0520316fbf7879cc3b8a082f"


def metadata(workbook, allowed):
    """Filter by column A before resolving any measurements or clinical fields."""
    with ZipFile(workbook) as z:
        xml = z.read("xl/worksheets/sheet1.xml")
        strings = z.read("xl/sharedStrings.xml")
    table = re.findall(rb"<si[ >].*?</si>", strings, re.S)

    def cell(row, column):
        raw = re.search(rb'<c r="' + column + rb'\d+"([^>]*?)>(.*?)</c>', row, re.S)
        if not raw:
            return None
        v = re.search(rb"<v>(.*?)</v>", raw[2])
        if not v:
            return None
        if b't="s"' in raw[1]:
            return "".join(ET.fromstring(table[int(v[1])]).itertext())
        return v[1].decode()

    found = {}
    for row in re.findall(rb"<row [^>]*>.*?</row>", xml, re.S):
        value = cell(row, b"A")
        if value == "Number":
            if cell(row, b"B") != "Hgb":
                raise ValueError("workbook schema")
            continue
        if value is None:
            continue
        if not re.fullmatch(r"\d+(\.0+)?", value):
            raise ValueError("unexpected Number")
        number = int(float(value))
        if number not in allowed:
            continue
        if number in found:
            raise ValueError("duplicate record")
        hb = cell(row, b"B")
        if hb == "_":
            hb = None
        else:
            hb = float(hb.replace(",", "."))
            if not np.isfinite(hb) or hb <= 0:
                raise ValueError("invalid measurement")
        found[number] = hb
    if set(found) != set(allowed):
        raise ValueError("missing record")
    return found


def segment(raw):
    """Strip ancillary metadata only after validating PNG structure and CRC."""
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("invalid signature")
    buf = bytearray(raw[:8])
    offset = 8
    bad = False
    kinds = []
    while offset < len(raw):
        end = offset + int.from_bytes(raw[offset : offset + 4], "big") + 12
        if end > len(raw):
            raise ValueError("truncated")
        data = raw[offset + 4 : end - 4]
        kind = data[:4]
        kinds.append(kind)
        if zlib.crc32(data) != int.from_bytes(raw[end - 4 : end], "big"):
            if kind != b"iCCP":
                raise ValueError("corrupt PNG")
            bad = True
        if kind in (b"IHDR", b"IDAT", b"IEND", b"PLTE"):
            buf.extend(raw[offset:end])
        elif kind in (b"tRNS", b"acTL") or not kind[:1].islower():
            raise ValueError("unsupported PNG")
        offset = end
    if (
        not kinds
        or kinds[0] != b"IHDR"
        or kinds[-1] != b"IEND"
        or kinds.count(b"IEND") != 1
    ):
        raise ValueError("missing PNG boundary")
    with Image.open(io.BytesIO(buf)) as im:
        if im.mode not in ("RGB", "RGBA") or im.width * im.height > 25000000:
            raise ValueError("unsupported representation")
        return np.array(im), bad


def recover(a, original):
    """Accept only an existing white-matte segment verified against the source photo."""
    if a.ndim != 3 or a.shape[2] not in (3, 4) or a.dtype != np.uint8:
        raise ValueError("invalid segment")
    if a.shape[2] == 4 and a[:, :, 3].min() < 128:
        raise ValueError("has alpha background")
    rgb = a[:, :, :3]
    white = (rgb.min(2) == 255).astype(np.uint8)
    # Only remove pure white reachable from the outside. Keep enclosed highlights.
    padded = np.pad(white, 1, constant_values=1)
    cv2.floodFill(padded, None, (0, 0), 2, flags=4)
    foreground = padded[1:-1, 1:-1] != 2
    if not 0.005 < foreground.mean() < 0.5:
        raise ValueError("no clear white matte")
    _, _, stats, _ = cv2.connectedComponentsWithStats(foreground.astype(np.uint8))
    if stats[1:, 4].max() < 0.99 * foreground.sum():
        raise ValueError("fragmented region")
    source = ImageOps.exif_transpose(original).convert("RGB")
    h, w = foreground.shape
    if abs(source.width / source.height - w / h) > 0.01:
        raise ValueError("aspect mismatch")
    aligned = np.asarray(source.resize((w, h), Image.Resampling.BICUBIC))
    diff = np.abs(rgb.astype(np.int16) - aligned).mean(2)
    mae = float(diff[foreground].mean())
    if mae > 12 or float(diff[~foreground].mean()) < 30:
        raise ValueError("photo does not corroborate segment")
    crop = np.where(foreground[:, :, None], rgb, 0)
    return Image.fromarray(crop).crop(Image.fromarray(foreground).getbbox()), mae


def audit(base, originals, out, pin):
    root = base / "cohort2"
    _, parts = development(root, base / "split2", pin)
    if sha(root / "intake.json") != INTAKE:
        raise ValueError("intake identity")
    prior = json.loads((root / "intake.json").read_text())
    excluded = dict(prior["excluded"])
    dev = {Path(r["path"]).stem: r for rows in parts.values() for r in rows}
    if len(dev) != 158 or len(excluded) != 32 or dev.keys() & excluded.keys():
        raise ValueError("allowlist mismatch")
    src = base / "members" / "dataset anemia"
    records = {}
    for site in ("India", "Italy"):
        book = src / site / (site + ".xlsx")
        if sha(book) != prior["workbooks"][site]:
            raise ValueError("changed workbook")
        allowed = {
            int(k.split("-")[1])
            for k in dev.keys() | excluded.keys()
            if k.startswith(site + "-")
        }
        records.update({f"{site}-{i}": v for i, v in metadata(book, allowed).items()})
    for key, r in dev.items():
        if float(r["hb_g_dl"]) != records[key]:
            raise ValueError("Hb linkage changed")
    with ZipFile(base / "eyes-tail.bin") as directory:
        inventory = {m.filename: m.CRC for m in directory.infolist()}
    out.mkdir(parents=True, exist_ok=False)
    (out / "crops").mkdir()
    log = {}
    new = []
    names = set()
    for key in sorted(records):
        site, number = key.split("-")
        prefix = f"dataset anemia/{site}/{number}/"
        members = [n for n in inventory if n.startswith(prefix)]
        photos = [n for n in members if n.endswith(".jpg")]
        rois = [n for n in members if n.endswith(".png") and "forniceal" not in n]
        if len(photos) != 1 or not rois:
            raise ValueError("unexpected record structure")
        if Path(photos[0]).name in names:
            raise ValueError("reused photograph name")
        names.add(Path(photos[0]).name)
        info = log[key] = dict(
            members=members,
            forniceal=any("forniceal" in n for n in members),
            palpebral=len(rois),
            previous=excluded.get(key, "development"),
        )
        if key in dev:
            info["sha256"] = prior["members"][key]
            continue
        if len(rois) != 1:
            raise ValueError("ambiguous recovery")
        photo = originals / photos[0]
        roi = base / "members" / rois[0]
        if (
            zlib.crc32(photo.read_bytes()) != inventory[photos[0]]
            or zlib.crc32(roi.read_bytes()) != inventory[rois[0]]
        ):
            raise ValueError("member CRC mismatch")
        a, bad = segment(roi.read_bytes())
        info.update(
            original=sha(photo),
            sha256=sha(roi),
            bad_iccp=bad,
            channels=a.shape[2],
            min_alpha=int(a[:, :, 3].min()) if a.shape[2] == 4 else None,
        )
        if records[key] is None:
            info["decision"] = "missing Hb"
            continue
        with Image.open(photo) as source:
            crop, mae = recover(a, source)
        dest = out / "crops" / (key + ".png")
        crop.save(dest)
        info.update(decision="recovered, unassigned", pixel_mae=mae)
        new.append(
            dict(
                path=dest.relative_to(out).as_posix(),
                record=key,
                source=site,
                label="",
                hb_g_dl=records[key],
                patient_id="",
                session_id="",
                **image_fingerprints(dest),
            )
        )
    old = [dict(r, record=k) for k, r in dev.items()]
    all_rows = old + new
    groups = {}
    for r in all_rows:
        groups.setdefault(r["pixel_sha256"], []).append(r)
    repeated = [g for g in groups.values() if len(g) > 1]
    near = find_near_duplicates(all_rows, radius=4)
    conflicts = sum(len({float(r["hb_g_dl"]) for r in g}) > 1 for g in repeated)
    assignments = {r["path"]: part for part, rows in parts.items() for r in rows}
    crossing = [
        pair
        for pair in near
        if pair["left"] in assignments
        and pair["right"] in assignments
        and assignments[pair["left"]] != assignments[pair["right"]]
    ]
    if crossing or repeated:
        raise ValueError("leakage or duplicate requires review")
    save(
        out / "audit.json",
        dict(
            records=log,
            unique_pixels=len(groups),
            conflicts=conflicts,
            near=near,
            crossing=crossing,
            freeze=pin,
            source_sha256=sha(Path(__file__)),
            workbook_sha256=prior["workbooks"],
            archive_directory_sha256=sha(base / "eyes-tail.bin"),
        ),
    )
    save(
        out / "manifest.json",
        dict(
            freeze=pin,
            development=assignments,
            recovered_unassigned=new,
            known_patient_identity=False,
            research_only=True,
            clinical_approved=False,
        ),
    )
    save(
        out / "hashes.json",
        {f.relative_to(out).as_posix(): sha(f) for f in out.rglob("*") if f.is_file()},
    )
    print(
        "Recovered",
        len(new),
        "unique",
        len(groups),
        "near",
        len(near),
        "crossing",
        len(crossing),
        "ICC issues",
        sum(bool(i.get("bad_iccp")) for i in log.values()),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for arg in ("base", "originals", "out"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--pin", required=True)
    args = parser.parse_args()
    audit(args.base, args.originals, args.out, args.pin)
