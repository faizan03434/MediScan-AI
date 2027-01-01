"""Command-line entry point for the provisional five-class training pipeline."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .config import (
    DEFAULT_ARCHITECTURE,
    DEFAULT_BATCH_SIZE,
    DEFAULT_EPOCHS,
    DEFAULT_LEARNING_RATE,
    DEFAULT_NUM_WORKERS,
    DEFAULT_PATIENCE,
    DEFAULT_SEED,
    SUPPORTED_ARCHITECTURES,
    TrainingConfig,
)
from .errors import ConfigurationError, ProposalFiveClassError
from .provenance import load_split_provenance
from .smoke import run_smoke_test
from .train import run_training


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m proposal_five_class",
        description=(
            "Provisional five-class skin classification training pipeline "
            "(EfficientNet-B3 default; MobileNetV3-Large and ResNet-50 baselines "
            "supported). Accepts only train/validation CSVs and never accepts, "
            "opens, or evaluates test.csv."
        ),
    )
    parser.add_argument("--train-csv", type=Path, required=True, help="Path to train.csv")
    parser.add_argument(
        "--validation-csv", type=Path, required=True, help="Path to validation.csv"
    )
    parser.add_argument(
        "--data-root",
        type=Path,
        required=True,
        help=(
            "Portable image root: either the directory containing IMG_CLASSES/... or "
            "the IMG_CLASSES directory itself."
        ),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="New unique output directory (must not exist; existing paths are never overwritten).",
    )
    parser.add_argument(
        "--epochs",
        type=int,
        default=DEFAULT_EPOCHS,
        help=f"Maximum training epochs (default: {DEFAULT_EPOCHS})",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Training/validation batch size (default: {DEFAULT_BATCH_SIZE}; lower if GPU memory is limited)",
    )
    parser.add_argument(
        "--learning-rate",
        type=float,
        default=DEFAULT_LEARNING_RATE,
        help=f"AdamW/OneCycleLR max learning rate (default: {DEFAULT_LEARNING_RATE})",
    )
    parser.add_argument(
        "--num-workers",
        type=int,
        default=DEFAULT_NUM_WORKERS,
        help=f"DataLoader worker processes (default: {DEFAULT_NUM_WORKERS})",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help=f"Random seed (default: {DEFAULT_SEED})",
    )
    parser.add_argument(
        "--patience",
        type=int,
        default=DEFAULT_PATIENCE,
        help=f"Early-stopping patience on validation macro-F1 (default: {DEFAULT_PATIENCE})",
    )
    parser.add_argument(
        "--architecture",
        choices=SUPPORTED_ARCHITECTURES,
        default=DEFAULT_ARCHITECTURE,
        help=(
            "torchvision architecture for the five-class baseline "
            f"(default: {DEFAULT_ARCHITECTURE}; choices: "
            f"{', '.join(SUPPORTED_ARCHITECTURES)})."
        ),
    )
    parser.add_argument(
        "--pretrained-weights",
        choices=("imagenet1k_v1", "local", "none"),
        default=None,
        help=(
            "Pretrained weights source. Default for real training: imagenet1k_v1. "
            "'local' requires --weights-path. 'none' is allowed only with --smoke-test. "
            "When --weights-path is supplied, local is selected automatically."
        ),
    )
    parser.add_argument(
        "--weights-path",
        type=Path,
        default=None,
        help=(
            "Explicit local ImageNet-1K state_dict path matching the selected "
            "architecture (torchvision compatible, 1000-class classifier). "
            "Avoids network download."
        ),
    )
    parser.add_argument(
        "--split-manifest",
        type=Path,
        default=None,
        help="Path to split_manifest.csv (default: sibling of --train-csv)",
    )
    parser.add_argument(
        "--split-config",
        type=Path,
        default=None,
        help="Path to split_config.json (default: sibling of --train-csv)",
    )
    parser.add_argument(
        "--device",
        choices=("auto", "cpu", "cuda"),
        default="auto",
        help="Device selection (default: auto; CUDA used automatically when available)",
    )
    parser.add_argument(
        "--resume-from",
        type=Path,
        default=None,
        help=(
            "Path to a checkpoint (normally last_checkpoint.pth from a previous "
            "run) to resume exactly. Restores model, optimizer, OneCycleLR, AMP "
            "GradScaler, early-stopping state, RNG states and dataloader generator "
            "state, and continues at the next epoch. Existing checkpoints are "
            "never overwritten on a fresh run; incompatible settings are rejected."
        ),
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help=(
            "Run a small real-image forward/loss smoke test only. No optimizer, "
            "backward pass, weight update, or training checkpoints. Uses no "
            "pretrained weights unless explicitly requested."
        ),
    )
    return parser


def _resolve_config(args: argparse.Namespace) -> TrainingConfig:
    train_csv = args.train_csv.expanduser().resolve()
    validation_csv = args.validation_csv.expanduser().resolve()
    data_root = args.data_root.expanduser().resolve()
    output_dir = args.output_dir.expanduser().resolve()
    split_manifest = (
        args.split_manifest.expanduser().resolve()
        if args.split_manifest is not None
        else (train_csv.parent / "split_manifest.csv").resolve()
    )
    split_config = (
        args.split_config.expanduser().resolve()
        if args.split_config is not None
        else (train_csv.parent / "split_config.json").resolve()
    )
    weights_path = (
        args.weights_path.expanduser().resolve()
        if args.weights_path is not None
        else None
    )
    resume_from = (
        args.resume_from.expanduser().resolve()
        if args.resume_from is not None
        else None
    )
    if args.smoke_test and resume_from is not None:
        raise ConfigurationError(
            "--resume-from cannot be combined with --smoke-test; smoke mode "
            "never creates or restores training checkpoints."
        )

    selection = args.pretrained_weights
    if weights_path is not None:
        if selection not in (None, "local"):
            raise ConfigurationError(
                "--weights-path cannot be combined with --pretrained-weights "
                f"{selection}; omit --pretrained-weights or use 'local'."
            )
        selection = "local"
    elif selection is None:
        selection = "none" if args.smoke_test else "imagenet1k_v1"
    if selection == "none" and not args.smoke_test:
        raise ConfigurationError(
            "'--pretrained-weights none' is only allowed with --smoke-test. "
            "Real training requires ImageNet pretrained weights or a local weights path."
        )
    if selection == "local" and weights_path is None:
        raise ConfigurationError(
            "'--pretrained-weights local' requires --weights-path PATH."
        )

    return TrainingConfig(
        train_csv=train_csv,
        validation_csv=validation_csv,
        data_root=data_root,
        output_dir=output_dir,
        split_manifest=split_manifest,
        split_config=split_config,
        epochs=args.epochs,
        batch_size=args.batch_size,
        learning_rate=args.learning_rate,
        num_workers=args.num_workers,
        seed=args.seed,
        patience=args.patience,
        pretrained_weights=selection,
        weights_path=weights_path,
        device=args.device,
        smoke_test=bool(args.smoke_test),
        resume_from=resume_from,
        architecture=args.architecture,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = _resolve_config(args)
        if config.output_dir.exists() and config.resume_from is None:
            raise ConfigurationError(
                f"Output directory already exists; refusing to overwrite: {config.output_dir}"
            )
        provenance = load_split_provenance(config)
        if config.smoke_test:
            result = run_smoke_test(config, provenance)
            print("=== Smoke test completed (forward/loss only; no training) ===")
            print(f"Result: {config.output_dir / 'smoke_test.json'}")
            print(f"Pretrained weights: {result['model']['pretrained_weight_identifier']}")
            print(f"Classes: {result['classes']}")
            for split_name, split_result in result["results"].items():
                print(
                    f"{split_name}: rows={split_result['dataset_rows']}, "
                    f"samples={split_result['samples_used']}, "
                    f"input_shape={split_result['input_tensor_shape']}, "
                    f"logits_shape={split_result['logits_shape']}, "
                    f"loss={split_result['loss']:.6f}"
                )
            print("Training performed: False; backward/optimizer/checkpoints: False")
            print("Test partition loaded/evaluated: False")
            return 0

        if config.resume_from is not None:
            print(f"Resuming from checkpoint: {config.resume_from}")
        summary = run_training(config, provenance)
        print("=== Training run finished ===")
        print(f"Status: {summary['status']}")
        print(f"Output directory: {summary['output_dir']}")
        print(f"Epochs completed: {summary['epochs_completed']} / {summary['epochs_requested']}")
        print(f"Best epoch: {summary['best_epoch']} (validation macro-F1={summary['best_val_macro_f1']:.6f})")
        print(f"Checkpoint: {config.output_dir / 'best_model.pth'}")
        print(f"Summary: {config.output_dir / 'run_summary.json'}")
        print(f"Recovery archive: {summary.get('recovery_archive', {}).get('path', config.output_dir / 'mediscan_effnet_b3_recovery_artifacts.zip')}")
        print("Test partition loaded/evaluated: False")
        return 0
    except ProposalFiveClassError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"ERROR: I/O failure: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("ERROR: interrupted by user", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
