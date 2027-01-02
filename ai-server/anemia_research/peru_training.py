"""Offline 384-pixel segmentation. No clinical inference or Hb labels."""

from __future__ import annotations
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import random
import time

os.environ.setdefault("CUBLAS_WORKSPACE_CONFIG", ":4096:8")
import numpy as np
import PIL
from PIL import Image
import torch
import torchvision

# MODEL_START
from .segmentation import (
    ARCHITECTURE,
    ENCODER_SHA256,
    ConjunctivaUNet,
    paired_augment,
    segmentation_loss,
    binary_metrics,
)
# MODEL_END

PIN = "BUNDLE_PIN"
CONFIG = dict(
    seed=42,
    size=384,
    batch_size=2,
    lr=0.0004,
    weight_decay=0.0001,
    patience=8,
    min_delta=0.002,
    max_epochs=30,
    loss="bce_dice",
    threshold=0.5,
    architecture=ARCHITECTURE,
    encoder_sha256=ENCODER_SHA256,
    selection="image mean Dice at 384, threshold 0.5",
    research_only=True,
    clinical_approved=False,
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dump(path, data):
    with path.open("x") as f:
        json.dump(data, f, indent=2, sort_keys=True, allow_nan=False)


def validate(rows, x, y):
    n = len(rows)
    if (
        x.shape != (n, 384, 384, 3)
        or y.shape != (n, 384, 384)
        or x.dtype != np.uint8
        or y.dtype != np.uint8
    ):
        raise ValueError("array geometry")
    seen = set()
    owners = {}
    for i, r in enumerate(rows):
        if (
            set(r) != {"split", "group", "rgb"}
            or r["split"] not in ("train", "validation")
            or type(r["group"]) is not int
        ):
            raise ValueError("unexpected row")
        if owners.setdefault(r["group"], r["split"]) != r["split"]:
            raise ValueError("group leak")
        h = hashlib.sha256(x[i].tobytes()).hexdigest()
        if h != r["rgb"] or h in seen:
            raise ValueError("invalid or duplicate image")
        seen.add(h)
        if set(np.unique(y[i]).tolist()) != {0, 255}:
            raise ValueError("invalid mask")
    if set(owners.values()) != {"train", "validation"}:
        raise ValueError("missing split")


def inputs(data, pin):
    f = data / "development.json"
    if digest(f) != pin:
        raise ValueError("unpinned manifest")
    spec = json.loads(f.read_text())
    if (
        digest(data / "roi.npz") != spec["arrays"]
        or digest(data / "encoder.pth") != spec["encoder"]
        or spec["encoder"] != ENCODER_SHA256
    ):
        raise ValueError("input digest mismatch")
    with np.load(data / "roi.npz", allow_pickle=False) as a:
        images, masks = a["images"], a["masks"]
    validate(spec["rows"], images, masks)
    return spec["rows"], images, masks


def transform(x, y, rng=None):
    if rng is not None:
        image, mask = paired_augment(Image.fromarray(x), Image.fromarray(y), rng)
        x, y = np.asarray(image), np.asarray(mask)
    a = (
        x.astype(np.float32) / 255.0 - np.array([0.485, 0.456, 0.406], np.float32)
    ) / np.array([0.229, 0.224, 0.225], np.float32)
    return torch.from_numpy(a.transpose(2, 0, 1)), torch.from_numpy(
        (y > 127).astype(np.float32)
    )[None]


def restore(path, expected, pin):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("checkpoint digest mismatch")
    obj = torch.load(io.BytesIO(raw), map_location="cpu", weights_only=True)
    meta = obj["metadata"]
    if any(meta.get(k) != v for k, v in CONFIG.items()) or meta["manifest"] != pin:
        raise ValueError("checkpoint mismatch")
    model = ConjunctivaUNet()
    if not all(torch.isfinite(t).all() for t in obj["state_dict"].values()):
        raise ValueError("nonfinite tensors")
    model.load_state_dict(obj["state_dict"], strict=True)
    return model.eval()


@torch.no_grad()
def evaluate(model, idx, tensors, device):
    model.eval()
    pred = []
    for j in range(0, len(idx), 2):
        x = torch.stack([tensors[i][0] for i in idx[j : j + 2]]).to(device)
        pred.extend(
            ((model(x).sigmoid()[:, 0] >= 0.5).cpu().numpy().astype(np.uint8) * 255)
        )
    return pred


def report(pred, truth, groups):
    detail = [binary_metrics(p, t) for p, t in zip(pred, truth, strict=True)]
    scores = {
        key: float(np.mean([r[key] for r in detail]))
        for key in ["dice", "iou", "precision", "recall", "area_ratio"]
    }
    scores.update(
        empty_masks=sum(r["empty_prediction"] for r in detail),
        images=len(detail),
        groups=len(set(groups)),
        patient_mean_dice=float(
            np.mean(
                [
                    np.mean([r["dice"] for r, g in zip(detail, groups) if g == s])
                    for s in sorted(set(groups))
                ]
            )
        ),
    )
    return detail, scores


def run(data, out, smoke=False):
    out.mkdir(parents=True, exist_ok=False)
    start = time.monotonic()
    if not smoke and not torch.cuda.is_available():
        raise RuntimeError("GPU required for full training")
    device = torch.device("cpu" if smoke else "cuda")
    random.seed(42)
    np.random.seed(42)
    torch.manual_seed(42)
    torch.set_num_threads(3)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False
    torch.use_deterministic_algorithms(True, warn_only=True)
    env = dict(
        python=platform.python_version(),
        torch=str(torch.__version__),
        torchvision=str(torchvision.__version__),
        pillow=PIL.__version__,
        numpy=np.__version__,
        cuda=torch.version.cuda,
        cudnn=torch.backends.cudnn.version(),
        device=str(device),
        gpu=torch.cuda.get_device_name(0) if device.type == "cuda" else None,
        manifest=PIN,
        smoke=smoke,
        config=CONFIG,
    )
    dump(out / "environment.json", env)
    print("environment", env, flush=True)
    rows, x, y = inputs(data, PIN)
    train = [i for i, r in enumerate(rows) if r["split"] == "train"]
    val = [i for i, r in enumerate(rows) if r["split"] == "validation"]
    if smoke:
        train, val = train[:2], val[:2]
    rng = random.Random(143)
    tensors = {i: transform(x[i], y[i], rng) for i in train}
    tensors.update({i: transform(x[i], y[i]) for i in val})
    model = ConjunctivaUNet(data / "encoder.pth").to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.0004, weight_decay=0.0001)
    scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(
        optimizer, mode="max", factor=0.5, patience=3
    )
    best, stale, history = -1.0, 0, []
    for epoch in range(1, 2 if smoke else 31):
        model.train()
        order = train.copy()
        random.Random(42 + epoch).shuffle(order)
        loss_sum = 0.0
        for j in range(0, len(order), 2):
            ids = order[j : j + 2]
            xb, yb = [
                torch.stack([tensors[i][k] for i in ids]).to(device) for k in (0, 1)
            ]
            optimizer.zero_grad(set_to_none=True)
            loss = segmentation_loss(model(xb), yb)
            if not torch.isfinite(loss):
                raise ValueError("nonfinite loss")
            loss.backward()
            torch.nn.utils.clip_grad_norm_(
                model.parameters(), 2.0, error_if_nonfinite=True
            )
            optimizer.step()
            loss_sum += float(loss.detach()) * len(ids)
        pred = evaluate(model, val, tensors, device)
        _, scores = report(pred, y[val], [rows[i]["group"] for i in val])
        dice = scores["dice"]
        history.append(
            dict(
                epoch=epoch,
                loss=loss_sum / len(train),
                lr=optimizer.param_groups[0]["lr"],
                **scores,
            )
        )
        print(epoch, history[-1], flush=True)
        scheduler.step(dice)
        if dice > best + 0.002:
            best, chosen, stale = dice, epoch, 0
            state = {k: t.detach().cpu().clone() for k, t in model.state_dict().items()}
        else:
            stale += 1
        if stale >= 8:
            break
    meta = dict(
        **CONFIG,
        manifest=PIN,
        smoke=smoke,
        best_epoch=chosen,
        best_val_dice=best,
        epochs_run=len(history),
    )
    path = out / ("smoke.pt" if smoke else "best.pt")
    torch.save({"metadata": meta, "state_dict": state}, path)
    checkpoint = digest(path)
    model = restore(path, checkpoint, PIN).to(device)
    pred = evaluate(model, val, tensors, device)
    detail, scores = report(pred, y[val], [rows[i]["group"] for i in val])
    if abs(scores["dice"] - best) > 1e-5:
        raise ValueError("checkpoint replay failed")
    dump(
        out / "metrics.json",
        dict(
            **meta,
            checkpoint_sha256=checkpoint,
            validation=scores,
            elapsed_seconds=time.monotonic() - start,
        ),
    )
    dump(out / "history.json", history)
    dump(out / "validation.json", detail)
    np.save(out / "predictions.npy", np.stack(pred), allow_pickle=False)
    order = np.argsort([r["dice"] for r in detail])
    for title, index in zip(
        ["lowest", "median", "highest"], [order[0], order[len(order) // 2], order[-1]]
    ):
        i = val[index]
        arr = x[i].astype(np.float32)
        layer = np.stack([pred[index], y[i], np.zeros_like(y[i])], axis=-1)
        mask = layer.max(2) > 0
        arr[mask] = 0.55 * arr[mask] + 0.45 * layer[mask]
        Image.fromarray(arr.astype(np.uint8)).save(out / (title + ".png"))
    dump(out / "hashes.json", {f.name: digest(f) for f in out.iterdir()})
    print("verified", checkpoint, scores, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--data", type=Path)
    parser.add_argument("--out", type=Path, default=Path("/kaggle/working/results"))
    args, _ = parser.parse_known_args()
    if args.data is None:
        choices = [
            f.parent
            for f in Path("/kaggle/input").rglob("development.json")
            if digest(f) == PIN
        ]
        if len(choices) != 1:
            raise ValueError("missing or ambiguous bundle")
        args.data = choices[0]
    run(args.data, args.out, args.smoke)
