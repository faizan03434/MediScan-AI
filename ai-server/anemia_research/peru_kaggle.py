"""Materialize private Kaggle metadata locally. This command never uploads."""

import argparse
import io
import json
import re
import zipfile
from pathlib import Path
from .peru_expand import inventory, SIZE, URL, sha
from .peru_bundle import ATTRIBUTION, save


def ref(owner, slug):
    if not re.fullmatch("[a-zA-Z0-9_-]+", owner) or not re.fullmatch(
        "[a-z0-9-]{6,50}", slug
    ):
        raise ValueError("invalid Kaggle reference")
    return owner + "/" + slug


def kernel(owner, title, script, source=None):
    return dict(
        id=ref(owner, title.lower().replace(" ", "-")),
        title=title,
        code_file=script,
        language="python",
        kernel_type="script",
        is_private=True,
        enable_gpu=source is not None,
        enable_internet=source is None,
        dataset_sources=[source] if source else [],
        competition_sources=[],
        kernel_sources=[],
    )


def prepare(root, v, owner, tag):
    """Emit ranges only for missing eligible members. No source identifiers or Hb."""
    stage = v / "cpu-stage"
    rows, *_ = inventory(root)
    tail = (root / "phase2-v1/peru-tail.bin").read_bytes()
    with zipfile.ZipFile(io.BytesIO(tail)) as z:
        entries = z.infolist()
    ranges = {
        Path(f.filename).name: (
            f.header_offset + SIZE - len(tail),
            g.header_offset + SIZE - len(tail) - 1,
        )
        for f, g in zip(entries, entries[1:])
        if f.filename.endswith(".png")
    }
    items = []
    for r in rows:
        name = r["file_name"]
        if any(
            (d / "images_raw" / name).exists()
            for d in [v, root / "phase3b-v1", root / "phase3-v1"]
        ):
            continue
        items.append([*ranges[name], r["sha256"], int(r["width"]), int(r["height"])])
    if not items:
        raise ValueError("no acquisition needed")
    script = Path(__file__).with_name("peru_ranges.py").read_text()
    stage.mkdir(parents=True, exist_ok=False)
    text = (
        f"# {ATTRIBUTION}\nfrom pathlib import Path\n"
        + script
        + f'\nfetch({items!r},{URL!r},{SIZE},Path("/kaggle/working"))\n'
    )
    (stage / "prepare.py").open("x", encoding="utf8").write(text)
    save(
        stage / "kernel-metadata.json",
        kernel(owner, "MediScan ROI Input Prep " + tag, "prepare.py"),
    )


def metadata(v, owner, tag):
    d = v / "dataset"
    stage = v / "kernel"
    check = json.loads((v / "verification.json").read_text())["files"]
    expected = {"development.json", "encoder.pth", "NOTICE.txt", "roi.npz"}
    if set(check) != expected or {p.name for p in d.iterdir()} != expected:
        raise ValueError("unreviewed dataset files")
    if any(sha(d / k) != h for k, h in check.items()):
        raise ValueError("dataset changed")
    if {p.name for p in stage.iterdir()} != {"train_roi.py"}:
        raise ValueError("unreviewed kernel files")
    smoke = json.loads((v / "smoke/metrics.json").read_text())
    if not smoke["smoke"] or smoke["manifest"] != check["development.json"]:
        raise ValueError("missing matching smoke")
    source = ref(owner, "mediscan-roi-development-" + tag.lower().replace(" ", "-"))
    save(
        d / "dataset-metadata.json",
        dict(
            title="MediScan ROI Development " + tag,
            id=source,
            licenses=[dict(name="other")],
            description=ATTRIBUTION
            + " See NOTICE.txt for separate encoder attribution. No patient or visit table.",
        ),
    )
    save(
        stage / "kernel-metadata.json",
        kernel(owner, "MediScan ROI Segmentation " + tag, "train_roi.py", source),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["prepare", "metadata"])
    parser.add_argument("root", type=Path)
    parser.add_argument("phase", type=Path)
    parser.add_argument("owner")
    parser.add_argument("tag", help="fresh alphanumeric run suffix")
    a = parser.parse_args()
    if a.mode == "prepare":
        prepare(a.root, a.phase, a.owner, a.tag)
    else:
        metadata(a.phase, a.owner, a.tag)
