# Conjunctiva development study

## Decision

Predict the provider's continuous laboratory Hb value in g/dL from a supplied palpebral segment. This tests a possible visual association with a lab measurement. It does not label pallor, diagnose anaemia, accept a phone photo or measure clinical sensitivity. No new clinical decision rule is defined. Use population and measurement context before defining a separate binary protocol, including age, sex, pregnancy where applicable and relevant adjustments under the [WHO guideline](https://www.who.int/publications/i/item/9789240088542).

The project proposal (pp. 6, 8-9) motivates a 380-pixel EfficientNet-B4 comparison. A small sample, no verified deployment detector, controlled lighting and no validated screening labels argue for frozen backbones, manual ROIs and regression first. A generic COCO model supplies no evidence of conjunctiva localization. No detector, ResNet comparison, end-to-end fine-tuning or threshold search was run. Those require a stronger dataset or a distinct question.

## Source and exclusions

- [Eyes-Defy-Anemia, Kaggle mirror v1](https://www.kaggle.com/datasets/harshwardhanfartale/eyes-defy-anemia) and [Maglietta et al.](https://www.sciencedirect.com/science/article/pii/S0933365722002299). See also [Dimauro et al.](https://doi.org/10.3390/app10144804) and [Dimauro and Simone](https://doi.org/10.3390/electronics9090997). Mirror metadata declares CC BY-SA 4.0. Retain attribution and verify original permissions before redistribution. No subject records or weights belong in Git.
- The archive directory lists 218 JPGs, 644 PNGs, two spreadsheets and an acquisition note. The study used only the numbered site workbooks and individual palpebral segments. Number links a site folder to a workbook record. The provider describes paired blood counts. No independent CBC records, globally unique patient IDs, exact session timing or pregnancy information were verified. The Samsung S6, optical attachment and controlled white LED differ from freehand mobile capture.
- India has 95 records and Italy 123. Parse decimal commas. Exclude one missing Hb and 31 unusable Italian segments (30 invalid alpha masks, one unexpected format). Two spelling variants map to the same anatomical region. Alternate copies require equal decoded crops or exclusion. Keep 186 (95 India, 91 Italy). This asymmetric attrition can bias comparisons.
- Validate PNG checksums and discard metadata, permitting only damaged ancillary iCCP checksums. 63 retained files had this issue. Preserve encoded channel values without ICC correction. Use alpha >=128 to form a tight box on a black background. This is a limitation for colour transfer. Match decoded RGB pixels including dimensions, quarantine conflicting labels, Hb or IDs, collapse exact copies and union perceptual candidates (64-bit DCT hash distance <=4) transitively with all supplied patient and session links. 186 unique pixel arrays, nine candidate pairs, zero exact conflicts. Similarity is an imperfect leakage control.
- [Earlier intake](MEDICAL_DATA_INTAKE.md), [cleaning](DATA_CLEANING_RESULTS.md), [classification pilot](MEDICAL_TRAINING_RUNS.md) and [separate nail study](MODEL_DATA_WORK_2026_10_25.md) remain historical. The historical CP URL returned 403. A [second CP mirror](https://www.kaggle.com/datasets/kumudranjanguptaji/cp-anemic-ghana) named in Untitled2.ipynb had a different ZIP digest but reproduced 710 matched rows, 485 unique arrays, 86 conflicting Hb groups, one cross-label group and 45 near pairs among unique arrays. Excluding conflicts and near-pair endpoints leaves 146 Anemic and 202 Non-anemic. IMAGE_ID does not establish patient identity. Do not train on this intake as confirmed CBC truth. The [original CP release](https://data.mendeley.com/datasets/m53vz6b7fx/2) and [Ghana nails release](https://data.mendeley.com/datasets/2xx4j3kjg2/1) report removal. Check permissions independently. The pinned nail mirror decodes to 4,260 PNGs, 2,087 unique arrays, 1,400 repeated groups and 148 near pairs after deduplication (702 before). No workbook in that archive. Never join Hb between datasets.

## Run from ai-server

Use Python 3.11 and a private working directory outside Git. The same CLI runs in a private notebook shell with the repository as the current checkout. For GPU feature extraction set CUBLAS_WORKSPACE_CONFIG=:4096:8 before Python and append --device cuda to training. Only CPU was tested. Never upload private data to run these commands.

```bash
python -m pip install -r anemia_research/requirements.txt
# Set WORK to a new private output root and SOURCE to the expanded "dataset anemia" folder.
python -m anemia_research.eyes "$SOURCE" "$WORK/cohort"
python -m anemia_research.data "$WORK/cohort/manifest.csv" "$WORK/split" --target hb --grouping image
# Set PIN to the printed freeze SHA-256 after reviewing the intake and split.
curl -fL https://download.pytorch.org/models/mobilenet_v3_small-047dcff4.pth -o "$WORK/mobile.pth"
curl -fL https://download.pytorch.org/models/efficientnet_b4_rwightman-23ab8bcd.pth -o "$WORK/b4.pth"
python -m anemia_research.train "$WORK/cohort" "$WORK/split" "$WORK/color" --pin "$PIN" --arch color
for arch in mobile b4 mobile_color
do
  python -m anemia_research.train "$WORK/cohort" "$WORK/split" "$WORK/$arch" --pin "$PIN" --arch "$arch" --weights "$WORK/${arch%_color}.pth"
done
python -m anemia_research.contrast "$WORK/split" "$PIN" "$WORK/contrast.json" "$WORK/color" "$WORK/mobile" "$WORK/b4" "$WORK/mobile_color"
# Use the independently recorded head digest for replay.
python -m anemia_research.train "$WORK/cohort" "$WORK/split" "$WORK/replay" --arch color --pin "$PIN" --replay "$WORK/color/head.pt" --checkpoint-pin "$HEAD_PIN"
```

For another prepared cohort the exact CSV header is `path,source,label,hb_g_dl,patient_id,session_id`. Paths must be relative to the CSV directory. Use cropped palpebral regions only. Supply pseudonymous, globally scoped verified identifiers and --grouping patient if available. Otherwise use session for verified sessions only or image explicitly. Do not infer IDs from filenames. All provided links are respected, partial identifier coverage fails. Hb must be finite and positive for regression. Binary mode requires externally justified labels exactly Non-anemic (0) and Anemic (1). Hb is optional in binary mode and never converted to labels. No real binary run here.

Seed 42. Search 512 group shuffles for approximate 70/15/15 proportions by site (and binary label where applicable). Keep the first best count match. Training and reporting open only train and validation partitions. Keep the reserve manifest, crops and original records separate from development. Any future evaluation must pin its protocol and inputs before use.

Frozen ImageNet features use bicubic aspect-preserving 380 square padding, ImageNet normalization and one extra horizontal flip per training crop. Avoid aggressive hue, brightness, blur and erasing. Colour uses foreground RGB means, standard deviations, red minus green and red fraction before padding. Standardize features from training only. Linear heads use MSE for Hb or inverse-frequency cross entropy for binary labels, AdamW, weight decay 0.01, cosine schedule, batch 32, maximum 50 epochs, patience eight, earliest best validation MAE or balanced accuracy. Neural heads use dropout 0.3 and learning rate 0.0001. Colour alone uses no dropout and learning rate 0.01. GPU mode moves the frozen encoder only.

The head requires the exact backbone specified by run metadata. Only pinned weights-only state dictionaries are accepted. Save run.json, history.json, head.pt, validation.json, predictions.json and hashes.json in each new directory. Checkpoint replay recalculates validation features. Binary metrics use argmax (ties 0), actual rows and predicted columns, positive-class ROC AUC, Brier score and weighted absolute observed-minus-predicted frequency in ten equal-width bins. Single-class AUC is undefined. No calibration or abstention policy was learned.

Run `python -m pytest -q tests/test_anemia_research.py tests/test_anemia_status.py tests/test_preview.py` with the API dependencies installed. The authenticated GET /api/v1/models/anemia/status contract reports unavailable. POST /api/v1/detect/anemia stays inconclusive. No patient result, advice, history or gateway path consumes these heads.

## Development results, 1 January 2027

CPU, Python 3.11.9, PyTorch 2.4.1 and torchvision 0.19.1. 130 training images (67 India, 63 Italy), 28 validation images (14 each), 28 reserved. This image-level split does not establish patient independence. No inference, selection or calibration used the reserve.

| Method | Selected epoch | Validation MAE | RMSE | India MAE | Italy MAE |
| --- | ---: | ---: | ---: | ---: | ---: |
| Training mean | - | 2.244 | 2.613 | - | - |
| Training mean per site | - | 1.445 | 1.765 | 2.125 | 0.765 |
| Colour | 33 | 1.396 | 1.668 | 1.812 | 0.980 |
| MobileNetV3-Small | 29 | 1.687 | 2.128 | 2.382 | 0.993 |
| EfficientNet-B4 | 33 | 1.707 | 2.137 | 2.220 | 1.195 |
| MobileNetV3-Small with colour | 44 | 1.669 | 2.065 | 2.321 | 1.017 |

Errors in g/dL. Site means differ substantially (training India 11.66, Italy 14.65). Site and demographic fields never enter the model. Image appearance, equipment, mask production or cohort selection could still reveal source. Colour improves over the site control in India and loses in Italy. Its pooled MAE difference is -0.049 g/dL with a descriptive 95% interval of -0.338 to +0.228. Paired percentile bootstrap, 10,000 draws of 27 validation groups with replacement, seed 42, with each group carrying all its images. Assumes independent groups, ignores selection and training variability and cannot substitute for a patient-level interval.

Keep colour as a development baseline only. Audit site-specific exclusions and establish patient/session and CBC linkage. Compare against site-only predictions on a separately sourced cohort under a documented capture protocol. Develop and evaluate localization separately before any full-photo inference. The proposed binary accuracy and sensitivity targets remain unevaluated.
