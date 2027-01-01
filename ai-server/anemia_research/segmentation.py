"""Lightweight research conjunctiva segmentation: U-Net with pinned MobileNetV3-Small encoder.

Research-only. No Hb prediction, anaemia label or clinical decision output.
"""
from __future__ import annotations

import hashlib
import io
import json
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw
import torch
from torch import nn
import torch.nn.functional as F
from torchvision.models import mobilenet_v3_small

from .conjunctiva import ConjunctivaDataError, sha256_file

ENCODER_SHA256 = "047dcff4addef86ea5bc2eff13c9614dc11f47ab1160d0a71a25e7db994f4e1f"
ARCHITECTURE = "unet-mobilenetv3-small-imagenet1k-v1"
DEFAULT_SIZE = 256
THRESHOLD = 0.5
DISCLAIMER = (
    "Research-only conjunctiva segmentation; not clinically validated, "
    "not a haemoglobin estimate, anaemia diagnosis or medical advice."
)


class ConjunctivaSegmentationError(RuntimeError):
    """Safe failure for segmentation loading or inference."""


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


class _ConvBlock(nn.Module):
    def __init__(self, in_ch: int, out_ch: int) -> None:
        super().__init__()
        self.net = nn.Sequential(
            nn.Conv2d(in_ch, out_ch, 3, padding=1, bias=False),
            nn.BatchNorm2d(out_ch),
            nn.ReLU(inplace=True),
            nn.Conv2d(out_ch, out_ch, 3, padding=1, bias=False),
            nn.BatchNorm2d(out_ch),
            nn.ReLU(inplace=True),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.net(x)


class ConjunctivaUNet(nn.Module):
    """Compact U-Net: MobileNetV3-Small ImageNet-1K encoder / 3-level decoder."""

    def __init__(self, encoder_weights_path: Path | None = None) -> None:
        super().__init__()
        full = mobilenet_v3_small(weights=None)
        if encoder_weights_path is not None:
            raw = encoder_weights_path.read_bytes()
            if sha256_bytes(raw) != ENCODER_SHA256:
                raise ConjunctivaSegmentationError("pretrained encoder SHA-256 mismatch")
            state = torch.load(io.BytesIO(raw), map_location="cpu", weights_only=True)
            full.load_state_dict(state, strict=True)
        feats = full.features
        self.e1 = feats[0:3]   # /4,  24 ch
        self.e2 = feats[3:6]   # /8,  40 ch
        self.e3 = feats[6:9]   # /8,  48 ch
        self.e4 = feats[9:12]  # /32, 96 ch
        self.dec4 = _ConvBlock(48 + 96, 64)
        self.dec3 = _ConvBlock(24 + 64, 48)
        self.dec2 = _ConvBlock(48, 32)
        self.head = nn.Conv2d(32, 1, 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        e1 = self.e1(x)
        e2 = self.e2(e1)
        e3 = self.e3(e2)
        e4 = self.e4(e3)
        d = self.dec4(torch.cat([F.interpolate(e4, size=e3.shape[-2:], mode="bilinear", align_corners=False), e3], 1))
        d = self.dec3(torch.cat([F.interpolate(d, size=e1.shape[-2:], mode="bilinear", align_corners=False), e1], 1))
        d = self.dec2(F.interpolate(d, scale_factor=2, mode="bilinear", align_corners=False))
        return self.head(F.interpolate(d, size=x.shape[-2:], mode="bilinear", align_corners=False))


def load_encoder_weights(path: Path | None) -> Path | None:
    if path is None:
        return None
    if not path.is_file():
        raise ConjunctivaSegmentationError(f"pinned encoder weights not found: {path}")
    if sha256_file(path) != ENCODER_SHA256:
        raise ConjunctivaSegmentationError("pinned encoder weights SHA-256 mismatch")
    return path


def paired_augment(image: Image.Image, mask: Image.Image, rng: random.Random) -> tuple[Image.Image, Image.Image]:
    """Training-only paired spatial augmentation; identical geometry for image and mask."""
    if image.size != mask.size:
        raise ConjunctivaDataError("image/mask size mismatch before augmentation")
    if rng.random() < 0.5:
        image = image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        mask = mask.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if rng.random() < 0.5:
        image = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        mask = mask.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    angle = rng.uniform(-10.0, 10.0)
    if abs(angle) > 0.5:
        image = image.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=(0, 0, 0), expand=False)
        mask = mask.rotate(angle, resample=Image.Resampling.NEAREST, fillcolor=0, expand=False)
    if rng.random() < 0.5:
        w, h = image.size
        scale = rng.uniform(0.82, 1.0)
        cw, ch = int(w * scale), int(h * scale)
        x0 = rng.randint(0, w - cw)
        y0 = rng.randint(0, h - ch)
        box = (x0, y0, x0 + cw, y0 + ch)
        image = image.crop(box).resize((w, h), Image.Resampling.BICUBIC)
        mask = mask.crop(box).resize((w, h), Image.Resampling.NEAREST)
    return image, mask


def tversky_loss(
    logits: torch.Tensor,
    target: torch.Tensor,
    *,
    alpha: float = 0.65,
    beta: float = 0.35,
    smooth: float = 1.0,
) -> torch.Tensor:
    """Precision-weighted Tversky loss: alpha weights false positives, beta false negatives."""
    if not (0.0 <= alpha <= 1.0 and 0.0 <= beta <= 1.0 and alpha + beta > 0.0):
        raise ValueError("invalid Tversky alpha/beta")
    prob = torch.sigmoid(logits)
    dims = (1, 2, 3)
    tp = (prob * target).sum(dim=dims)
    fp = (prob * (1.0 - target)).sum(dim=dims)
    fn = ((1.0 - prob) * target).sum(dim=dims)
    score = (tp + smooth) / (tp + smooth + alpha * fp + beta * fn)
    return (1.0 - score).mean()


def segmentation_loss(
    logits: torch.Tensor,
    target: torch.Tensor,
    *,
    loss_name: str = "bce_dice",
    tversky_alpha: float = 0.65,
    tversky_beta: float = 0.35,
) -> torch.Tensor:
    bce = F.binary_cross_entropy_with_logits(logits, target)
    if loss_name == "bce_tversky":
        return 0.5 * bce + 0.5 * tversky_loss(
            logits, target, alpha=tversky_alpha, beta=tversky_beta
        )
    if loss_name != "bce_dice":
        raise ValueError(f"unknown segmentation loss: {loss_name}")
    prob = torch.sigmoid(logits)
    inter = (prob * target).sum(dim=(1, 2, 3))
    denom = prob.sum(dim=(1, 2, 3)) + target.sum(dim=(1, 2, 3))
    dice = ((2 * inter + 1) / (denom + 1)).mean()
    return 0.5 * bce + 0.5 * (1 - dice)


def binary_metrics(pred: np.ndarray, target: np.ndarray) -> dict[str, float]:
    p = pred > 127
    t = target > 127
    tp = int(np.logical_and(p, t).sum())
    fp = int(np.logical_and(p, ~t).sum())
    fn = int(np.logical_and(~p, t).sum())
    dice = (2 * tp) / (2 * tp + fp + fn) if (2 * tp + fp + fn) else 0.0
    iou = tp / (tp + fp + fn) if (tp + fp + fn) else 0.0
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    pred_area = int(p.sum())
    gt_area = int(t.sum())
    return {"dice": dice, "iou": iou, "precision": precision, "recall": recall,
            "empty_prediction": int(pred_area == 0), "tp": tp, "fp": fp, "fn": fn,
            "gt_pixels": gt_area, "pred_pixels": pred_area,
            "area_ratio": pred_area / gt_area if gt_area else 0.0}


def oversegmentation_metrics(
    pred: np.ndarray,
    target: np.ndarray,
    *,
    boundary_radius: int,
) -> dict[str, float]:
    """Quantify predictions extending beyond a dilated ground-truth boundary (lid-margin guard)."""
    p = pred > 127
    t = target > 127
    pred_area = int(p.sum())
    gt_area = int(t.sum())
    if gt_area == 0:
        return {"far_fp_pixels": 0, "far_fp_fraction_of_prediction": 0.0,
                "far_fp_ratio_to_gt": 0.0, "boundary_radius_px": float(boundary_radius)}
    k = 2 * max(1, int(boundary_radius)) + 1
    try:
        import cv2
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
        near_gt = cv2.dilate(t.astype(np.uint8), kernel) > 0
    except ImportError:
        near_gt = t.copy()
        for _ in range(max(1, int(boundary_radius))):
            grown = near_gt.copy()
            grown[1:, :] |= near_gt[:-1, :]
            grown[:-1, :] |= near_gt[1:, :]
            grown[:, 1:] |= near_gt[:, :-1]
            grown[:, :-1] |= near_gt[:, 1:]
            near_gt = grown
    far_fp = p & ~near_gt
    far_area = int(far_fp.sum())
    return {
        "far_fp_pixels": far_area,
        "far_fp_fraction_of_prediction": far_area / pred_area if pred_area else 0.0,
        "far_fp_ratio_to_gt": far_area / gt_area,
        "boundary_radius_px": float(boundary_radius),
    }


@torch.no_grad()
def predict_probability(
    model: nn.Module,
    image: Image.Image,
    size: int = DEFAULT_SIZE,
    *,
    device: torch.device | None = None,
) -> np.ndarray:
    """Return a float32 foreground probability map aligned to the original image."""
    device = device or torch.device("cpu")
    rgb = image.convert("RGB")
    original = rgb.size
    resized = rgb.resize((size, size), Image.Resampling.BICUBIC)
    arr = np.asarray(resized, dtype=np.float32) / 255.0
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    x = torch.from_numpy(((arr - mean) / std).transpose(2, 0, 1)).unsqueeze(0).to(device)
    model.eval()
    logits = model(x)
    prob = torch.sigmoid(logits[0, 0]).cpu().numpy()
    return np.asarray(
        Image.fromarray((prob * 255).astype(np.uint8), mode="L").resize(original, Image.Resampling.BILINEAR),
        dtype=np.float32,
    ) / 255.0


def make_overlay(image: Image.Image, pred: np.ndarray, target: np.ndarray | None = None) -> Image.Image:
    """Private visual overlay: red = predicted foreground, green = ground truth."""
    base = image.convert("RGB").copy()
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if target is not None:
        ys, xs = np.where(target > 127)
        if len(xs):
            draw.point(list(zip(xs.tolist(), ys.tolist())), fill=(0, 255, 0, 90))
    ys, xs = np.where(pred >= THRESHOLD * 255)
    if len(xs):
        draw.point(list(zip(xs.tolist(), ys.tolist())), fill=(255, 60, 60, 110))
    return Image.alpha_composite(base.convert("RGBA"), layer).convert("RGB")


@dataclass
class TrainingExample:
    file_name: str
    image: Image.Image
    mask: Image.Image


@dataclass
class TrainingResult:
    checkpoint: Path
    metadata: dict[str, Any]
    history: list[dict[str, float]] = field(default_factory=list)


def train_segmentation(
    examples: list[TrainingExample],
    validation: list[TrainingExample],
    out_dir: Path,
    *,
    encoder_weights: Path,
    seed: int = 42,
    size: int = DEFAULT_SIZE,
    epochs: int = 30,
    patience: int = 8,
    batch_size: int = 4,
    lr: float = 5e-4,
    weight_decay: int | float = 1e-4,
    loss_name: str = "bce_dice",
    tversky_alpha: float = 0.65,
    tversky_beta: float = 0.35,
) -> TrainingResult:
    if len(examples) < 4 or len(validation) < 1:
        raise ConjunctivaSegmentationError("insufficient training or validation examples")
    if loss_name not in ("bce_dice", "bce_tversky"):
        raise ConjunctivaSegmentationError(f"unsupported loss: {loss_name}")
    out_dir.mkdir(parents=True, exist_ok=False)
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    device = torch.device("cpu")
    model = ConjunctivaUNet(load_encoder_weights(encoder_weights)).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=weight_decay)
    scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(optimizer, mode="max", factor=0.5, patience=3)

    def tensorize(pairs: list[TrainingExample], augment: bool) -> list[tuple[torch.Tensor, torch.Tensor]]:
        out = []
        rng = random.Random(seed + (101 if augment else 0))
        for item in pairs:
            img, msk = paired_augment(item.image, item.mask, rng) if augment else (item.image, item.mask)
            rgb = img.convert("RGB").resize((size, size), Image.Resampling.BICUBIC)
            m = msk.convert("L").resize((size, size), Image.Resampling.NEAREST)
            a = np.asarray(rgb, dtype=np.float32) / 255.0
            mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
            std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
            x = torch.from_numpy(((a - mean) / std).transpose(2, 0, 1))
            y = torch.from_numpy((np.asarray(m) > 127).astype(np.float32))[None]
            out.append((x, y))
        return out

    train_t = tensorize(examples, augment=True)
    val_t = tensorize(validation, augment=False)
    best_dice = -1.0
    best_epoch = -1
    best_state: dict[str, torch.Tensor] | None = None
    history: list[dict[str, float]] = []
    stale = 0
    t0 = time.time()

    for epoch in range(1, epochs + 1):
        model.train()
        order = list(range(len(train_t)))
        random.Random(seed + epoch).shuffle(order)
        total_loss = 0.0
        for start in range(0, len(order), batch_size):
            idx = order[start : start + batch_size]
            x = torch.stack([train_t[i][0] for i in idx]).to(device)
            y = torch.stack([train_t[i][1] for i in idx]).to(device)
            optimizer.zero_grad(set_to_none=True)
            loss = segmentation_loss(
                model(x), y, loss_name=loss_name,
                tversky_alpha=tversky_alpha, tversky_beta=tversky_beta,
            )
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            optimizer.step()
            total_loss += float(loss.item()) * len(idx)
        model.eval()
        val_dice, val_loss = 0.0, 0.0
        with torch.no_grad():
            for start in range(0, len(val_t), batch_size):
                x = torch.stack([t[0] for t in val_t[start : start + batch_size]]).to(device)
                y = torch.stack([t[1] for t in val_t[start : start + batch_size]]).to(device)
                logits = model(x)
                val_loss += float(segmentation_loss(
                    logits, y, loss_name=loss_name,
                    tversky_alpha=tversky_alpha, tversky_beta=tversky_beta,
                ).item()) * len(x)
                prob = torch.sigmoid(logits) >= THRESHOLD
                tp = (prob * y).sum().item()
                denom = prob.sum().item() + y.sum().item()
                val_dice += (2 * tp / denom if denom else 0.0) * len(x)
        val_dice /= len(val_t)
        val_loss /= len(val_t)
        scheduler.step(val_dice)
        history.append({
            "epoch": epoch,
            "train_loss": total_loss / len(train_t),
            "val_loss": val_loss,
            "val_dice": val_dice,
            "lr": optimizer.param_groups[0]["lr"],
        })
        if val_dice > best_dice + 0.002:
            best_dice, best_epoch = val_dice, epoch
            best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
            stale = 0
        else:
            stale += 1
        if stale >= patience:
            break
    if best_state is None:
        raise ConjunctivaSegmentationError("no best checkpoint produced")
    checkpoint = out_dir / "best.pt"
    metadata = {
        "version": 1,
        "architecture": ARCHITECTURE,
        "encoder_sha256": ENCODER_SHA256,
        "seed": seed,
        "size": size,
        "threshold": THRESHOLD,
        "epochs_run": len(history),
        "best_epoch": best_epoch,
        "best_val_dice": best_dice,
        "max_epochs": epochs,
        "early_stopping_patience": patience,
        "early_stopping_min_delta": 0.002,
        "selection_metric": "validation_mean_dice_threshold_0.5",
        "batch_size": batch_size,
        "lr": lr,
        "weight_decay": float(weight_decay),
        "loss": loss_name,
        "loss_params": {
            "bce_weight": 0.5,
            "dice_weight": 0.5 if loss_name == "bce_dice" else 0.0,
            "tversky_weight": 0.0 if loss_name == "bce_dice" else 0.5,
            "tversky_alpha": tversky_alpha if loss_name == "bce_tversky" else None,
            "tversky_beta": tversky_beta if loss_name == "bce_tversky" else None,
        },
        "augmentation": "paired spatial only: hflip p=0.5, vflip p=0.5, rotation +/-10deg "
                        "(image bicubic, mask nearest), zoom 0.82-1.0 crop when p=0.5; no colour transforms",
        "train_count": len(examples),
        "validation_count": len(validation),
        "research_only": True,
        "clinical_approved": False,
        "disclaimer": DISCLAIMER,
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    payload = {"metadata": metadata, "state_dict": best_state}
    torch.save(payload, checkpoint)
    digest = sha256_file(checkpoint)
    metadata["checkpoint_sha256"] = digest
    metadata["checkpoint_bytes"] = checkpoint.stat().st_size
    (out_dir / "best.json").write_text(json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8")
    (out_dir / "history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")
    (out_dir / "best.sha256").write_text(digest + "  best.pt\n", encoding="utf-8")
    return TrainingResult(checkpoint, metadata, history)


def load_segmentation_model(
    checkpoint: Path,
    expected_sha256: str | None = None,
    encoder_weights: Path | None = None,
) -> tuple[nn.Module, dict[str, Any]]:
    """Safe weights-only checkpoint load with SHA-256 verification."""
    raw = checkpoint.read_bytes()
    digest = sha256_bytes(raw)
    if not expected_sha256 or digest != expected_sha256.lower():
        raise ConjunctivaSegmentationError("checkpoint SHA-256 mismatch")
    try:
        payload = torch.load(io.BytesIO(raw), map_location="cpu", weights_only=True)
    except Exception as exc:
        raise ConjunctivaSegmentationError(f"unsafe or corrupt checkpoint: {exc}") from exc
    if not isinstance(payload, dict) or "state_dict" not in payload or "metadata" not in payload:
        raise ConjunctivaSegmentationError("checkpoint missing metadata or state_dict")
    meta = payload["metadata"]
    if not isinstance(meta, dict) or meta.get("architecture") != ARCHITECTURE:
        raise ConjunctivaSegmentationError("unsupported architecture metadata")
    if (meta.get("research_only") is not True or meta.get("clinical_approved") is not False
            or meta.get("threshold") != THRESHOLD or type(meta.get("size")) is not int
            or not 32 <= meta["size"] <= 1024):
        raise ConjunctivaSegmentationError("unsupported checkpoint contract")
    if meta.get("checkpoint_sha256") and meta["checkpoint_sha256"] != digest:
        raise ConjunctivaSegmentationError("checkpoint metadata SHA-256 mismatch")
    model = ConjunctivaUNet(encoder_weights)
    model.load_state_dict(payload["state_dict"], strict=True)
    model.eval()
    return model, dict(meta, loaded_sha256=digest)


def evaluate_segmentation(
    model: nn.Module,
    examples: list[TrainingExample],
    out_dir: Path,
    *,
    size: int = DEFAULT_SIZE,
    save_overlays: bool = True,
    sensitivity: bool = False,
) -> dict[str, Any]:
    """Development validation metrics, overlays, CPU latency and descriptive sensitivity."""
    out_dir.mkdir(parents=True, exist_ok=False)
    overlay_dir = out_dir / "overlays"
    if save_overlays:
        overlay_dir.mkdir()
    per_image = []
    latencies = []
    for item in examples:
        t0 = time.perf_counter()
        prob = predict_probability(model, item.image, size=size)
        latencies.append((time.perf_counter() - t0) * 1000)
        pred = (prob >= THRESHOLD).astype(np.uint8) * 255
        target = np.asarray(item.mask.convert("L"))
        if pred.shape != target.shape:
            raise ConjunctivaDataError("predicted mask and ground-truth alignment mismatch")
        metrics = binary_metrics(pred, target)
        metrics.update(oversegmentation_metrics(
            pred, target, boundary_radius=max(2, round(pred.shape[0] * 0.04))
        ))
        metrics["file_name"] = item.file_name
        metrics["foreground_fraction"] = float((pred > 127).mean())
        metrics["gt_foreground_fraction"] = float((target > 127).mean())
        per_image.append(metrics)
        if save_overlays:
            make_overlay(item.image, pred, target).save(overlay_dir / (Path(item.file_name).stem + ".png"))
    def mean(key: str) -> float:
        return sum(r[key] for r in per_image) / len(per_image)
    result: dict[str, Any] = {
        "size": size,
        "threshold": THRESHOLD,
        "count": len(per_image),
        "mean_dice": mean("dice"),
        "mean_iou": mean("iou"),
        "mean_precision": mean("precision"),
        "mean_recall": mean("recall"),
        "mean_area_ratio": mean("area_ratio"),
        "mean_far_fp_fraction_of_prediction": mean("far_fp_fraction_of_prediction"),
        "mean_far_fp_ratio_to_gt": mean("far_fp_ratio_to_gt"),
        "mean_foreground_fraction_prediction": mean("foreground_fraction"),
        "mean_foreground_fraction_ground_truth": mean("gt_foreground_fraction"),
        "empty_predictions": sum(r["empty_prediction"] for r in per_image),
        "failed_examples": [r["file_name"] for r in per_image if r["empty_prediction"] or r["dice"] == 0.0],
        "latency_ms_mean": sum(latencies) / len(latencies),
        "latency_ms_median": float(np.median(latencies)),
        "per_image": per_image,
        "research_only": True,
        "clinical_approved": False,
    }
    if sensitivity:
        res = {}
        for s in (192, 256, 384):
            d = [binary_metrics(
                (predict_probability(model, e.image, size=s) >= THRESHOLD).astype(np.uint8) * 255,
                np.asarray(e.mask.convert("L")),
            )["dice"] for e in examples]
            res[str(s)] = sum(d) / len(d)
        result["resolution_dice"] = res
        quality = {}
        for label, transform in (
            ("half_resolution", lambda im: im.resize((im.width // 2, im.height // 2), Image.Resampling.BILINEAR).resize(im.size, Image.Resampling.BILINEAR)),
            ("jpeg_q40", lambda im: _roundtrip_jpeg(im, 40)),
        ):
            d = []
            for e in examples:
                degraded = transform(e.image)
                p = (predict_probability(model, degraded, size=size) >= THRESHOLD).astype(np.uint8) * 255
                d.append(binary_metrics(p, np.asarray(e.mask.convert("L")))["dice"])
            quality[label] = sum(d) / len(d)
        result["capture_quality_dice"] = quality
    (out_dir / "validation.json").write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    return result


def _roundtrip_jpeg(image: Image.Image, quality: int) -> Image.Image:
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=quality)
    buf.seek(0)
    return Image.open(buf).convert("RGB")
