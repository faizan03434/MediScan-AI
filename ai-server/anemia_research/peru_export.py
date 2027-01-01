"""Assemble a self-contained Kaggle script from approved model definitions."""

import inspect
from pathlib import Path
import sys
from . import segmentation as seg
from .conjunctiva import ConjunctivaDataError
from .peru_expand import sha


def export(data, stage):
    source = Path(__file__).with_name("peru_training.py").read_text()
    before, rest = source.split("# MODEL_START")
    _, after = rest.split("# MODEL_END")
    prefix = (
        f"ARCHITECTURE={seg.ARCHITECTURE!r}\nENCODER_SHA256={seg.ENCODER_SHA256!r}\n"
    )
    prefix += "from torch import nn\nimport torch.nn.functional as F\nfrom torchvision.models import mobilenet_v3_small\n"
    functions = [
        ConjunctivaDataError,
        seg.ConjunctivaSegmentationError,
        seg.sha256_bytes,
        seg._ConvBlock,
        seg.ConjunctivaUNet,
        seg.paired_augment,
        seg.tversky_loss,
        seg.segmentation_loss,
        seg.binary_metrics,
    ]
    script = (
        before + prefix + "\n\n".join(inspect.getsource(f) for f in functions) + after
    ).replace("BUNDLE_PIN", sha(data / "development.json"))
    compile(script, "train_roi.py", "exec")
    stage.mkdir(exist_ok=False)
    (stage / "train_roi.py").open("x", encoding="utf8", newline="\n").write(script)


if __name__ == "__main__":
    export(*map(Path, sys.argv[1:]))
