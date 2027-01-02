# Proposal Five-Class Baseline Training Pipeline (Isolated Package)

This package is an isolated implementation for the proposed five-class
skin classification experiment. It does **not** reuse the legacy HAM10000
seven-class taxonomy or the existing four-/six-class training scripts.

It supports three comparable torchvision baselines through one shared training
pipeline:

- `efficientnet_b3` — **default**, preserving the existing EfficientNet-B3
  protocol and defaults;
- `mobilenet_v3_large` — MobileNetV3-Large baseline;
- `resnet50` — ResNet-50 baseline.

> **Provisional research use only.** Labels are dataset-provided folder labels,
> not independently clinically verified. Patient identity is unavailable. A subsequent partial HAM10000 join found
> shared lesion IDs across training and validation. The test
> partition is held out and is never accepted, loaded, or evaluated by training.
> Dataset author permission/licensing remains pending; keep data and model
> artifacts local/private and do not publish derived weights without permission.
> Do not start GPU baseline training until the licensing/supervisor decision is
> recorded.

## Classes (exact order)

`Eczema`, `Melanoma`, `BCC`, `NV`, `BKL` (indices `0..4`).

## Supported architectures and model policy

| `--architecture` | Backbone | torchvision builder | Pretrained weights (`imagenet1k_v1`) | Five-class head |
|---|---|---|---|---|
| `efficientnet_b3` (default) | EfficientNet-B3 | `torchvision.models.efficientnet_b3` | `EfficientNet_B3_Weights.IMAGENET1K_V1` | `Sequential(Dropout(0.3, inplace=True), Linear(1536, 5))` |
| `mobilenet_v3_large` | MobileNetV3-Large | `torchvision.models.mobilenet_v3_large` | `MobileNet_V3_Large_Weights.IMAGENET1K_V1` | `Sequential(Dropout(0.3, inplace=True), Linear(960, 5))` |
| `resnet50` | ResNet-50 | `torchvision.models.resnet50` | `ResNet50_Weights.IMAGENET1K_V1` | `Sequential(Dropout(0.3, inplace=True), Linear(2048, 5))` |

- For EfficientNet-B3 and MobileNetV3-Large the whole `classifier` module is
  replaced; for ResNet-50 the `fc` layer is replaced by the same homogeneous
  head structure. All architectures output logits with shape `[batch_size, 5]`
  in the fixed class order above.
- Pretrained ImageNet-1K weights are loaded strictly into the original
  1000-class architecture first, then the five-class head is installed. The
  expected V1 weight files/URLs are:
  - EfficientNet-B3: `efficientnet_b3_rwightman-b3899882.pth`
    (`https://download.pytorch.org/models/efficientnet_b3_rwightman-b3899882.pth`)
  - MobileNetV3-Large: `mobilenet_v3_large-8738ca79.pth`
    (`https://download.pytorch.org/models/mobilenet_v3_large-8738ca79.pth`)
  - ResNet-50: `resnet50-0676ba61.pth`
    (`https://download.pytorch.org/models/resnet50-0676ba61.pth`)
- Real training never falls back to random initialization. If ImageNet weights
  cannot be obtained, model construction fails clearly; an offline local
  ImageNet-1K state_dict must match the selected architecture and is loaded
  strictly (`--pretrained-weights local --weights-path PATH`). Untrained weights
  (`--pretrained-weights none`) are permitted only for explicit `--smoke-test`
  runs and unit tests.
- Shared preprocessing: RGB; resize short side 320 (bicubic) + center crop
  300×300; ImageNet mean/std.
- Shared training-only augmentation: random rotation ±7°, center crop 300,
  horizontal flip p=0.5, restrained ColorJitter (brightness/contrast/saturation
  0.1, hue 0.02). Validation: deterministic resize/crop + normalization only.
- Shared optimization protocol: AdamW constructed with learning rate `5e-5`
  (weight decay 0.01) and OneCycleLR with `max_lr=5e-5` stepped once per
  optimizer update/batch. With PyTorch's default `div_factor=25`, the first
  scheduled LR is `2e-6`, ramping to `5e-5` and annealing to the final LR.
  CrossEntropyLoss label smoothing 0.1, batch size 32 default, up to 60 epochs,
  early stopping patience 10 on validation macro-F1, best checkpoint by
  validation macro-F1. Same metrics and per-class reporting for every baseline.
- Mixed precision is used for **CUDA training only**: `float16` autocast plus
  GradScaler. All validation forward passes and validation loss calculations
  explicitly disable autocast and run in **FP32** (`float32` images, logits,
  and model parameters). Validation logits and loss are checked for finite
  values per batch, and errors include the validation batch index.
- No class weighting, oversampling, focal loss, or other unreviewed changes.

### Architecture-specific stability checks (required before full GPU runs)

The shared initial LR `5e-5`, batch size `32`, and AMP settings are the
controlled baseline settings for comparability with EfficientNet-B3. Before
committing GPU time to either new 60-epoch baseline, complete these checks and
record the outcome in the run notes:

1. Verify the CUDA environment and dependencies (see GPU requirements below).
2. Run a smoke test for the selected architecture with ImageNet-1K weights
   into a unique output directory (no optimizer or backward pass). This checks
   layer/head compatibility, image loading, forward pass, and loss computation.
3. Run a short pilot (for example `--epochs 1`, same `--batch-size 32`,
   `--learning-rate 5e-5`, `--seed 42`) into a separate throwaway pilot output
   directory. Confirm training/validation losses are finite, optimizer updates
   and scheduler steps complete, checkpoints are written and readable, and GPU
   memory has headroom.
4. If the GPU runs out of memory, rerun with `--batch-size 16` in a **fresh**
   output directory and document the change; never change batch size midway
   through a resumed run.
5. If a pilot shows non-finite losses, AMP divergence, or other instability,
   stop and document the evidence before changing anything. Any architecture-
   specific LR adjustment (for example `2.5e-5`) must be recorded with its
   rationale and run as a fresh configuration; do not silently alter settings
   or mix settings in one resumed run. Pilot runs are excluded from final
   baseline comparisons and must never use `test.csv`.

CPU unit tests verify construction, `[batch_size, 5]` shape, finite loss and
gradients on synthetic 300×300 inputs, pretrained loading/failure behavior, and
strict checkpoint resume for all three architectures, but they do not measure
GPU memory or GPU AMP stability. For completed GPU baselines see the [skin research record](../../docs/skin-research.md).

## GPU requirements

- Real training requires a CUDA-enabled PyTorch/torchvision build and a CUDA
  GPU. The local research machine uses CPU-only PyTorch (`2.4.1+cpu`);
  `--smoke-test` on CPU is not a substitute for the GPU stability pilot.
- Batch size 32 at 300×300 with FP16 autocast is the target protocol. A GPU
  with at least 16 GB VRAM (for example Kaggle T4 x2 or P100) is recommended;
  ResNet-50 has substantially more parameters than MobileNetV3-Large. If
  memory is insufficient, lower batch size to 16 in a fresh output directory
  and document it.
- Runtime dependencies: Python 3.11 was used locally with `torch 2.4.1`,
  `torchvision 0.19.1`, `numpy 1.26.4`, `Pillow 11.0.0`, `scikit-learn 1.5.2`
  (CPU builds locally). See `requirements.txt` in the Kaggle handoff bundle.
- Keep several GB of free working storage per run: each epoch atomically saves
  `last_checkpoint.pth` (plus `best_model.pth` on improvement), and completion
  packages both checkpoints into the recovery ZIP.

## Portable data layout and dataset input requirements

The training command resolves images through each row's `relative_path` under
`--data-root`. It accepts either:

1. `--data-root /path/to/extracted/IMG_CLASSES` (manifest paths start with
   `IMG_CLASSES/...`; the duplicate leading `IMG_CLASSES` is stripped), or
2. `--data-root /path/to/extracted` / any parent containing `IMG_CLASSES/...`.

`original_path` (absolute Windows path) is not used for loading. Required split
columns include `relative_path`, `proposed_class`, `partition`, `sha256`, and
`label_status`; the full 27-column split schema is accepted.

Place the split directory files (`train.csv`, `validation.csv`,
`split_manifest.csv`, `split_config.json`; do **not** pass `test.csv`) together
for provenance hashing. By default `split_manifest.csv` and `split_config.json`
are read from siblings of `--train-csv`.

For Kaggle, attach the private code/splits handoff bundle and the original
private skin image dataset (preserving `IMG_CLASSES/...` and original class
folder/image names) as two separate inputs. Do not combine raw images,
checkpoints, or `test.csv` into the code bundle. Keep all inputs and outputs
private pending dataset author permission/licensing and supervisor approval.

## Windows training example

The local machine has CPU-only PyTorch, so use a GPU runtime for real training.
Run from the ai-server directory with SKIN_SPLITS, SKIN_IMAGES and SKIN_RUNS set to private directories outside Git. Example for
MobileNetV3-Large (use a different unique output directory and
`--architecture resnet50` for ResNet-50):

```powershell
$py = ".\.venv\Scripts\python.exe"
$stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd_HHmmssZ")
& $py -m proposal_five_class `
  --train-csv "$env:SKIN_SPLITS\train.csv" `
  --validation-csv "$env:SKIN_SPLITS\validation.csv" `
  --data-root "$env:SKIN_IMAGES" `
  --output-dir "$env:SKIN_RUNS\mobilenet_v3_large_seed42_b32_$stamp" `
  --architecture mobilenet_v3_large `
  --epochs 60 --batch-size 32 --learning-rate 5e-5 --num-workers 4 --seed 42
```

Local `--weights-path` example (torchvision ImageNet-1K state_dict, 1000-class,
matching the selected architecture):

```powershell
& $py -m proposal_five_class ... --architecture resnet50 `
  --weights-path "C:\path\to\resnet50-0676ba61.pth" --pretrained-weights local
```

## Launch on Kaggle GPU (separate runs for the two new baselines)

Assume the private dataset is mounted so `IMG_CLASSES/` is visible under
`/kaggle/input/<dataset>/IMG_CLASSES` (or pass its parent), and the private
handoff bundle provides `splits/train.csv`, `splits/validation.csv`,
`splits/split_manifest.csv`, and `splits/split_config.json`. Only start these
full runs after the stability checks, licensing decision, and supervisor
approval are recorded.

MobileNetV3-Large:

```bash
%%bash
set -euo pipefail
BUNDLE=$(dirname "$(find /kaggle/input -type d -name proposal_five_class -print -quit)")
IMG_CLASSES=$(find /kaggle/input -type d -name IMG_CLASSES -print -quit)
export PYTHONPATH="$BUNDLE${PYTHONPATH:+:$PYTHONPATH}"
STAMP=$(date -u +%Y%m%d_%H%M%SZ)
OUT="/kaggle/working/runs/mobilenet_v3_large_seed42_b32_${STAMP}"
python -m proposal_five_class \
  --train-csv "$BUNDLE/splits/train.csv" \
  --validation-csv "$BUNDLE/splits/validation.csv" \
  --data-root "$IMG_CLASSES" \
  --output-dir "$OUT" \
  --architecture mobilenet_v3_large \
  --epochs 60 --batch-size 32 --learning-rate 5e-5 --num-workers 4 --seed 42 \
  --pretrained-weights imagenet1k_v1 --device cuda
```

ResNet-50:

```bash
%%bash
set -euo pipefail
BUNDLE=$(dirname "$(find /kaggle/input -type d -name proposal_five_class -print -quit)")
IMG_CLASSES=$(find /kaggle/input -type d -name IMG_CLASSES -print -quit)
export PYTHONPATH="$BUNDLE${PYTHONPATH:+:$PYTHONPATH}"
STAMP=$(date -u +%Y%m%d_%H%M%SZ)
OUT="/kaggle/working/runs/resnet50_seed42_b32_${STAMP}"
python -m proposal_five_class \
  --train-csv "$BUNDLE/splits/train.csv" \
  --validation-csv "$BUNDLE/splits/validation.csv" \
  --data-root "$IMG_CLASSES" \
  --output-dir "$OUT" \
  --architecture resnet50 \
  --epochs 60 --batch-size 32 --learning-rate 5e-5 --num-workers 4 --seed 42 \
  --pretrained-weights imagenet1k_v1 --device cuda
```

Run each baseline into its own unique output directory. If the GPU runs out of
memory, lower only batch size (e.g. `--batch-size 16`) into a fresh output
directory and document it; do not change batch size on resume. If internet is
disabled, upload the matching torchvision state_dict as a private dataset input
and use
`--weights-path /kaggle/input/<weights-dataset>/<filename>.pth --pretrained-weights local`
with the exact filename listed above. No random-weight fallback is used in real
training.

## Launch on Google Colab GPU

Use the same commands as above, replacing the bundle/data paths with your
mounted Colab paths and selecting `--architecture mobilenet_v3_large` or
`--architecture resnet50` in separate runs. PyTorch, torchvision, NumPy,
Pillow, and scikit-learn are required. Never put raw images, `test.csv`, or
checkpoints in git.

## Smoke test (CPU, no full training, no weights download by default)

`--smoke-test` validates the CSVs/paths, reads a few real images from train and
validation, builds the selected architecture (default EfficientNet-B3;
`--architecture mobilenet_v3_large` or `resnet50` also supported), and computes
forward + label-smoothed loss only. It performs no backward pass, optimizer
step, checkpoint, or test access. In smoke mode no pretrained weights are
downloaded unless explicitly requested. Example:

```powershell
& $py -m proposal_five_class `
  --train-csv "$env:SKIN_SPLITS\train.csv" `
  --validation-csv "$env:SKIN_SPLITS\validation.csv" `
  --data-root "$env:SKIN_IMAGES" `
  --output-dir "$env:SKIN_RUNS\smoke_mobilenet_<timestamp>" `
  --architecture mobilenet_v3_large `
  --smoke-test --device cpu --num-workers 0
```

## Real-run artifacts (new unique output directory)

`config.json`, `environment.json`, `train_log.csv`, `validation_metrics.csv`,
`validation_per_class_metrics.csv` (per-epoch per-class precision/recall/F1/support),
`best_model.pth`, `last_checkpoint.pth`, `run_summary.json`, `training.log`, and
`mediscan_effnet_b3_recovery_artifacts.zip`.
The recovery archive keeps its legacy filename for compatibility across all
three architectures. Checkpoints include model/optimizer/OneCycleLR/GradScaler
states, completed epoch/global optimizer step, best epoch and validation
macro-F1, early-stopping counter, Python/NumPy/PyTorch CPU/all-CUDA RNG states,
DataLoader generator state, full config snapshot (architecture key/name,
backbone, classifier structure/in_features/dropout, class order, preprocessing,
seed, split provenance hashes, and training configuration), and label caveats.
Validation metrics CSV, per-class metrics CSV, training log, and
`run_summary.json` are updated after every completed epoch. No test metrics are
computed.

`best_model.pth` and `last_checkpoint.pth` are written atomically (flush/fsync
temporary file in the same output directory, then `os.replace`) after every
completed epoch; `best_model.pth` is replaced only on improved validation
macro-F1. A failed save leaves the previous valid checkpoint intact.

At normal completion, early stopping, or a protected stop after a completed
epoch (including `KeyboardInterrupt`), the final packaging step writes
`mediscan_effnet_b3_recovery_artifacts.zip` containing exactly
`best_model.pth`, `last_checkpoint.pth`, `config.json`, `environment.json`,
`run_summary.json`, `train_log.csv`, `training.log`, `validation_metrics.csv`,
`validation_per_class_metrics.csv`, and `SHA256SUMS.txt`. `SHA256SUMS.txt`
lists the SHA-256 of every other member; the ZIP is CRC/hash verified before
atomic replacement.

## Resume an interrupted or paused run

`--resume-from` accepts a path to `last_checkpoint.pth` (or to its run
directory). Resume validates the checkpoint before creating/writing any output:
architecture, class order/names, split hashes, batch size, optimizer/scheduler
configuration, total planned epochs, early-stopping patience, seed, workers,
preprocessing, and mixed-precision mode must match; incompatible settings fail
clearly. **Pass the same `--architecture` as the original run** (the default is
`efficientnet_b3`; a `mobilenet_v3_large` or `resnet50` checkpoint is rejected
if resumed without the matching flag). It restores the model without
downloading or reinitializing pretrained weights, restores AdamW, OneCycleLR
(continuing the existing LR cycle, not restarting it), GradScaler, best
metrics/epoch, early-stopping counter, RNG states, and DataLoader generator
state, then continues at the first incomplete epoch. Prior CSV history, logs,
and `best_model.pth` are preserved in the resumed output directory.

Resume into a new unique output directory (recommended; the source run is left
untouched). Keep all training/scheduler settings and `--architecture` identical
to the original run:

```powershell
$resumeStamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd_HHmmssZ")
$resumedDir = "$env:SKIN_RUNS\mobilenet_v3_large_seed42_resume_$resumeStamp"
& $py -m proposal_five_class `
  --train-csv "$env:SKIN_SPLITS\train.csv" `
  --validation-csv "$env:SKIN_SPLITS\validation.csv" `
  --data-root "$env:SKIN_IMAGES" `
  --output-dir "$resumedDir" `
  --architecture mobilenet_v3_large `
  --epochs 60 --batch-size 32 --learning-rate 5e-5 --num-workers 4 --seed 42 `
  --resume-from "$env:SKIN_RUNS\mobilenet_v3_large_seed42_b32_<ORIGINAL_STAMP>\last_checkpoint.pth"
```

In-place resume into the checkpoint's own run directory is also supported by
passing that same directory as `--output-dir` (no completed epochs are repeated
and CSVs are reconstructed without duplicate rows). After completion, download
`mediscan_effnet_b3_recovery_artifacts.zip` together with the individual run
artifacts. Never upload or pass `test.csv`.

## Tests

The public tests in this checkout are:

- `tests/test_evaluate_five_class_locked_test.py` for the synthetic-only
  locked-test evaluator, safe checkpoint loading, and validation-only
  reproduction checks.
- `tests/test_five_class_skin.py` for the FastAPI five-class skin endpoint,
  readiness reporting, and synthetic upload handling.

Run them from the `ai-server` directory with the project Python 3.11
environment active:

```text
python -m pytest -q tests/test_evaluate_five_class_locked_test.py
python -m pytest -q tests/test_five_class_skin.py
```

The training unit test `tests/test_proposal_five_class_training.py` is not
included in this checkout; it is available only in the research checkout.
