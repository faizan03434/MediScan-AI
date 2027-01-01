"""Eyes-Defy-Anemia v1 adapter for the expanded 'dataset anemia' directory."""

import argparse
import csv
import hashlib
import io
import re
import zlib
from pathlib import Path

import openpyxl
from PIL import Image

from .data import FIELDS, save, sha


def decode(raw):
    # Some provider PNGs contain invalid iCCP metadata. Never ignore pixel CRC errors.
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("invalid PNG")
    buf = bytearray(raw[:8])
    pos = 8
    bad_profile = False
    while pos < len(raw):
        end = pos + 12 + int.from_bytes(raw[pos : pos + 4], "big")
        if end > len(raw):
            raise ValueError("truncated PNG")
        chunk = raw[pos + 4 : end - 4]
        if zlib.crc32(chunk) != int.from_bytes(raw[end - 4 : end], "big"):
            if chunk[:4] != b"iCCP":
                raise ValueError("bad PNG checksum")
            bad_profile = True
        if chunk[:4] in {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS"}:
            buf.extend(raw[pos:end])
        elif not chunk[:1].islower():
            raise ValueError("unknown critical chunk")
        pos = end
    with Image.open(io.BytesIO(buf)) as im:
        if im.mode != "RGBA" or im.width * im.height > 25000000:
            raise ValueError("expected RGBA segment")
        im.load()
        alpha = im.getchannel("A").point(lambda a: 255 if a >= 128 else 0)
        box = alpha.getbbox()
        if not box or alpha.getextrema() != (0, 255):
            raise ValueError("invalid mask")
        crop = im.convert("RGB").crop(box)
        bg = Image.new("RGB", crop.size)
        bg.paste(crop, mask=alpha.crop(box))
        return bg, bad_profile


def convert(source, out):
    out.mkdir(parents=True, exist_ok=False)
    audit = {"workbooks": {}, "members": {}, "excluded": [], "bad_profiles": 0}
    rows = []
    for site, count in [("India", 95), ("Italy", 123)]:
        workbook = source / site / (site + ".xlsx")
        audit["workbooks"][site] = sha(workbook)
        book = openpyxl.load_workbook(workbook, read_only=True, data_only=True)
        try:
            it = book.active.values
            if tuple(next(it)[:5]) != ("Number", "Hgb", "Gender", "Age", "Note"):
                raise ValueError("schema change")
            records = {}
            for row in it:
                if not any(v is not None for v in row):
                    continue
                number = int(row[0])
                if number != row[0] or number in records:
                    raise ValueError("ambiguous number")
                records[number] = row[1]
        finally:
            book.close()
        if set(records) != set(range(1, count + 1)):
            raise ValueError("unexpected cohort index")
        for n, hb in sorted(records.items()):
            folder = source / site / str(n)
            matches = [
                f
                for f in folder.glob("*.png")
                if "forniceal" not in f.name
                and f.name.endswith(
                    (
                        "_palpebral.png",
                        "_papebral.png",
                        "_palplebral.png",
                        "_palpebral(1).png",
                    )
                )
            ]
            key = f"{site}-{n}"
            if not matches:
                raise ValueError("incomplete archive")
            if len(matches) > 1:
                crops = [decode(f.read_bytes())[0] for f in matches]
                if any(
                    (c.size, c.tobytes()) != (crops[0].size, crops[0].tobytes())
                    for c in crops
                ):
                    audit["excluded"].append([key, "ambiguous masks"])
                    continue
                matches.sort()
            if hb == "_":
                audit["excluded"].append([key, "missing Hb"])
                continue
            value = str(hb).replace(",", ".")
            if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", value) or float(value) <= 0:
                raise ValueError("invalid Hb")
            raw = matches[0].read_bytes()
            try:
                crop, bad = decode(raw)
            except ValueError as exc:
                if str(exc) not in {"invalid mask", "expected RGBA segment"}:
                    raise
                audit["excluded"].append([key, str(exc)])
                continue
            audit["members"][key] = hashlib.sha256(raw).hexdigest()
            audit["bad_profiles"] += int(bad)
            name = key + ".png"
            crop.save(out / name)
            rows.append([name, site, "", float(value), "", ""])
    save(out / "intake.json", audit)
    with (out / "manifest.csv").open("x", newline="", encoding="utf8") as f:
        writer = csv.writer(f)
        writer.writerow(FIELDS)
        writer.writerows(rows)
    print(
        "retained",
        len(rows),
        "exclusions",
        len(audit["excluded"]),
        "bad profiles",
        audit["bad_profiles"],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    convert(args.source, args.out)
