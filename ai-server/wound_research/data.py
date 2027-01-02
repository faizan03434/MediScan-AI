"""Version-specific CO2Wounds-V2 development audit. Never decode the test partition."""

from collections import Counter, defaultdict
from pathlib import PurePosixPath
import hashlib
import io
import json
import zipfile
import numpy as np
from PIL import Image
from .model import digest

SOURCE = "c64a2c198203e173d69213c1de13a857090578b69740f02246117ff56e441ccd"


def photo(z, name):
    with Image.open(io.BytesIO(z.read(name))) as im:
        if im.getexif().get(274, 1) != 1:
            raise ValueError("ambiguous mask orientation")
        return im.convert("RGB")


def pair(z, row):
    image = photo(z, row["image"])
    with Image.open(io.BytesIO(z.read(row["mask"]))) as im:
        mask = np.array(im)
    if (
        mask.shape != (image.height, image.width)
        or set(np.unique(mask)) != {0, 1}
        or digest(image.tobytes()) != row["rgb"]
        or digest(mask.tobytes()) != row["label"]
    ):
        raise ValueError("invalid image or binary mask")
    return image, mask.astype(bool)


def fingerprint(image):
    import cv2

    gray = np.asarray(
        image.convert("L").resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float32
    )
    a = cv2.dct(gray)[:8, :8].ravel()[1:]
    return int.from_bytes(np.packbits(a > np.median(a)).tobytes(), "big")


def qualify(rows, blocked):
    groups = defaultdict(list)
    for row in rows:
        groups[row["rgb"]].append(row)
    rejected = Counter()
    kept = []
    for group in groups.values():
        if any(r["receipt"] in blocked for r in group):
            reason = "test_member_match"
        elif len({r["split"] for r in group}) > 1:
            reason = "cross_split_pixels"
        elif len({r["label"] for r in group}) > 1:
            reason = "conflicting_masks"
        else:
            kept.append(group[0])
            rejected["exact_copies"] += len(group) - 1
            continue
        rejected[reason] += len(group)
    # Quarantine both ends of close cross-split pairs. Similarity is not identity.
    flags = set()
    links = 0
    train = [r for r in kept if r["split"] == "train"]
    for r in kept:
        if r["split"] == "val":
            for other in train:
                if (r["phash"] ^ other["phash"]).bit_count() <= 4:
                    flags.update((r["rgb"], other["rgb"]))
                    links += 1
    rejected["near_cross_split"] = len(flags)
    return [r for r in kept if r["rgb"] not in flags], dict(rejected), links


def audit(path):
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != SOURCE:
            raise ValueError("wrong archive")
    with zipfile.ZipFile(path) as z:

        def index(prefix):
            paths = [
                p
                for p in z.namelist()
                if ("/" + prefix + "/") in ("/" + p)
                and p.lower().endswith((".png", ".jpg", ".jpeg"))
            ]
            found = {PurePosixPath(p).stem: p for p in paths}
            if len(paths) != len(found):
                raise ValueError("ambiguous file stem")
            return found

        images = index("imgs")
        masks = index("masks")
        split = {s: index("split/" + s) for s in ("train", "val", "test")}
        dev = set(split["train"]) | set(split["val"])
        if (
            len(images) != 764
            or len(dev) != 607
            or len(split["test"]) != 157
            or dev != set(masks)
            or set(images) != dev | set(split["test"])
            or dev & set(split["test"])
            or set(split["train"]) & set(split["val"])
        ):
            raise ValueError("unrecognized development inventory")

        def receipt(name):
            meta = z.getinfo(name)
            return (meta.file_size, meta.CRC)

        blocked = {receipt(images[k]) for k in split["test"]}
        coco = json.loads(
            z.read(
                next(
                    p
                    for p in z.namelist()
                    if p.endswith("annotations/annotations.json")
                )
            )
        )
        annotations = {PurePosixPath(x["file_name"]).stem: x for x in coco["images"]}
        regions = Counter(x["image_id"] for x in coco["annotations"])
        if set(annotations) != dev or set(regions) != {
            x["id"] for x in annotations.values()
        }:
            raise ValueError("annotation alignment")
        rows = []
        for part in ("train", "val"):
            for k in sorted(split[part]):
                im = photo(z, images[k])
                copy = photo(z, split[part][k])
                ann = annotations[k]
                if (
                    im.size != copy.size
                    or im.tobytes() != copy.tobytes()
                    or im.size != (ann["width"], ann["height"])
                ):
                    raise ValueError("provider copy or dimensions")
                with Image.open(io.BytesIO(z.read(masks[k]))) as label:
                    mask = np.array(label)
                if mask.shape != (im.height, im.width) or set(np.unique(mask)) != {
                    0,
                    1,
                }:
                    raise ValueError("invalid label")
                rows.append(
                    dict(
                        image=images[k],
                        mask=masks[k],
                        split=part,
                        receipt=receipt(images[k]),
                        rgb=digest(im.tobytes()),
                        label=digest(mask.tobytes()),
                        phash=fingerprint(im),
                    )
                )
        kept, excluded, links = qualify(rows, blocked)
        return dict(
            source=SOURCE,
            provider_counts={s: len(v) for s, v in split.items()},
            regions=sum(regions.values()),
            annotation_fields=sorted(coco["images"][0]),
            categories=[c["name"] for c in coco["categories"]],
            excluded=excluded,
            counts=dict(Counter(x["split"] for x in kept)),
            near_pairs=links,
            patient_identity_verified=False,
            test_evaluated=False,
            rows=kept,
        )
