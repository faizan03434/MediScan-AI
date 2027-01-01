"""Qualify already cropped conjunctiva images. Never infer patient IDs or thresholds."""

import argparse
import csv
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path

from sklearn.model_selection import GroupShuffleSplit
from training.skin_data_audit import image_fingerprints, find_near_duplicates

LABELS = ["Non-anemic", "Anemic"]
FIELDS = ["path", "source", "label", "hb_g_dl", "patient_id", "session_id"]
SPLITS = ["train", "validation", "reserve"]


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def save(path, data):
    with path.open("x", encoding="utf8") as f:
        json.dump(data, f, sort_keys=True, indent=2, allow_nan=False)


def resolve(root, name):
    p = (root / name).resolve(strict=True)
    if (
        Path(name).is_absolute()
        or not p.is_relative_to(root.resolve())
        or not p.is_file()
    ):
        raise ValueError("unsafe image path")
    return p


def validate(row, target, grouping):
    if set(row) != set(FIELDS) or any(
        not isinstance(v, str) or v != v.strip() for v in row.values()
    ):
        raise ValueError("invalid manifest fields")
    if not row["path"] or not row["source"]:
        raise ValueError("missing provenance")
    for k in ("patient_id", "session_id"):
        if row[k].lower() in {"unknown", "none", "nan", "na", "n/a", "null", "-"}:
            raise ValueError("placeholder identifier")
    if grouping == "patient" and not row["patient_id"]:
        raise ValueError("missing patient ID")
    if grouping == "session" and not row["session_id"]:
        raise ValueError("missing session ID")
    if row["label"] not in LABELS + ([""] if target == "hb" else []):
        raise ValueError("unknown label")
    if row["hb_g_dl"] or target == "hb":
        v = float(row["hb_g_dl"])
        if not math.isfinite(v) or v <= 0:
            raise ValueError("invalid Hb")


def qualify(rows):
    """Link before deduplication so discarded copies cannot bridge splits."""
    by_pixel = defaultdict(list)
    parent = {r["path"]: r["path"] for r in rows}

    def root(p):
        while parent[p] != p:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    owners = {}
    for r in rows:
        by_pixel[r["pixel_sha256"]].append(r)
        for key in ("patient_id", "session_id", "pixel_sha256"):
            if r[key]:
                other = owners.setdefault((key, r[key]), r["path"])
                parent[root(other)] = root(r["path"])
    near = find_near_duplicates(rows, radius=4)
    for pair in near:
        parent[root(pair["left"])] = root(pair["right"])
    kept = []
    exclusions = {}
    for pixel, items in by_pixel.items():
        bad = [
            k
            for k in ("label", "hb_g_dl", "patient_id", "session_id")
            if len({float(r[k]) if k == "hb_g_dl" else r[k] for r in items if r[k]}) > 1
        ]
        if bad:
            exclusions[pixel] = bad
        else:
            kept.append(dict(items[0], group=root(items[0]["path"])))
    return kept, dict(
        input_count=len(rows),
        unique_pixels=len(by_pixel),
        conflicts=exclusions,
        near_pairs=near,
        retained=len(kept),
    )


def partition(rows, target, seed):
    """Balance source and (binary only) class counts, never model scores."""

    def strata(r):
        return (r["source"], r["label"] if target == "binary" else "")

    def take(pool, fraction):
        counts = Counter(map(strata, pool))
        best = None
        sampler = GroupShuffleSplit(n_splits=512, test_size=fraction, random_state=seed)
        for left, right in sampler.split(pool, groups=[r["group"] for r in pool]):
            seen = Counter(strata(pool[i]) for i in right)
            if any(not 0 < seen[k] < n for k, n in counts.items()):
                continue
            error = sum(abs(seen[k] - fraction * n) for k, n in counts.items())
            if best is None or error < best[0]:
                best = (error, left, right)
        if best is None:
            raise ValueError("insufficient independent groups per stratum")
        return [[pool[i] for i in side] for side in best[1:]]

    dev, reserve = take(rows, 0.15)
    train, val = take(dev, 0.15 / 0.85)
    return dict(zip(SPLITS, [train, val, reserve]))


def check(parts):
    for k in ("path", "group", "patient_id", "session_id", "pixel_sha256", "sha256"):
        owners = {}
        for name, rows in parts.items():
            for r in rows:
                if r[k] and owners.setdefault(r[k], name) != name:
                    raise ValueError("split leakage: " + k)


def prepare(csv_path, out, target, grouping, seed=42):
    if target not in ("hb", "binary") or grouping not in (
        "image",
        "patient",
        "session",
    ):
        raise ValueError("explicit target and grouping required")
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != FIELDS:
            raise ValueError("unexpected header")
        rows = sorted(reader, key=lambda r: r["path"])
    if not rows:
        raise ValueError("empty manifest")
    seen = set()
    for r in rows:
        validate(r, target, grouping)
        p = resolve(csv_path.parent, r["path"])
        if p in seen:
            raise ValueError("repeated path")
        seen.add(p)
        r.update(image_fingerprints(p))
    for key in ("patient_id", "session_id"):
        if any(r[key] for r in rows) and not all(r[key] for r in rows):
            raise ValueError("partial identifiers")
    kept, audit = qualify(rows)
    parts = partition(kept, target, seed)
    check(parts)
    out.mkdir(parents=True, exist_ok=False)
    save(out / "audit.json", audit)
    for k, v in parts.items():
        save(out / (k + ".json"), v)
    save(
        out / "freeze.json",
        dict(
            version=1,
            target=target,
            grouping=grouping,
            seed=seed,
            classes=LABELS if target == "binary" else [],
            source_sha256=sha(csv_path),
            sizes={k: len(v) for k, v in parts.items()},
            hashes={k: sha(out / (k + ".json")) for k in SPLITS + ["audit"]},
            research_only=True,
            clinical_approved=False,
        ),
    )
    print("freeze", sha(out / "freeze.json"), {k: len(v) for k, v in parts.items()})


def development(root, split, pin):
    if sha(split / "freeze.json") != pin:
        raise ValueError("freeze mismatch")
    spec = json.loads((split / "freeze.json").read_text())
    if (
        spec["version"] != 1
        or spec["target"] not in ("hb", "binary")
        or spec["classes"] != (LABELS if spec["target"] == "binary" else [])
    ):
        raise ValueError("invalid freeze")
    parts = {}
    for name in ("train", "validation"):
        path = split / (name + ".json")
        if sha(path) != spec["hashes"][name]:
            raise ValueError("partition mismatch")
        parts[name] = json.loads(path.read_text())
        for r in parts[name]:
            if sha(resolve(root, r["path"])) != r["sha256"]:
                raise ValueError("image mismatch")
    check(parts)
    return spec, parts


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--target", choices=["hb", "binary"], required=True)
    parser.add_argument(
        "--grouping", choices=["patient", "session", "image"], required=True
    )
    args = parser.parse_args()
    prepare(args.manifest, args.out, args.target, args.grouping)
