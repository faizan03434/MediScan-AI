"""
GPU-ready binary Conjunctival Anemia (CP-AnemiC) fine-tuning for Google Colab T4.
Uses geometry-only augmentations (no hue/saturation/color jitter) to preserve pallor cues.
Keeps clinical_approved=False until external clinical validation passes.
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
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    classification_report,
    confusion_matrix,
    f1_score,
    roc_auc_score,
)
from sklearn.model_selection import train_test_split
from torch import nn
from torch.utils.data import DataLoader, Dataset, WeightedRandomSampler
from torchvision import transforms

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_ARCHS = ("convnext_tiny", "efficientnet_b2", "tf_efficientnetv2_s")


def seed_everything(seed: int = 42) -> None:
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)
        torch.backends.cudnn.deterministic = True
        torch.backends.cudnn.benchmark = False


def checked_path(raw_root: Path, relative: str, expected_sha256: str) -> Path:
    resolved_root = raw_root.resolve()
    target = (resolved_root / relative).resolve()
    if not target.is_relative_to(resolved_root) or not target.is_file() or not expected_sha256:
        raise ValueError(f"Unsafe or missing source image path: {relative}")
    if hashlib.sha256(target.read_bytes()).hexdigest() != expected_sha256:
        raise ValueError(f"Source image SHA-256 mismatch: {relative}")
    return target


def exploratory_split(rows: list[dict], seed: int = 42) -> dict[str, list[dict]]:
    """Matches train_medical_pilots.py 70/15/15 stratified split on cleaned unique pixels."""
    if len({r["pixel_sha256"] for r in rows}) != len(rows):
        raise ValueError("Exact pixel duplicates must be resolved before splitting")
    ids = list(range(len(rows)))
    train_ids, rest_ids = train_test_split(
        ids, test_size=0.3, stratify=[r["label"] for r in rows], random_state=seed
    )
    val_ids, test_ids = train_test_split(
        rest_ids, test_size=0.5, stratify=[rows[i]["label"] for i in rest_ids], random_state=seed
    )
    splits = {
        "train": [rows[i] for i in train_ids],
        "val": [rows[i] for i in val_ids],
        "test": [rows[i] for i in test_ids],
    }
    pixel_sets = [set(r["pixel_sha256"] for r in splits[s]) for s in ("train", "val", "test")]
    if any(pixel_sets[i] & pixel_sets[j] for i in range(3) for j in range(i + 1, 3)):
        raise ValueError("Pixel leakage across splits")
    return splits


class AnemiaManifestDataset(Dataset):
    def __init__(self, rows: list[dict], raw_root: Path, classes: list[str], transform):
        self.rows = rows
        self.raw_root = raw_root
        self.classes = classes
        self.transform = transform

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, index: int):
        row = self.rows[index]
        with Image.open(self.raw_root / row["path"]) as img:
            rgb = ImageOps.exif_transpose(img).convert("RGB")
            tensor = self.transform(rgb)
        return tensor, self.classes.index(row["label"])


def build_geometry_only_transforms(img_size: int, mean: tuple[float, ...], std: tuple[float, ...]):
    eval_resize = int(round(img_size / 0.875))
    # Strictly geometry-only augmentations: NO hue, saturation, brightness, or contrast jitter
    # so palpebral conjunctiva pallor/erythema chromaticity is never distorted.
    train_tf = transforms.Compose([
        transforms.RandomResizedCrop(img_size, scale=(0.85, 1.0), ratio=(0.92, 1.08)),
        transforms.RandomHorizontalFlip(p=0.5),
        transforms.RandomRotation(degrees=15),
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
    truth, probs_list = [], []
    for images, labels in loader:
        images = images.to(device, non_blocking=True)
        with autocast_fn():
            logits = model(images)
        probs = logits.float().softmax(dim=1).cpu().numpy()
        probs_list.append(probs)
        truth.extend(labels.tolist())
    all_probs = np.concatenate(probs_list, axis=0)
    predicted = all_probs.argmax(axis=1).tolist()
    return truth, predicted, all_probs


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


def main() -> None:
    parser = argparse.ArgumentParser(description="Colab T4 2-stage fine-tuning for CP-AnemiC conjunctival anemia")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=ROOT / "datasets/kaggle/cp_anemic_v1/cleaned/manifest.json",
    )
    parser.add_argument("--arch", choices=SUPPORTED_ARCHS, default="convnext_tiny")
    parser.add_argument("--img-size", type=int, default=288)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--warmup-epochs", type=int, default=4)
    parser.add_argument("--finetune-epochs", type=int, default=36)
    parser.add_argument("--patience", type=int, default=10)
    parser.add_argument("--warmup-lr", type=float, default=1e-3)
    parser.add_argument("--backbone-lr", type=float, default=1e-4)
    parser.add_argument("--head-lr", type=float, default=5e-4)
    parser.add_argument("--weight-decay", type=float, default=1e-2)
    parser.add_argument("--num-workers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, default=ROOT / "models/research/anemia-conjunctiva-colab-v1")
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
    if manifest.get("clinical_ready") is not False:
        raise ValueError("Explicit research-only cleaned manifest required")

    rows = manifest["records"]
    raw_root = args.manifest.parents[1] / "raw"
    for row in rows:
        checked_path(raw_root, row["path"], row["sha256"])

    classes = sorted({r["label"] for r in rows})
    if classes != ["Anemic", "Non-anemic"]:
        raise ValueError(f"Expected binary classes ['Anemic', 'Non-anemic'], got {classes}")

    splits = exploratory_split(rows, seed=args.seed)
    print(
        f"Verified deduplicated splits: train={len(splits['train'])}, "
        f"val={len(splits['val'])}, test={len(splits['test'])}",
        flush=True,
    )

    model = timm.create_model(args.arch, pretrained=True, num_classes=len(classes), drop_rate=0.2)
    data_cfg = timm.data.resolve_model_data_config(model)
    mean, std = tuple(data_cfg["mean"]), tuple(data_cfg["std"])
    model = model.to(device)

    train_tf, eval_tf = build_geometry_only_transforms(args.img_size, mean, std)
    train_ds = AnemiaManifestDataset(splits["train"], raw_root, classes, train_tf)
    val_ds = AnemiaManifestDataset(splits["val"], raw_root, classes, eval_tf)
    test_ds = AnemiaManifestDataset(splits["test"], raw_root, classes, eval_tf)

    train_labels = [classes.index(r["label"]) for r in splits["train"]]
    counts = torch.bincount(torch.tensor(train_labels, dtype=torch.long), minlength=len(classes)).float()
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
            val_truth, val_pred, _ = evaluate(model, val_loader, device, autocast_fn)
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
        val_truth, val_pred, _ = evaluate(model, val_loader, device, autocast_fn)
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

    # Final evaluation on held-out 53-image test split
    model.load_state_dict(torch.load(checkpoint_path, map_location=device, weights_only=True))
    val_truth, val_pred, _ = evaluate(model, val_loader, device, autocast_fn)
    test_truth, test_pred, test_probs = evaluate(model, test_loader, device, autocast_fn)

    label_indices = [0, 1]  # 0 = Anemic, 1 = Non-anemic
    cm = confusion_matrix(test_truth, test_pred, labels=label_indices).tolist()
    tp_anemic, fn_anemic = cm[0][0], cm[0][1]
    fp_anemic, tn_anemic = cm[1][0], cm[1][1]

    sensitivity = tp_anemic / max(tp_anemic + fn_anemic, 1)  # Anemic recall
    specificity = tn_anemic / max(tn_anemic + fp_anemic, 1)  # Non-anemic recall
    test_bal_acc = float(balanced_accuracy_score(test_truth, test_pred))
    test_acc = float(accuracy_score(test_truth, test_pred))
    anemic_f1 = float(f1_score(test_truth, test_pred, pos_label=0, zero_division=0))
    macro_f1 = float(f1_score(test_truth, test_pred, average="macro", zero_division=0))
    anemic_binary_truth = [1 if y == 0 else 0 for y in test_truth]
    anemic_roc_auc = float(roc_auc_score(anemic_binary_truth, test_probs[:, 0]))

    test_report = classification_report(
        test_truth, test_pred, labels=label_indices, target_names=classes, output_dict=True, zero_division=0
    )
    val_cm = confusion_matrix(val_truth, val_pred, labels=label_indices).tolist()

    print("\n" + "=" * 72)
    print(
        f"HELD-OUT ANEMIA TEST RESULTS | Balanced Acc: {test_bal_acc * 100:.2f}% | "
        f"Sensitivity (Anemic Recall): {sensitivity * 100:.2f}% | Specificity: {specificity * 100:.2f}%"
    )
    print("=" * 72)
    print(f"  Anemic F1: {anemic_f1 * 100:.2f}% | Macro F1: {macro_f1 * 100:.2f}% | ROC-AUC (Anemic): {anemic_roc_auc:.4f}")
    print("  2x2 Confusion Matrix (rows = actual, cols = predicted [Anemic, Non-anemic]):")
    print(f"    Actual Anemic     (n={tp_anemic + fn_anemic:2d}) -> [TP={tp_anemic:2d}, FN={fn_anemic:2d}]")
    print(f"    Actual Non-anemic (n={fp_anemic + tn_anemic:2d}) -> [FP={fp_anemic:2d}, TN={tn_anemic:2d}]")
    print("=" * 72 + "\n", flush=True)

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
        "task": "anemia_conjunctiva",
        "architecture": args.arch,
        "img_size": args.img_size,
        "classes": classes,
        "seed": args.seed,
        "device_trained_on": gpu_name,
        "epochs_completed": len(history),
        "best_epoch": best_epoch,
        "split_identity": "image_level_not_patient",
        "split_counts": {s: len(v) for s, v in splits.items()},
        "validation_balanced_accuracy": best_val_bal_acc,
        "validation_confusion_matrix": val_cm,
        "test_evaluated": True,
        "external_test": False,
        "patient_identity_verified": False,
        "clinical_ground_truth_reviewed": False,
        "clinical_approved": False,
        "commercial_release_allowed": False,
        "release_status": "exploratory_research_only",
        "test_balanced_accuracy": test_bal_acc,
        "test_ordinary_accuracy": test_acc,
        "test_sensitivity_anemic_recall": float(sensitivity),
        "test_specificity": float(specificity),
        "test_anemic_f1": anemic_f1,
        "test_macro_f1": macro_f1,
        "test_anemic_roc_auc": anemic_roc_auc,
        "test_per_class": per_class_summary,
        "test_confusion_matrix": cm,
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
            "augmentations": "Geometry-only: RandomResizedCrop(0.85-1.0), HFlip, Rotation(15); NO color/hue/saturation jitter",
            "normalization": {"mean": list(mean), "std": list(std)},
        },
        "checkpoint_sha256": hashlib.sha256(checkpoint_path.read_bytes()).hexdigest(),
        "manifest_sha256": hashlib.sha256(args.manifest.read_bytes()).hexdigest(),
        "limitations": [
            "Patient identifiers are unavailable in CP-AnemiC; split is deduplicated image-level, not patient-disjoint.",
            "Pediatric Ghana source cohort and academic-use terms do not validate adult/Pakistan or commercial deployment.",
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
