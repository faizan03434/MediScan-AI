"""Private CO2Wounds-V2 development experiment. Sanchez et al., doi:10.17632/s2w7rjwz49.2."""

import argparse
import hashlib
import io
import json
import platform
import time
import zipfile
from pathlib import Path
from urllib.request import urlopen

import numpy as np
import PIL
from PIL import Image
import torch
from torch import nn
from torch.nn import functional as F
import torchvision

MIRROR = "orvile/leprosy-chronic-wound-images-co2wounds-v2"
MANIFEST = "8e4624b0fe64cc615f3c0e0ce21620b2d629893df87fb209d7513eb4dbd8f856"
INIT = "047dcff4addef86ea5bc2eff13c9614dc11f47ab1160d0a71a25e7db994f4e1f"
WEIGHTS = "mobilenet_v3_small-047dcff4.pth"
BUNDLE = None
CONTRACT = dict(
    architecture="MobileNetV3Small-skip256-v1",
    labels=["background", "wound"],
    size=256,
    transform="RGB-bicubic-square-ImageNet",
    threshold=0.5,
    projection="bilinear-logits-align-corners-false",
    research_only=True,
    clinical_approved=False,
)
PLAN = dict(
    contract=CONTRACT,
    manifest=MANIFEST,
    initialization=INIT,
    seed=42,
    epochs=24,
    batch=16,
    patience=7,
    encoder_lr=0.0001,
    decoder_lr=0.001,
    weight_decay=0.001,
    optimizer="AdamW",
    augmentation="paired horizontal flip p=0.5 train only",
    loss="BCE + mean per-image soft Dice loss, smooth 1",
    selection="maximum mean resized validation Dice, earliest tie",
    test_evaluated=False,
)


def digest(b):
    return hashlib.sha256(b).hexdigest()


def save(path, obj):
    with path.open("x", encoding="utf8") as f:
        json.dump(obj, f, indent=2, sort_keys=True, allow_nan=False)


def block(i, o):
    return nn.Sequential(
        nn.Conv2d(i, o, 3, padding=1, bias=False),
        nn.GroupNorm(8, o),
        nn.SiLU(),
        nn.Conv2d(o, o, 3, padding=1, bias=False),
        nn.GroupNorm(8, o),
        nn.SiLU(),
    )


class Candidate(nn.Module):
    def __init__(self, initial=None):
        super().__init__()
        base = torchvision.models.mobilenet_v3_small(weights=None)
        if initial is not None:
            if digest(initial) != INIT:
                raise ValueError("unexpected initialization")
            base.load_state_dict(
                torch.load(io.BytesIO(initial), map_location="cpu", weights_only=True),
                strict=True,
            )
        self.encoder = base.features[:12]
        self.decoder = nn.ModuleList(
            [
                block(96 + 48, 64),
                block(64 + 24, 32),
                block(32 + 16, 24),
                block(24 + 16, 16),
                nn.Conv2d(16, 1, 1),
            ]
        )

    def forward(self, x):
        skips = []
        for i, layer in enumerate(self.encoder):
            x = layer(x)
            if i in (0, 1, 3, 8):
                skips.append(x)
        for layer, skip in zip(self.decoder, reversed(skips)):
            x = F.interpolate(
                x, size=skip.shape[-2:], mode="bilinear", align_corners=False
            )
            x = layer(torch.cat([x, skip], 1))
        return F.interpolate(
            self.decoder[-1](x), size=(256, 256), mode="bilinear", align_corners=False
        )


def pixels(im):
    return torch.from_numpy(
        np.array(im.convert("RGB").resize((256, 256), Image.Resampling.BICUBIC))
    ).permute(2, 0, 1)


def normalize(x):
    x = x.float() / 255
    return (x - x.new_tensor([0.485, 0.456, 0.406])[:, None, None]) / x.new_tensor(
        [0.229, 0.224, 0.225]
    )[:, None, None]


def key(path):
    return digest(Path(path).stem.encode())[:24]


def inputs(archive, manifest):
    if digest(manifest.read_bytes()) != MANIFEST:
        raise ValueError("split changed")
    rows = json.loads(manifest.read_bytes())["rows"]
    keys = [key(r["image"]) for r in rows]
    if (
        len(set(keys)) != 554
        or [r["split"] for r in rows] != ["train"] * 445 + ["val"] * 109
    ):
        raise ValueError("unexpected assignments")
    with zipfile.ZipFile(archive) as z:
        h = hashlib.sha256()
        for r in rows:
            for field in ("image", "mask"):
                h.update(hashlib.sha256(z.read(r[field])).digest())
    return rows, dict(keys=keys, content=h.hexdigest())


def mounted(root, keys):
    # Only read selected development files, even though the public mount includes test.
    dirs = [p for p in root.rglob("imgs") if (p.parent / "masks").is_dir()]
    if len(dirs) != 1:
        raise ValueError("expected one public mirror")

    def index(folder):
        paths = [
            p
            for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")
        ]
        found = {key(p): p for p in paths}
        if len(paths) != len(found) or not set(keys) <= found.keys():
            raise ValueError("ambiguous or missing development inputs")
        return found

    ims = index(dirs[0])
    masks = index(dirs[0].parent / "masks")
    for k in keys:
        yield ims[k].read_bytes(), masks[k].read_bytes()


def prepare(pairs, expected):
    h = hashlib.sha256()
    xs, ys = [], []
    for a, b in pairs:
        for data in (a, b):
            h.update(hashlib.sha256(data).digest())
        with Image.open(io.BytesIO(a)) as im, Image.open(io.BytesIO(b)) as mask:
            if (
                im.size != mask.size
                or im.getexif().get(274, 1) != 1
                or set(np.unique(np.array(mask))) != {0, 1}
            ):
                raise ValueError("invalid pair")
            xs.append(pixels(im))
            y = torch.from_numpy(
                np.array(mask.resize((256, 256), Image.Resampling.NEAREST))
            ).unsqueeze(0)
            if not y.any():
                raise ValueError("target vanished")
            ys.append(y)
    if h.hexdigest() != expected or len(xs) != 554:
        raise ValueError("development file digest mismatch")
    return torch.stack(xs), torch.stack(ys)


def train(pairs, expected, out, device, initial, smoke=False):
    out.mkdir(exist_ok=False)
    torch.manual_seed(PLAN["seed"])
    torch.backends.cudnn.benchmark = False
    torch.backends.cudnn.deterministic = True
    save(
        out / "plan.json",
        dict(
            PLAN,
            smoke=smoke,
            content=expected,
            device=str(device),
            hardware=torch.cuda.get_device_name(0)
            if device == "cuda"
            else platform.processor(),
            python=platform.python_version(),
            torch=str(torch.__version__),
            torchvision=str(torchvision.__version__),
            pillow=PIL.__version__,
            numpy=np.__version__,
            cuda=torch.version.cuda,
            cudnn=torch.backends.cudnn.version(),
            code=digest(Path(__file__).read_bytes()),
        ),
    )
    x, y = prepare(pairs, expected)
    model = Candidate(initial).to(device)
    opt = torch.optim.AdamW(
        [
            dict(params=model.encoder.parameters(), lr=PLAN["encoder_lr"]),
            dict(params=model.decoder.parameters(), lr=PLAN["decoder_lr"]),
        ],
        weight_decay=PLAN["weight_decay"],
    )
    history = []
    best = -1
    start = time.monotonic()
    batch = 2 if smoke else PLAN["batch"]
    for epoch in range(1, PLAN["epochs"] + 1):
        model.train()
        losses = []
        for idx in torch.randperm(445).split(batch):
            a, b = x[idx], y[idx]
            flip = torch.rand(len(a)) < 0.5
            a[flip], b[flip] = a[flip].flip(-1), b[flip].flip(-1)
            opt.zero_grad(set_to_none=True)
            logits = model(normalize(a.to(device)))
            target = b.to(device).float()
            p = logits.sigmoid()
            dice = (2 * (p * target).sum((1, 2, 3)) + 1) / (
                (p + target).sum((1, 2, 3)) + 1
            )
            loss = F.binary_cross_entropy_with_logits(logits, target) + 1 - dice.mean()
            if not torch.isfinite(loss):
                raise ValueError("invalid loss")
            loss.backward()
            opt.step()
            losses.append(loss.item())
            if smoke:
                save(
                    out / "smoke.json",
                    dict(loss=loss.item(), pairs=len(x), batch=batch),
                )
                print("One step OK", loss.item(), flush=True)
                return
        model.eval()
        with torch.no_grad():
            scores = []
            for idx in torch.arange(445, len(x)).split(batch):
                logits = model(normalize(x[idx].to(device)))
                if not torch.isfinite(logits).all():
                    raise ValueError("invalid validation output")
                pred = logits.sigmoid() >= 0.5
                target = y[idx].to(device).bool()
                scores.extend(
                    (
                        2
                        * (pred & target).sum((1, 2, 3))
                        / (pred.sum((1, 2, 3)) + target.sum((1, 2, 3)))
                    ).tolist()
                )
        score = float(np.mean(scores))
        row = dict(
            epoch=epoch,
            loss=float(np.mean(losses)),
            dice=score,
            seconds=time.monotonic() - start,
        )
        history.append(row)
        print(row, flush=True)
        if score > best:
            best = score
            selected = row
            state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        if epoch - selected["epoch"] >= PLAN["patience"]:
            break
    save(out / "history.json", history)
    path = out / "best.pt"
    with path.open("xb") as f:
        torch.save(
            dict(
                contract=CONTRACT,
                manifest=MANIFEST,
                epoch=selected["epoch"],
                state=state,
            ),
            f,
        )
    save(out / "selection.json", dict(best=selected, pin=digest(path.read_bytes())))
    save(out / "sha256.json", {p.name: digest(p.read_bytes()) for p in out.iterdir()})


def bundle(out, identity, spec):
    out.mkdir(exist_ok=False)
    code = Path(__file__).read_text(encoding="utf8")
    code = code.replace("BUNDLE = None", "BUNDLE = " + repr(spec), 1)
    compile(code, "train.py", "exec")
    (out / "train.py").write_text(code, encoding="utf8")
    save(
        out / "kernel-metadata.json",
        dict(
            id=identity,
            title=identity.split("/")[-1].replace("-", " ").title(),
            code_file="train.py",
            language="python",
            kernel_type="script",
            is_private=True,
            enable_gpu=True,
            enable_internet=True,
            dataset_sources=[MIRROR],
            competition_sources=[],
            kernel_sources=[],
        ),
    )


def main():
    torch.set_num_threads(2)
    if BUNDLE is not None:
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA required")
        with urlopen("https://download.pytorch.org/models/" + WEIGHTS, timeout=60) as f:
            initial = f.read(11000000)
        train(
            mounted(Path("/kaggle/input"), BUNDLE["keys"]),
            BUNDLE["content"],
            Path("/kaggle/working/fit"),
            "cuda",
            initial,
        )
        return
    ap = argparse.ArgumentParser()
    ap.add_argument("archive", type=Path)
    ap.add_argument("manifest", type=Path)
    ap.add_argument("out", type=Path)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--bundle", metavar="OWNER/SLUG")
    mode.add_argument("--smoke", action="store_true")
    mode.add_argument("--fit", action="store_true")
    args = ap.parse_args()
    rows, spec = inputs(args.archive, args.manifest)
    if args.bundle:
        bundle(args.out, args.bundle, spec)
    else:
        initial = (Path(torch.hub.get_dir()) / "checkpoints" / WEIGHTS).read_bytes()
        with zipfile.ZipFile(args.archive) as z:
            pairs = ((z.read(r["image"]), z.read(r["mask"])) for r in rows)
            train(
                pairs,
                spec["content"],
                args.out,
                "cuda" if torch.cuda.is_available() else "cpu",
                initial,
                args.smoke,
            )


if __name__ == "__main__":
    main()
