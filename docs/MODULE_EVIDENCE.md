# What the three models measure

**Review snapshot, 2 January 2027.** This snapshot contains the merged skin, anaemia and wound research contributions. Start from the repository root and follow the [README](../README.md).

## What happens to a scan?

The Expo app sends the image to the authenticated .NET gateway. The gateway controls access, consent and the result a user can receive. It calls FastAPI with an internal key. Ordinary scans return an inconclusive preview. Research models are separate and must stay out of patient advice and history. See [gateway scan policy](../backend/MediScan.Core/Services/ClinicalScanPolicy.cs), [FastAPI preview](../ai-server/routers/screening_preview.py) and the [setup guide](../README.md#quick-start).

## How to read the numbers

A classifier picks a label. A segmenter draws a mask by choosing which pixels belong to a region. A regression model estimates a number. Each needs a different measure.

| Research question | Evidence | What it means |
| --- | --- | --- |
| Which of five labels best matches a skin image? | [Internal image-level held-out test](skin-internal-results.md). MobileNetV3-Large got 2,591 of 2,668 images correct (97.11% accuracy, 96.60% macro F1). It missed 2 of 462 melanoma-labelled images. | Accuracy counts all correct images. Macro F1 averages the five class scores equally, balancing missed cases and false positives. The model always chooses among eczema, melanoma, BCC, nevus and benign keratosis. An unrelated photo can still receive a high score. |
| Which pixels show the inner lower eyelid? | [Phase 3C](ANEMIA_PHASE3C.md). A MobileNetV3-Small U-Net at 384 pixels scored mean Dice 0.8205 and IoU 0.7024 on 38 Peruvian validation images from 23 provider patient groups. | Both measure overlap with hand-drawn masks, with 1 meaning exact agreement. Dice compares twice the overlap with the sum of mask sizes. IoU divides overlap by the union. These measure region extraction. |
| Can eyelid colour estimate haemoglobin (Hb)? | [Paired development comparison](ANEMIA_PHASE3C.md#paired-roi-to-hb-development-replay). The automatic region passed checks for 37 images from 22 groups. Mean absolute error was 3.8251 g/dL for the India-trained model and 1.0690 g/dL for the Italy-trained model. | MAE is the average distance from linked Hb, ignoring error direction. Lower is better. Both models used the same 37 images. The 74 comparisons reuse observations. No accepted image had reference Hb below 10 g/dL. Binary screening sensitivity remains unknown. |
| Which pixels belong to a wound? | [Wound protocol](WOUND_RESEARCH.md). The 96-pixel U-Net trained on 445 images. On 109 original-size validation masks its mean Dice was 0.6320 and IoU 0.5030; a verified 256-pixel MobileNetV3 candidate scored 0.7536 and 0.6465 on the same masks. For 10 wounds below 1% of the frame, Dice was 0.4378 versus baseline 0.2261. | Pixel count changes with the framing. Physical area requires validated scale and geometry. Stage classification requires separately reviewed labels. The demo returns neither. The 256-pixel candidate is development-validation only: architecture, initialization, loss and resolution changed together, and its three zero-overlap masks included one empty prediction. |

## Why the numbers have limits

**Two different sets each contained 2,668 images.** The [fixed panel](skin-internal-results.md) used the seed-42 test partition after validation-based selection. The [evaluator](../ai-server/scripts/evaluate_five_class_locked_test.py) requires a pinned CSV containing only test rows. The [source audit](../ai-server/scripts/audit_skin_sources.py) used the training and validation partitions only.

- **Skin.** The proposal named EfficientNet-B3. MobileNet led on validation macro F1 before the held-out run. The [development audit](skin-research.md) found that a lookup using image width and height alone matched 2,272 of 2,668 validation labels (85.16%). Matching filename stems to HAM10000 metadata linked 236 lesion IDs across development training and validation, covering 245 validation rows. These counts concern development only. The network sees resized pixels, which can still carry source cues. The held-out test measures agreement with folder labels. No test patient or lesion ID audit was established. The control cannot show which cues the CNN used or whether lesions crossed into the test set.
- **Anaemia.** The [cross-site experiments](ANEMIA_PHASE2.md) fitted separate colour models using Eyes-Defy-Anemia. Applying them to Peruvian images exposed large differences between sources. The segmenter used these validation images during selection. The internal [region service](../ai-server/routers/anemia_conjunctiva_research.py) has no patient-facing Hb or binary diagnosis route.
- **Wound.** Repeated visits cannot be ruled out. Both ends of close cross-split matches were excluded using development images. The [older 128-pixel study](TRAINING_UPDATE_2026_10_25.md) used different training membership. The verified 256-pixel replay used repeated validation selection and patient identity is unverified, so it is development evidence only; the demo still defaults to the 96-pixel model. Digital phantoms test arithmetic and scale sensitivity. Real capture accuracy is still unknown.

Validation guides development. A held-out test measures a fixed decision once. External evaluation needs a separate cohort with overlap checks. None of these results establishes clinical validation.

## What a teammate can reproduce

1. Clone the relevant branch and follow the [quick start](../README.md#quick-start) for a preview without weights. Use synthetic fixtures. The repository provides source, test code and reports.
2. A **checkpoint** stores learned parameters. Obtain an authorized copy from the project custodian and compare its SHA-256 with the relevant protocol before loading it. Use the [skin](skin-research.md), [eyelid](ANEMIA_PHASE3C.md) or [wound](WOUND_RESEARCH.md) instructions. Keep model files and keys outside Git. The public code does not include these three trained checkpoints.
3. A **dataset** supplies images and reference labels or masks. To reproduce development work, follow the source, permission, manifest and split instructions in those protocols. Keep original assignments, use fresh private output directories and record the environment. For the consumed skin evaluation use saved reports. Keep reserved cohorts out of development and calibration.
