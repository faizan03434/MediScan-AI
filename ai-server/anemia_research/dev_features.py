"""Extract fixed features on verified development inputs, without fitting statistics."""

import argparse
import platform
from pathlib import Path

import torch
import torchvision
from .data import development, save, sha
from .models import backbone, features, meta

ARCHS = ("color", "mobile", "b4")


def build(root, split, pin, weights, out):
    spec, parts = development(root, split, pin)
    if spec["target"] != "hb":
        raise ValueError("Hb split required")
    out.mkdir(parents=True, exist_ok=False)
    torch.use_deterministic_algorithms(True)
    torch.set_num_threads(3)
    config = {
        "freeze": pin,
        "torch": str(torch.__version__),
        "vision": str(torchvision.__version__),
        "python": platform.python_version(),
        "source": {
            name: sha(Path(__file__).with_name(name))
            for name in ["models.py", "data.py", "dev_features.py"]
        },
        "input": {key: [r["sha256"] for r in rows] for key, rows in parts.items()},
    }
    save(out / "inputs.json", config)
    for arch in ARCHS:
        cfg = meta(arch, "hb", pin)
        net = backbone(cfg, None if arch == "color" else weights / (arch + ".pth"))
        # Separate extract calls match the batch ordering of the archived mixed run.
        items = {
            k: features(rows, root, net, arch, k == "train", "cpu")
            for k, rows in parts.items()
        }
        torch.save(dict(meta=cfg, **items), out / (arch + ".pt"))
        print(arch, [tuple(x.shape) for x in items.values()], flush=True)
    save(out / "index.json", {f.name: sha(f) for f in out.iterdir()})
    print("cache pin", sha(out / "index.json"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ["root", "split", "weights", "out"]:
        parser.add_argument(key, type=Path)
    parser.add_argument("--pin", required=True)
    a = parser.parse_args()
    build(a.root, a.split, a.pin, a.weights, a.out)
