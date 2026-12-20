# Google Colab T4 GPU Training Guide (SkinDisNet & CP-AnemiC)

Use these copy-pasteable cells in a Google Colab notebook with **Runtime → Change runtime type → T4 GPU** selected. All resulting checkpoints remain research-only (`clinical_approved: false`) until independent external clinical validation is completed.

---

## Cell 1 — Clone `Waqar` & Verify T4 GPU

```bash
!git clone -b Waqar https://github.com/faizan03434/MediScan-AI.git
%cd /content/MediScan-AI/ai-server
!pip install -q timm openpyxl==3.1.5
!python -c "import torch, timm; print('CUDA:', torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU', '| timm:', timm.__version__)"
```

---

## Cell 2 — Acquire & Prepare Both Audited Datasets

No Kaggle API key is required for these two version-pinned public mirrors; the intake scripts verify archive byte sizes, SHA-256 digests, duplicate pixels, and patient/group splits automatically.

```bash
import os
os.environ["PYTHONPATH"] = ".:training"

# 1) 6-class SkinDisNet (~213 MB) -> patient-disjoint split (1,143 train / 263 val / 227 test)
!PYTHONPATH=.:training python training/acquire_skin_kaggle.py --parallel
!PYTHONPATH=.:training python training/prepare_skindisnet_research.py

# 2) Binary Conjunctival Anemia CP-AnemiC (~8.3 MB) -> deduplicated cleaned view (348 images)
!PYTHONPATH=.:training python training/acquire_medical_research.py --dataset cp_anemic
!PYTHONPATH=.:training python -m training.clean_medical_intake
```

---

## Cell 3 — Train 6-Class Skin Model (`train_skin_colab.py`)

Runs 2-stage CUDA AMP fine-tuning (4-epoch frozen-backbone warmup + up to 36-epoch full unfreeze with differential learning rates, `CosineAnnealingLR`, `WeightedRandomSampler`, class-weighted `CrossEntropyLoss(label_smoothing=0.05)`, and mild medically-safe augmentations).

Supported `--arch` options: `convnext_tiny` (default), `tf_efficientnetv2_s`, `efficientnet_b2`.

```bash
!PYTHONPATH=.:training python training/train_skin_colab.py \
  --arch convnext_tiny \
  --img-size 288 \
  --batch-size 32 \
  --warmup-epochs 4 \
  --finetune-epochs 36 \
  --patience 10 \
  --output models/research/skindisnet-convnext-tiny-v1
```

Optional comparison run with `tf_efficientnetv2_s`:

```bash
!PYTHONPATH=.:training python training/train_skin_colab.py \
  --arch tf_efficientnetv2_s \
  --img-size 300 \
  --batch-size 32 \
  --output models/research/skindisnet-effnetv2s-v1
```

---

## Cell 3B — Train Multimodal 6-Class Skin Model v2 (`train_skin_multimodal_colab.py`)

Fuses `convnext_tiny` (`drop_path_rate=0.2`) visual embeddings with train-fitted clinical metadata (`Age`, `Sex`, `Leision_location` from `SkinDisNet_Metadata.csv`), uses class-weighted **Focal Loss** (`--loss focal`, `gamma=2.0`) to boost rare/hard classes such as `Atopic Dermatitis (AD)`, removes sampler double-weighting, adds 15% metadata modality dropout + `weight_decay=0.05`, sweeps post-hoc **Logit Adjustment** (`tau ∈ [0.0, 0.25, 0.5, 0.75, 1.0]`) strictly on validation, and evaluates with **2-view H-flip TTA**:

```bash
!PYTHONPATH=.:training python training/train_skin_multimodal_colab.py --arch convnext_tiny --loss focal --img-size 288 --batch-size 32 --output models/research/skindisnet-multimodal-v2
```

---

## Cell 4 — Train Binary Conjunctival Anemia Models

### Option A (Recommended): Hybrid Frozen `convnext_tiny` + Conjunctival Color Classifier (`train_anemia_hybrid_colab.py`)

Avoids 28M-parameter overfitting on the 243-image training split by pairing PCA-compressed frozen `convnext_tiny` embeddings with 100 explicit full-image + center-50%-crop conjunctival color descriptors (RGB, CIELAB `L*a*b*`, HSV, and `log(R/G)` erythema ratio) inside a leak-free 5-fold CV `LogisticRegression` pipeline with validation threshold tuning:

```bash
!PYTHONPATH=.:training python training/train_anemia_hybrid_colab.py --arch convnext_tiny --img-size 288 --pca-components 32 --output models/research/anemia-hybrid-v1
```

### Option B: End-to-End Fine-Tuning (`train_anemia_colab.py`)

Uses **geometry-only** augmentations (`RandomResizedCrop(0.85, 1.0)`, horizontal flip, `15°` rotation — **zero** hue/saturation/color jitter so palpebral conjunctiva pallor cues are preserved).

Supported `--arch` options: `convnext_tiny` (default), `efficientnet_b2`, `tf_efficientnetv2_s`.

```bash
!PYTHONPATH=.:training python training/train_anemia_colab.py \
  --arch convnext_tiny \
  --img-size 288 \
  --batch-size 16 \
  --warmup-epochs 4 \
  --finetune-epochs 36 \
  --patience 10 \
  --output models/research/anemia-convnext-tiny-v1
```

---

## Cell 5 — Optional External Training Data + DINOv2 Upgrades (`v2` Anemia & `v3` Skin)

External datasets are deduplicated by SHA-256 and decoded pixels against our internal cohorts and appended **strictly to training splits only** (keeping the original `52 val / 53 test` CP-AnemiC and `263 val / 227 test` SkinDisNet benchmarks untouched).

### Download External Kaggle Datasets (requires `~/.kaggle/kaggle.json` or `KAGGLE_USERNAME` + `KAGGLE_KEY`)

```bash
!pip install -q kaggle
!mkdir -p datasets/kaggle/eyes_defy_anemia/raw datasets/kaggle/dermnet/raw
!kaggle datasets download -d harshwardhanfartale/eyes-defy-anemia -p datasets/kaggle/eyes_defy_anemia/raw --unzip
!kaggle datasets download -d shubhamgoel27/dermnet -p datasets/kaggle/dermnet/raw --unzip
```

### Run Anemia v2 (`train_anemia_v2_colab.py` — DINOv2 + Shades-of-Gray Color Soft-Voting Ensemble)

```bash
!PYTHONPATH=.:training python training/train_anemia_v2_colab.py \
  --extra-dataset-dir datasets/kaggle/eyes_defy_anemia/raw \
  --img-size 280 \
  --pca-components 48 \
  --output models/research/anemia-v2-dinov2
```

### Run Skin v3 (`train_skin_v3_colab.py` — DINOv2 Last-4-Block Fine-Tuning + DermNet Rare-Class Boost + Metadata Fusion)

```bash
!PYTHONPATH=.:training python training/train_skin_v3_colab.py \
  --dermnet-dir datasets/kaggle/dermnet/raw \
  --max-external-per-class 250 \
  --img-size 280 \
  --batch-size 32 \
  --output models/research/skindisnet-v3-dinov2
```

---

## Cell 6 — Inspect & Download JSON Model Cards

Each run writes `weights.pt`, `training_history.json`, and `model_card.json` (containing balanced accuracy, ordinary accuracy, per-class precision/recall/F1/support, sensitivity/specificity, and the full confusion matrix).

```python
import json
from pathlib import Path

for card_path in sorted(Path("models/research").glob("*-v1/model_card.json")):
    card = json.loads(card_path.read_text())
    print(f"=== {card['model']} ({card['architecture']}) ===")
    print("  Val Balanced Acc :", f"{card['validation_balanced_accuracy'] * 100:.2f}%")
    print("  Test Balanced Acc:", f"{card['test_balanced_accuracy'] * 100:.2f}%")
    print("  Per-class Test   :", json.dumps(card["test_per_class"], indent=2))
    print("  Confusion Matrix :", card["test_confusion_matrix"])
```
