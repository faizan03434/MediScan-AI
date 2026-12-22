"""
GPU-ready 6-class SkinDisNet fine-tuning for Google Colab T4.
Preserves strict patient-group split integrity and keeps clinical_approved=False.
"""
import argparse
import hashlib
import json
import random
from pathlib import Path

import numpy as np
import timm
import timm.data
import torch
from PIL import Image, ImageOps
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix
from torch import nn
from torch.utils.data import DataLoader, Dataset, WeightedRandomSampler
from torchvision import transforms

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_ARCHS = ("convnext_tiny", "tf_efficientnetv2_s", "efficientnet_b2")


def seed_everything(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False


def validate_splits(rows: list[dict], identity: str) -> dict[str, list[dict]]:
    if any(row.get("split") not in {"train", "val", "test"} for row in rows):
        raise ValueError("Every image must have an explicit train/val/test assignment")
    splits = {s: [r for r in rows if r["split"] == s] for s in ("train", "val", "test")}
    classes = {row["label"] for row in rows}
    if not classes or any({row["label"] for row in split} != classes for split in splits.values()):
        raise ValueError("Each split must contain every class")
    fields = [identity, "sha256"] + (["pixel_sha256"] if all("pixel_sha256" in r for r in rows) else [])
    for field in fields:
        if any(not row.get(field) for row in rows):
            raise ValueError(f"Missing split identity or integrity field: {field}")
        groups = [set(r[field] for r in split) for split in splits.values()]
        if any(groups[i] & groups[j] for i in range(3) for j in range(i + 1, 3)):
            raise ValueError(f"Split leakage detected on field: {field}")
    return splits


def verify_manifest_files(rows: list[dict], base_dir: Path) -> None:
    resolved_base = base_dir.resolve()
    for row in rows:
        source = (resolved_base / row["path"]).resolve()
        if not source.is_relative_to(resolved_base) or not source.is_file():
            raise ValueError(f"Unsafe or missing image path: {row.get('path')}")
        if hashlib.sha256(source.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError(f"Image SHA-256 mismatch: {row.get('path')}")


class SkinManifestDataset(Dataset):
    def __init__(self, rows: list[dict], base_dir: Path, classes: list[str], transform):
        self.rows = rows
        self.base_dir = base_dir
        self.classes = classes
        self.transform = transform

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int):
        row = self.rows[index]
        with Image.open(self.base_dir / row["path"]) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            tensor = self.transform(rgb)
        return tensor, self.classes.index(row["label"])


def build_transforms(img_size: int, mean: tuple[float, ...], std: tuple[float, ...]):
    eval_resize = int(round(img_size / 0.875))
    train_tf = transforms.Compose([
        transforms.RandomResizedCrop(img_size, scale=(0.8, 1.0), ratio=(0.9, 1.1)),
        transforms.RandomHorizontalFlip(p=0.5),
        transforms.RandomVerticalFlip(p=0.5),
        transforms.RandomRotation(degrees=20),
        # Very mild illumination jitter only; zero hue/saturation shift to preserve erythema/pigment cues.
        transforms.ColorJitter(brightness=0.1, contrast=0.1),
        transforms.ToTensor(),
        transforms.Normalize(mean=mean, std=std),
    ])
    eval_tf = transforms.Compose([
        transforms.Resize(eval_resize),
        transforms.CenterCrop(img_size),
        transforms.ToTensor(),
        transforms.Normalize(mean=mean, std=std),
    ])
    return train_tf, eval_tf


def split_head_and_backbone_params(model: nn.Module):
    if hasattr(model, "head") and isinstance(getattr(model, "head"), nn.Module):
        head_module = model.head
    else:
        head_module = model.get_classifier()
    head_ids = {id(p) for p in head_module.parameters()}
    head_params = [p for p in model.parameters() if id(p) in head_ids]
    backbone_params = [p for p in model.parameters() if id(p) not in head_ids]
    if not head_params or not backbone_params:
        raise RuntimeError("Could not separate classifier head and backbone parameters")
    return head_params, backbone_params


def make_amp(device: torch.device):
    use_amp = device.type == "cuda"
    if hasattr(torch, "amp") and hasattr(torch.amp, "GradScaler"):
        scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
        autocast_fn = lambda: torch.amp.autocast("cuda", enabled=use_amp)  # noqa: E731
    else:
        scaler = torch.cuda.amp.GradScaler(enabled=use_amp)
        autocast_fn = lambda: torch.cuda.amp.autocast(enabled=use_amp)  # noqa: E731
    return scaler, autocast_fn


@torch.no_grad()
def evaluate(model: nn.Module, loader: DataLoader, device: torch.device, autocast_fn):
    model.eval()
    truth, predicted = [], []
    for images, labels in loader:
        images = images.to(device, non_blocking=True)
        with autocast_fn():
            logits = model(images)
        predicted.extend(logits.argmax(dim=1).cpu().tolist())
        truth.extend(labels.tolist())
    return truth, predicted


def run_epoch(model, loader, criterion, optimizer, scaler, autocast_fn, device: torch.device) -> float:
    model.train()
    total_loss, total_items = 0.0, 0
    for images, labels in loader:
        images = images.to(device, non_blocking=True)
        labels = labels.to(device, non_blocking=True)
        optimizer.zero_grad(set_to_none=True)
        with autocast_fn():
            logits = model(images)
            loss = criterion(logits, labels)
        scaler.scale(loss).backward()
        scaler.step(optimizer)
        scaler.update()
        total_loss += loss.item() * labels.size(0)
        total_items += labels.size(0)
    return total_loss / max(total_items, 1)


def print_test_summary(classes: list[str], report: dict, cm: list[list[int]], bal_acc: float, acc: float) -> None:
    print("\n" + "=" * 78)
    print(f"HELD-OUT TEST RESULTS | Balanced Acc: {bal_acc * 100:.2f}% | Ordinary Acc: {acc * 100:.2f}%")
    print("=" * 78)
    print(f"{'Class':30} {'Precision':>10} {'Recall':>10} {'F1-Score':>10} {'Support':>9}")
    print("-" * 78)
    for cls in classes:
        row = report[cls]
        print(
            f"{cls:30} {row['precision'] * 100:9.2f}% {row['recall'] * 100:9.2f}% "
            f"{row['f1-score'] * 100:9.2f}% {int(row['support']):9d}"
        )
    print("-" * 78)
    print("6x6 Confusion Matrix (rows = true class, cols = predicted class):")
    for idx, row_vals in enumerate(cm):
        formatted = " ".join(f"{val:4d}" for val in row_vals)
        print(f"  [{idx}] {classes[idx]:28} -> {formatted}")
    print("=" * 78 + "\n", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Colab T4 2-stage fine-tuning for 6-class SkinDisNet")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=ROOT / "datasets/kaggle/skindisnet_3_v1/research_patient_manifest.json",
    )
    parser.add_argument("--arch", choices=SUPPORTED_ARCHS, default="convnext_tiny")
    parser.add_argument("--img-size", type=int, default=288)
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--warmup-epochs", type=int, default=4)
    parser.add_argument("--finetune-epochs", type=int, default=36)
    parser.add_argument("--patience", type=int, default=10)
    parser.add_argument("--warmup-lr", type=float, default=1e-3)
    parser.add_argument("--backbone-lr", type=float, default=1e-4)
    parser.add_argument("--head-lr", type=float, default=5e-4)
    parser.add_argument("--weight-decay", type=float, default=1e-2)
    parser.add_argument("--num-workers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=ROOT / "models/research/skindisnet-colab-v1")
    args = parser.parse_args()

    if args.warmup_epochs < 0 or args.finetune_epochs < 1:
        raise ValueError("finetune-epochs must be >= 1 and warmup-epochs >= 0")
    if (args.output / "weights.pt").exists():
        raise ValueError(f"Output directory {args.output} already contains weights.pt; choose a new --output path")

    seed_everything(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    gpu_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "CPU"
    print(f"Device: {device} ({gpu_name}) | Arch: {args.arch} | Image size: {args.img_size}", flush=True)

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if manifest.get("clinical_ready") is not False or not manifest.get("patient_mapping_complete"):
        raise ValueError("Audited research patient manifest with patient_mapping_complete=True required")

    rows = manifest["records"]
    identity = "patient_group"
    splits = validate_splits(rows, identity)
    verify_manifest_files(rows, args.manifest.parent)
    classes = sorted({r["label"] for r in rows})
    if len(classes) != 6:
        raise ValueError(f"Expected 6 SkinDisNet classes, found {len(classes)}: {classes}")
    print(f"Verified patient-disjoint splits: train={len(splits['train'])}, val={len(splits['val'])}, test={len(splits['test'])}", flush=True)

    model = timm.create_model(args.arch, pretrained=True, num_classes=len(classes), drop_rate=0.2)
    data_cfg = timm.data.resolve_model_data_config(model)
    mean, std = tuple(data_cfg["mean"]), tuple(data_cfg["std"])
    model = model.to(device)

    train_tf, eval_tf = build_transforms(args.img_size, mean, std)
    train_ds = SkinManifestDataset(splits["train"], args.manifest.parent, classes, train_tf)
    val_ds = SkinManifestDataset(splits["val"], args.manifest.parent, classes, eval_tf)
    test_ds = SkinManifestDataset(splits["test"], args.manifest.parent, classes, eval_tf)

    train_labels = [classes.index(r["label"]) for r in splits["train"]]
    counts = torch.bincount(torch.tensor(train_labels, dtype=torch.long), minlength=len(classes)).float()
    # Tempered sqrt weights on both sampler and loss prevent squaring minority weights while balancing gradients.
    inv_freq = counts.sum() / (len(classes) * counts.clamp_min(1.0))
    tempered = torch.sqrt(inv_freq)
    sample_weights = [float(tempered[label]) for label in train_labels]
    sampler = WeightedRandomSampler(sample_weights, num_samples=len(sample_weights), replacement=True)

    pin = device.type == "cuda"
    train_loader = DataLoader(
        train_ds, batch_size=args.batch_size, sampler=sampler, num_workers=args.num_workers, pin_memory=pin
    )
    val_loader = DataLoader(
        val_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin
    )
    test_loader = DataLoader(
        test_ds, batch_size=args.batch_size, shuffle=False, num_workers=args.num_workers, pin_memory=pin
    )

    criterion = nn.CrossEntropyLoss(weight=tempered.to(device), label_smoothing=0.05)
    scaler, autocast_fn = make_amp(device)
    head_params, backbone_params = split_head_and_backbone_params(model)

    args.output.mkdir(parents=True, exist_ok=True)
    checkpoint_path = args.output / "weights.pt"
    history = []
    best_val_bal_acc = -1.0
    best_epoch = 0

    # Stage 1: Frozen backbone warmup
    if args.warmup_epochs > 0:
        print(f"==> Stage 1: Frozen backbone warmup ({args.warmup_epochs} epochs, lr={args.warmup_lr})...", flush=True)
        for p in backbone_params:
            p.requires_grad_(False)
        for p in head_params:
            p.requires_grad_(True)
        warmup_opt = torch.optim.AdamW(head_params, lr=args.warmup_lr, weight_decay=args.weight_decay)
        for epoch in range(1, args.warmup_epochs + 1):
            train_loss = run_epoch(model, train_loader, criterion, warmup_opt, scaler, autocast_fn, device)
            val_truth, val_pred = evaluate(model, val_loader, device, autocast_fn)
            val_bal = float(balanced_accuracy_score(val_truth, val_pred))
            history.append({"stage": "warmup", "epoch": epoch, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
            if val_bal > best_val_bal_acc:
                best_val_bal_acc, best_epoch = val_bal, epoch
                torch.save(model.state_dict(), checkpoint_path)
            print(f"[Warmup {epoch}/{args.warmup_epochs}] loss={train_loss:.4f} | val_bal_acc={val_bal * 100:.2f}%", flush=True)

    # Stage 2: Full unfreeze with differential LR + CosineAnnealingLR + early stopping
    print(
        f"==> Stage 2: Full fine-tuning (up to {args.finetune_epochs} epochs, "
        f"backbone_lr={args.backbone_lr}, head_lr={args.head_lr}, patience={args.patience})...",
        flush=True,
    )
    for p in model.parameters():
        p.requires_grad_(True)
    finetune_opt = torch.optim.AdamW(
        [
            {"params": backbone_params, "lr": args.backbone_lr},
            {"params": head_params, "lr": args.head_lr},
        ],
        weight_decay=args.weight_decay,
    )
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(finetune_opt, T_max=args.finetune_epochs, eta_min=1e-6)
    stale_epochs = 0

    for step in range(1, args.finetune_epochs + 1):
        global_epoch = args.warmup_epochs + step
        train_loss = run_epoch(model, train_loader, criterion, finetune_opt, scaler, autocast_fn, device)
        scheduler.step()
        val_truth, val_pred = evaluate(model, val_loader, device, autocast_fn)
        val_bal = float(balanced_accuracy_score(val_truth, val_pred))
        history.append({"stage": "finetune", "epoch": global_epoch, "train_loss": round(train_loss, 5), "val_balanced_accuracy": val_bal})
        marker = ""
        if val_bal > best_val_bal_acc:
            best_val_bal_acc, best_epoch, stale_epochs = val_bal, global_epoch, 0
            torch.save(model.state_dict(), checkpoint_path)
            marker = " *best*"
        else:
            stale_epochs += 1
        print(
            f"[Finetune {step}/{args.finetune_epochs}] loss={train_loss:.4f} | "
            f"val_bal_acc={val_bal * 100:.2f}%{marker}",
            flush=True,
        )
        if stale_epochs >= args.patience:
            print(f"Early stopping triggered after {stale_epochs} epochs without validation improvement.", flush=True)
            break

    # Final single evaluation on held-out test split using best validation checkpoint
    model.load_state_dict(torch.load(checkpoint_path, map_location=device, weights_only=True))
    val_truth, val_pred = evaluate(model, val_loader, device, autocast_fn)
    test_truth, test_pred = evaluate(model, test_loader, device, autocast_fn)

    label_indices = list(range(len(classes)))
    test_bal_acc = float(balanced_accuracy_score(test_truth, test_pred))
    test_acc = float(accuracy_score(test_truth, test_pred))
    test_cm = confusion_matrix(test_truth, test_pred, labels=label_indices).tolist()
    test_report = classification_report(
        test_truth, test_pred, labels=label_indices, target_names=classes, output_dict=True, zero_division=0
    )
    val_cm = confusion_matrix(val_truth, val_pred, labels=label_indices).tolist()
    val_report = classification_report(
        val_truth, val_pred, labels=label_indices, target_names=classes, output_dict=True, zero_division=0
    )

    print_test_summary(classes, test_report, test_cm, test_bal_acc, test_acc)

    per_class_summary = {
        cls: {
            "precision": float(test_report[cls]["precision"]),
            "recall": float(test_report[cls]["recall"]),
            "f1_score": float(test_report[cls]["f1-score"]),
            "support": int(test_report[cls]["support"]),
        }
        for cls in classes
    }

    card = {
        "model": args.output.name,
        "task": "skin",
        "architecture": args.arch,
        "img_size": args.img_size,
        "classes": classes,
        "seed": args.seed,
        "device_trained_on": gpu_name,
        "epochs_completed": len(history),
        "best_epoch": best_epoch,
        "split_identity": identity,
        "split_counts": {s: len(v) for s, v in splits.items()},
        "validation_balanced_accuracy": best_val_bal_acc,
        "validation_confusion_matrix": val_cm,
        "validation_report": val_report,
        "test_evaluated": True,
        "external_test": False,
        "patient_identity_verified": False,
        "clinical_ground_truth_reviewed": False,
        "clinical_approved": False,
        "commercial_release_allowed": manifest.get("commercial_release_allowed", False),
        "release_status": "research_only",
        "source_license": manifest.get("source_license", "Original CC BY-NC 4.0"),
        "test_balanced_accuracy": test_bal_acc,
        "test_ordinary_accuracy": test_acc,
        "test_per_class": per_class_summary,
        "test_confusion_matrix": test_cm,
        "test_report": test_report,
        "training_recipe": {
            "warmup_epochs": args.warmup_epochs,
            "finetune_epochs": args.finetune_epochs,
            "patience": args.patience,
            "warmup_lr": args.warmup_lr,
            "backbone_lr": args.backbone_lr,
            "head_lr": args.head_lr,
            "weight_decay": args.weight_decay,
            "loss": "CrossEntropyLoss(sqrt_inv_freq_weights, label_smoothing=0.05) + WeightedRandomSampler(sqrt_inv_freq)",
            "augmentations": "RandomResizedCrop(0.8-1.0), HFlip, VFlip, Rotation(20), ColorJitter(brightness=0.1, contrast=0.1)",
            "normalization": {"mean": list(mean), "std": list(std)},
        },
        "checkpoint_sha256": hashlib.sha256(checkpoint_path.read_bytes()).hexdigest(),
        "manifest_sha256": hashlib.sha256(args.manifest.read_bytes()).hexdigest(),
        "limitations": manifest.get("limitations", []) + [
            "Internal SkinDisNet test evaluation does not establish external Pakistan clinical validity.",
            "Original SkinDisNet CC BY-NC 4.0 noncommercial restriction applies.",
            "Not approved for clinical patient diagnosis; clinical_approved remains False.",
        ],
    }

    (args.output / "training_history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")
    card_path = args.output / "model_card.json"
    card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
    print(f"Saved checkpoint: {checkpoint_path}")
    print(f"Saved model card: {card_path}", flush=True)


if __name__ == "__main__":
    main()
