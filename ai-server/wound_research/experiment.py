"""CPU-only development fit and native-resolution replay on the pinned release."""

import argparse
import json
import platform
import time
import zipfile
from pathlib import Path
import numpy as np
import PIL
from PIL import Image
import torch
from torch.utils.data import DataLoader, TensorDataset
from training.train_wound_unet_research import (
    segmentation_loss,
    binary_scores,
    WoundUNet,
)
from .data import audit, pair, SOURCE
from .model import segment, tensor, digest, load, CONTRACT, SIZE

PLAN = dict(
    seed=42,
    epochs=24,
    patience=7,
    batch=16,
    lr=0.0005,
    weight_decay=0.001,
    threads=2,
    loss="BCE plus batch soft Dice",
    selection="maximum mean resized validation Dice, earliest tie",
    flip_probability=0.5,
    source=SOURCE,
    contract=CONTRACT,
    test_evaluated=False,
)


def save(path, obj):
    with path.open("x", encoding="utf8") as f:
        json.dump(obj, f, indent=2, sort_keys=True, allow_nan=False)


def dataset(z, rows):
    xs, ys = [], []
    for r in rows:
        image, mask = pair(z, r)
        xs.append(tensor(image))
        y = np.array(
            Image.fromarray(mask).resize((SIZE, SIZE), Image.Resampling.NEAREST)
        )
        if not y.any():
            raise ValueError("label vanished")
        ys.append(torch.from_numpy(y).float().unsqueeze(0))
    return TensorDataset(torch.stack(xs), torch.stack(ys))


def fit(train, val, manifest, out):
    model = WoundUNet()
    opt = torch.optim.AdamW(
        model.parameters(), lr=PLAN["lr"], weight_decay=PLAN["weight_decay"]
    )
    batches = DataLoader(train, batch_size=PLAN["batch"], shuffle=True)
    history = []
    best = -1
    start = time.perf_counter()
    for epoch in range(1, PLAN["epochs"] + 1):
        model.train()
        losses = []
        for x, y in batches:
            flip = torch.rand(len(x)) < PLAN["flip_probability"]
            x[flip], y[flip] = x[flip].flip(-1), y[flip].flip(-1)
            opt.zero_grad(set_to_none=True)
            loss = segmentation_loss(model(x), y)
            if not torch.isfinite(loss):
                raise ValueError("nonfinite loss")
            loss.backward()
            opt.step()
            losses.append(loss.item())
        model.eval()
        with torch.no_grad():
            dice, iou = [], []
            for x, y in DataLoader(val, batch_size=PLAN["batch"]):
                a, b = binary_scores((model(x).sigmoid() >= 0.5).float(), y)
                dice.extend(a.tolist())
                iou.extend(b.tolist())
        score = float(np.mean(dice))
        current = dict(
            epoch=epoch,
            dice=score,
            iou=float(np.mean(iou)),
            loss=float(np.mean(losses)),
        )
        history.append(current)
        print(current, flush=True)
        if score > best:
            best = score
            selected = current
            state = {k: v.detach().clone() for k, v in model.state_dict().items()}
        if epoch - selected["epoch"] >= PLAN["patience"]:
            break
    save(out / "history.json", history)
    path = out / "best.pt"
    with path.open("xb") as f:
        torch.save(
            dict(
                state=state,
                contract=CONTRACT,
                epoch=selected["epoch"],
                manifest=manifest,
            ),
            f,
        )
    pin = digest(path.read_bytes())
    save(
        out / "selection.json",
        dict(
            pin=pin,
            manifest=manifest,
            best=selected,
            seconds=time.perf_counter() - start,
        ),
    )
    return path, pin


def overlap(p, y):
    if p.shape != y.shape or p.dtype != bool or y.dtype != bool or not y.any():
        raise ValueError("invalid segmentation pair")
    tp = int((p & y).sum())
    a, b = int(p.sum()), int(y.sum())
    return dict(
        dice=2 * tp / (a + b),
        iou=tp / (a + b - tp),
        precision=tp / max(1, a),
        recall=tp / b,
        empty=a == 0,
        relative_pixel_error=abs(a - b) / b,
    )


def evaluate(model, z, rows, out):
    results = []
    for row in rows:
        image, target = pair(z, row)
        pred = segment(model, image)
        results.append(overlap(pred, target))
    save(out / "validation.json", results)
    order = np.argsort([x["dice"] for x in results])
    for label, i in zip(
        ("lowest", "median", "highest"), (order[0], order[len(order) // 2], order[-1])
    ):
        image, y = pair(z, rows[i])
        p = segment(model, image)
        rgb = np.array(image)
        color = np.stack([p, y, np.zeros_like(y)], axis=-1).astype(np.uint8) * 255
        rgb[p | y] = rgb[p | y] * 0.55 + color[p | y] * 0.45
        Image.fromarray(rgb).save(out / (label + ".png"))
    return dict(
        validation_images=len(results),
        test_evaluated=False,
        patient_independence_verified=False,
        empty=sum(x["empty"] for x in results),
        below_half=sum(x["dice"] < 0.5 for x in results),
        lowest_dice=results[order[0]]["dice"],
        **{
            k: float(np.mean([x[k] for x in results]))
            for k in ("dice", "iou", "precision", "recall", "relative_pixel_error")
        },
    )


def run(archive, out, checkpoint=None, pin=None):
    if bool(checkpoint) != bool(pin):
        raise ValueError("replay requires checkpoint and independent pin")
    torch.set_num_threads(PLAN["threads"])
    torch.manual_seed(PLAN["seed"])
    torch.use_deterministic_algorithms(True)
    out.mkdir(exist_ok=False)
    save(
        out / "plan.json",
        dict(
            PLAN,
            mode="replay" if checkpoint else "fit",
            python=platform.python_version(),
            torch=torch.__version__,
            numpy=np.__version__,
            pillow=PIL.__version__,
            code={
                p.name: digest(p.read_bytes())
                for p in [
                    Path(__file__),
                    Path(__file__).with_name("data.py"),
                    Path(__file__).with_name("model.py"),
                    Path(__file__).parents[1] / "training/train_wound_unet_research.py",
                ]
            },
        ),
    )
    manifest = audit(archive)
    save(out / "manifest.json", manifest)
    identity = digest((out / "manifest.json").read_bytes())
    rows = manifest.pop("rows")
    print(manifest, identity, flush=True)
    train, val = ([r for r in rows if r["split"] == s] for s in ("train", "val"))
    with zipfile.ZipFile(archive) as z:
        if not checkpoint:
            checkpoint, pin = fit(dataset(z, train), dataset(z, val), identity, out)
        model = load(checkpoint, pin, identity)
        report = evaluate(model, z, val, out)
    report.update(checkpoint_sha256=pin, manifest_sha256=identity)
    save(out / "metrics.json", report)
    save(out / "sha256.json", {p.name: digest(p.read_bytes()) for p in out.iterdir()})
    print(report, flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("archive", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--checkpoint", type=Path)
    ap.add_argument("--pin")
    run(**vars(ap.parse_args()))
