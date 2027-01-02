# Wound segmentation research

This branch supports an opt-in synthetic demonstration of **binary segmentation**. The normal Expo and gateway scan still returns an inconclusive preview. The research endpoint never reports a stage, cm², confidence, treatment or follow-up recommendation. Its pixel count covers all predicted foreground components, including possible false positives. A nonempty mask is no evidence that an upload contains a wound.

## Data and scope

Proposal pp. 8–9 describe a 2.5 cm reference coin, segmentation, an EfficientNet-B3 classifier for Fresh, Granulating, Infected, Chronic and Healed, and physical-area MAE against measured wounds. The area experiment below uses synthetic targets only. Do not place objects near a wound or use clinical images in this demonstration.

The [CO2Wounds-V2 mirror](https://www.kaggle.com/datasets/orvile/leprosy-chronic-wound-images-co2wounds-v2) matches the [project intake digest](MEDICAL_DATA_INTAKE.md). Credit Karen Sanchez, Carlos Hinojosa, Claudia V. Correa et al., [CO2Wounds-V2, Mendeley Data v2](https://doi.org/10.17632/s2w7rjwz49.2), 2024. The v2 listing states CC BY-NC 3.0, while the [authors' repository](https://github.com/simatec-uis/CO2Wounds-V2) states CC BY-NC-ND. Keep use private and noncommercial. Do not redistribute images, derivatives or weights pending resolution.

The archive has 764 canonical photographs. Development checks covered 485 train and 122 validation photos, their provider copies, 607 aligned binary masks (values 0 and 1), and COCO image IDs, dimensions and 971 regions in one category. The release describes repeated acquisitions. The annotation schema does not supply validated subject or visit groups. No physical scale, clinician-reviewed five-stage taxonomy or reference areas were established. The proposal's separate Kaggle stage reference could not be verified. Require documented class definitions and adjudication of overlapping labels, patient/visit IDs, grouped splits and an independent evaluation cohort before training a stage model. The legacy folder script is exploratory only.

The 157 provider test photos have no masks. The ZIP's whole-file hash checks the compressed distribution. The runner checks member names and ZIP size/CRC metadata for possible overlap without extracting, decoding or evaluating test images. This cannot exclude re-encoded test duplicates.

The runner preserves provider assignments. It rejects whole cross-partition RGB groups (19 images) and same-partition groups with contradictory masks (30 images). Two cross-partition near-match pairs (four images) were quarantined using 63 non-DC low-frequency DCT bits, Hamming distance at most four. Similarity is a review flag. It does not establish identity. The remaining 445 training and 109 validation examples are image-level development evidence. Do not pool these with the historical 439/109 cohort. Membership has not been matched and this development-only audit did not repeat historical test-pixel checks.

## Stage classification readiness

The console shows counts and readiness flags only. Keep the optional detailed JSON private because it can contain filenames and annotation notes. Patient and visit identifiers are used in memory for separation checks. Extra malformed manifest rows block readiness even when all required images have a match.

No five-stage wound-healing classifier was trained or enabled. The API keeps `stage=null`, `stage_status=unavailable` and `area_cm2=null`. The archive's `annotations/annotations.json` contains 607 images and 971 binary regions in one category (`wound`); its description confirms treatment photos from leprosy patients but supplies no stage labels, patient/visit identifiers or physical scale. The single `imgs/` folder has 764 canonical photos and `masks/` has 607 binary masks.

The `syedaadnanali99/wound-healing-stages` reference in the legacy folder script is not publicly reachable: metadata and file listings returned HTTP 403, the public page returned 404 and the owner currently has no public datasets. Its availability, licence, label provenance and patient grouping therefore remain unverified. Public alternatives inspected through Kaggle metadata also do not match the proposed five-stage taxonomy: `sinemgokoz/pressure-ulcers-stages` has six pressure-ulcer categories (Stages I–IV, Unstageable, SDTI); `ibrahimfateen/wound-classification` has an unknown licence and no description; `abdulazizalghaili/postoperative-wound-infection` describes infection-status filenames and inconsistent subclass polygons; and `archanarajanr/chronic-wound-datset` has no description and GPL-2.0 metadata. `katjalwenstein/woundhealing` and `lesves/annotated-wound-healing-assay-segmentations` are in-vitro scratch-assay microscopy, not clinical healing stages; keep them excluded from phone-camera training. None was downloaded for training, and a focused local asset search found no stage-labelled wound dataset or manifest.

`wound_research.stage_readiness` audits a local candidate directory and optional manifest without training or enabling inference:

```sh
python -m wound_research.stage_readiness "$DATASET" --manifest "$MANIFEST" --output "$NEW_REPORT"
```

A manifest must declare `label_provenance`, all five `stage_definitions`, `patient_identity_verified: true` and rows containing `image_path`, `stage`, `split`, `patient_id` and `visit_id`. The audit reports exact-image duplicates by decoded RGB size and pixels, cross-class and cross-split duplicates, missing classes by split, manifest/folder mismatches, invalid or missing paths, and patient/visit crossings of splits. It treats the manifest as authoritative and never falls back to folder names for missing or invalid rows. `Healing` is not an alias for `Healed`: both folder and manifest uses are rejected with a `healing_is_not_healed` blocker. Exit is fail-closed: any blocker sets `training_ready=false`, and `clinical_ready` and `stage_inference_enabled` stay false even when synthetic metadata passes. A passing declarative audit is not clinical validation or licence clearance. No qualified five-stage dataset with patient/visit groups and adjudicated labels has been established locally.

### Standalone Kaggle bundle reproducibility

From `ai-server`, the 256-pixel development kernel can be regenerated from this branch without datasets, weights or credentials:

```sh
python -m wound_research.phase2 "$ARCHIVE" "$BASE/manifest.json" "$NEW_KERNEL" --bundle "$JOB"
```

With archive SHA-256 `c64a2c198203e173d69213c1de13a857090578b69740f02246117ff56e441ccd` and manifest SHA-256 `8e4624b0fe64cc615f3c0e0ce21620b2d629893df87fb209d7513eb4dbd8f856`, regeneration on 2 January 2027 produced `train.py` byte-identical to `phase2-01/kernel/train.py` (SHA-256 `748760e355ad26cf0e23382eac5093c39373519d5af86ff22539062619422fc5`) and `kernel-metadata.json` byte-identical as well (SHA-256 `ba6d848551070813cdc3c83c880700b03d6672a026210c9e2b07fe7639f40bd0`). The embedded selector contains 554 keys and development content digest `70813738e1c877050cb5d12885a3a293e6060ce9b1a9891a5cde43e8109122dd`. The generated metadata remains private, GPU-enabled and reads only the public CO2Wounds-V2 mirror. Regeneration on Windows writes CRLF line endings in the generated file, while Kaggle executed its LF-normalized copy; the queued run recorded that LF source digest (`f0c7c43cabd2836e3db84b452e27e688f27c6b53fcbda72f842c99d649cc6c24`) in `plan.json`, and replay verifies the normalized digest.

## Development experiment

The [historical comparison](TRAINING_UPDATE_2026_10_25.md) reports original-mask Dice/IoU of 0.66664/0.54485 for the earlier 96-pixel checkpoint and 0.69830/0.57752 for its 128-pixel warm start. These are historical figures. Those weights were unavailable in this checkout.

Run from `ai-server` in the project Python 3.11 environment. Set `ARCHIVE` to the original private ZIP, `RUN` and `REPLAY` to distinct new private directories, and `PIN` to the separately recorded SHA-256 of the selected weights.

```bash
python -m wound_research.experiment "$ARCHIVE" "$RUN"
python -m wound_research.experiment "$ARCHIVE" "$REPLAY" --checkpoint "$RUN/best.pt" --pin "$PIN"
python -m pytest -q tests/test_wound_research.py tests/test_wound_unet.py tests/test_wound_annotations.py tests/test_preview.py
```

The archive adapter is version-specific. Seed 42, two CPU threads, deterministic PyTorch operations, fresh WoundUNet, 96×96 bicubic RGB divided by 255, nearest binary labels, paired horizontal flips, batch 16, AdamW at 0.0005 with weight decay 0.001, BCE plus batch soft Dice. Up to 24 epochs with patience seven. Select the earliest maximum mean validation Dice at 96 pixels and threshold 0.5. This reuses development data. At native resolution bilinearly resize logits with align_corners false before sigmoid and thresholding. Average overlap per image. Empty predictions score zero precision against nonempty truth. Relative pixel error is the mean absolute difference in foreground counts divided by each reference count. It is dimensionless.

Keep the plan, manifest, history, selection, checkpoint, metrics, per-image results, checksums and private lowest/median/highest overlays together. On overlays red marks prediction, green marks reference and yellow marks overlap. Replay checks the pinned weights, contract and development manifest. Numerical identity across platforms is not guaranteed.

### Local development run, 2 January 2027

Training ran 24 epochs on an Intel Core i7-1355U in 592 seconds with Python 3.11.9, PyTorch 2.4.1 CPU, NumPy 1.26.4 and Pillow 11.0.0. Epoch 24 was selected by resized validation Dice 0.63221 (IoU 0.50311). No external checkpoint or warm start was used.

| Original-resolution validation | Value |
| --- | ---: |
| Images | 109 |
| Mean Dice / IoU | 0.63205 / 0.50304 |
| Median Dice / IoU | 0.70588 / 0.54545 |
| Mean precision / recall | 0.59252 / 0.76962 |
| Median precision / recall | 0.63925 / 0.86913 |
| Empty / zero-overlap predictions | 0 / 2 |
| Images with Dice below 0.5 | 27 |
| Median / mean absolute relative pixel-area error | 33.86% / 103.57% |
| Images with absolute relative pixel-area error above 100% | 24 |

The separate CPU replay reproduced the manifest, per-image validation results, aggregate metrics and three overlays byte-for-byte. This is a same-environment reproducibility check. The following descriptive breakdown uses the original binary reference mask's foreground count divided by total image pixels. It was calculated after selection and does not change the training protocol.

| Reference coverage | Images | Mean Dice | Median absolute relative pixel-area error | Error above 100% | Zero overlap |
| --- | ---: | ---: | ---: | ---: | ---: |
| Below 1% | 10 | 0.2261 | 227.25% | 7 | 2 |
| 1% to below 5% | 37 | 0.5293 | 61.99% | 14 | 0 |
| At least 5% | 62 | 0.7589 | 22.01% | 3 | 0 |

The largest errors concentrate in images with small foreground regions. Relative error also magnifies a fixed pixel discrepancy when the denominator is small. These bins require reference masks and cannot serve as automatic capture thresholds. A nonempty prediction can miss the reference entirely. The observed area errors rule out treating a simple scale conversion as evidence of reliable physical measurement. No physical MAE or stage accuracy was measured. No shared RGB or perceptual hashes remained across development splits. One perceptual hash repeats inside training. Split membership, model initialization and training time differ from the historical study.

- Archive SHA-256 `c64a2c198203e173d69213c1de13a857090578b69740f02246117ff56e441ccd`
- Development manifest SHA-256 `8e4624b0fe64cc615f3c0e0ce21620b2d629893df87fb209d7513eb4dbd8f856`
- Selected checkpoint SHA-256 `96a7227786b854b335e2b46c5c0ccb5b2ac4b53342218cb7aa0e7d2408b6b67a`

## Paired 256-pixel development experiment

The small-wound group was identified after inspecting the baseline. This is a development comparison with repeated validation selection. Cross-partition exact RGB groups were excluded *before* checking for contradictory labels within one partition. The near-match filter used validation image similarity. Validation masks were checked for integrity and within-validation conflicts. No validation mask size or model outcome selected individual training examples. Filtering with access to both image pools and uncertain patient overlap preclude an independent evaluation claim.

Local CPU smoke verified all 554 pairs and one optimizer step on two training examples. A smoke run supplies no validation score.

The fixed candidate uses ImageNet MobileNetV3-Small through block 11 with four skip connections (strides 2, 4, 8 and 16), GroupNorm and SiLU decoder blocks, and a binary logit output. Fine-tune the encoder at 0.0001 and train the decoder at 0.001 with AdamW, decay 0.001, batch 16, FP32 and seed 42. Use RGB bicubic 256-square inputs with ImageNet normalization, nearest binary targets and paired horizontal flips with probability 0.5 during training. BCE plus **per-image** soft Dice gives small foregrounds their own overlap term. Select the earliest maximum mean resized validation Dice over at most 24 epochs, patience seven. Encoder, initialization, optimization, loss and resolution all change together. GPU and CPU results can vary.

Use fresh private output directories. From `ai-server` set `BASE` to the original fit directory, `ARCHIVE` to the CO2Wounds-V2 ZIP and `JOB` to a new private Kaggle identifier. The original manifest SHA-256 is `8e4624b0fe64cc615f3c0e0ce21620b2d629893df87fb209d7513eb4dbd8f856`. Keep its exact bytes. The local smoke command expects the [official initialization](https://download.pytorch.org/models/mobilenet_v3_small-047dcff4.pth) in the Torch Hub checkpoints cache. Both paths check its SHA-256 before weights-only loading.

```sh
python -m wound_research.phase2 "$ARCHIVE" "$BASE/manifest.json" "$SMOKE" --smoke
python -m wound_research.phase2 "$ARCHIVE" "$BASE/manifest.json" "$KERNEL" --bundle "$JOB"
kaggle kernels push -p "$KERNEL" --accelerator NvidiaTeslaT4 -t 2700
kaggle kernels status "$JOB"
kaggle kernels output "$JOB" -p "$DOWNLOAD"
python -m wound_research.compare "$ARCHIVE" "$BASE" "$DOWNLOAD/fit" "$KERNEL/train.py" "$REPLAY" --pin "$PIN"
```

The bundle contains code, private kernel metadata, hashed stem selectors and a single digest of ordered development file hashes. The worker mounts the public mirror directly and requires CUDA. It reads only selected pairs and checks content before the first update. Internet access fetches the pinned encoder. Use `--fit` instead of `--smoke` for local training and use the local source file as the replay script. Obtain `PIN` from the trusted run record, verify the downloaded bytes and retain the script alongside the checkpoint. The paired comparison requires the archived baseline artifact hashes. It verifies history, selection, source and checkpoint, replays original dimensions with bilinear logits at threshold 0.5 and saves per-image results, private overlays and summary checksums. Groups use the original reference foreground fraction. Precision is zero for an empty prediction.

### Verified development replay, 2 January 2027

The queued private kernel `muhammadbilal561/mediscan-wound-dev-256-0102` completed on a Tesla T4 (Python 3.13.16, PyTorch 2.11.0+cu130, torchvision 0.26.0+cu130, NumPy 2.1.3, Pillow 13.0.0). It trained 23 epochs and early-stopped with selected epoch 16 (resized validation Dice 0.75346). The downloaded checkpoint SHA-256 `2d1e31b101fc174be4cc4b0fcf77da0443d767fe337b2ac9be98dc2aebacfdf7` matched the selected pin, passed weights-only loading and the contract and manifest checks, and replayed locally on CPU with PyTorch 2.4.1. The table compares this candidate with the 96-pixel baseline on the same 109 original-size validation masks. These are development-validation figures only; no test set was evaluated and patient independence is unverified.

| Validation metric | 96-pixel baseline | 256-pixel candidate |
| --- | ---: | ---: |
| Images | 109 | 109 |
| Mean Dice | 0.63205 | 0.75357 |
| Mean IoU | 0.50304 | 0.64646 |
| Mean precision | 0.59252 | 0.76593 |
| Mean recall | 0.76962 | 0.79179 |
| Empty predictions | 0 | 1 |
| Zero-overlap masks | 2 | 3 |
| Mean relative pixel-area error | 103.57% | 44.07% |

| Reference coverage | Images | Baseline Dice / IoU | Candidate Dice / IoU | Candidate precision / recall | Zero overlap (baseline / candidate) | Candidate empty |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Below 1% | 10 | 0.2261 / 0.1461 | 0.4378 / 0.3221 | 0.3897 / 0.6503 | 2 / 1 | 0 |
| 1% to below 5% | 37 | 0.5293 / 0.3864 | 0.7212 / 0.6042 | 0.7357 / 0.7712 | 0 / 1 | 1 |
| At least 5% | 62 | 0.7589 / 0.6302 | 0.8238 / 0.7240 | 0.8447 / 0.8269 | 0 / 1 | 0 |

Encoder architecture, initialization, optimization, loss and resolution all changed together; this paired development comparison does not isolate the effect of resolution. The candidate has more empty or zero-overlap predictions than the baseline (three zero-overlap masks, one of them empty, versus none empty and two zero-overlap), so higher aggregate overlap does not remove small-wound failures. The verified checkpoint is not included in Git and is not the default demo model. Selected checkpoint SHA-256: `2d1e31b101fc174be4cc4b0fcf77da0443d767fe337b2ac9be98dc2aebacfdf7`.

The 256-pixel candidate checkpoint and replay outputs remain private. The default demo instructions below use the separately trained 96-pixel model.

## Offline planar calibration

From `ai-server`, run `python -m wound_research.calibrate fixture.png mask.png` with a controlled image and an aligned binary PNG in the EXIF-normalized frame. It returns pixel count and frame and mask hashes. For a verified same-plane synthetic reference, create private JSON with those `rgb_sha256` and `mask_sha256` values, `center_x`, `center_y`, `diameter_x_px`, `diameter_y_px`, `diameter`, `unit` (`mm` or `cm`) and `same_plane_verified` (Boolean). Pass this file with `--reference`. The operator must confirm scale and registration independently. Do not estimate diameter from camera distance.

Only an interior nonempty mask with a registered, separate reference can yield a measurement. The reference must be inside the frame, 0.5–5 cm wide, at least 32 pixels across, with no more than 5% axis discrepancy and visible edge contrast in at least 80% of 72 radial checks. These are engineering guards. A circle-like boundary cannot verify denomination or planarity. Projected area equals pixel count divided by squared pixels per centimetre. A diameter error affects the scale quadratically. Perspective, curvature, segmentation error and lens distortion remain unquantified. Missing or rejected references leave `area_cm2` null and `status` uncalibrated. Malformed files fail closed.

Run `python -m wound_research.phantom` for a digital sensitivity check. A 25 mm reference and three ideal ellipse masks (axes 0.5 x 0.5, 1.5 x 0.9 and 3 x 2 cm) were rasterized at 16, 32 and 64 pixels/cm. Against analytic areas, mean absolute error over nine targets was 0.00238 cm² (mean absolute percentage error 0.273%). Increasing the annotated diameter by one pixel passed the edge checks but raised MAE to 0.05586 cm² (2.815%). This isolates rasterization and scale sensitivity. It does not validate the predicted mask or a physical camera workflow.

## Restricted synthetic demo

Provision the private checkpoint on the internal FastAPI host with `AI_WOUND_CHECKPOINT_PATH`, independently verified `AI_WOUND_CHECKPOINT_SHA256`, `AI_ENVIRONMENT=development` and a generated strong `AI_API_KEY` matching the gateway's `AiServer__ApiKey`. Start with `python -m uvicorn main:app --host 127.0.0.1 --port 8000`. Internal authenticated `GET /api/v1/research/wound/status` reports segmentation readiness separately. Leave settings unset to disable the model.

The .NET gateway requires Development, `Research__WoundDemo=true`, Admin JWT, `X-Research-Input: synthetic` and a single multipart field `image` at `POST /api/v1/research/wound/segment`. The same path on the private service uses the internal bearer key. The gateway audits `SyntheticWoundDemoRequested` before forwarding. Operator declaration does not establish consent. Synthetic is the default. See [Development model tests](MANUAL_VERIFICATION.md#development-model-tests) for the separate authorized-image switches and declaration. No research image or score enters scan history. Multipart buffers can use temporary disk storage.

The gateway wraps the response in ApiResponse. Data fields are `width`, `height`, `area_px`, `mask_status` (empty, interior or border_contact), `checkpoint_sha256`, `stage=null`, `stage_status=unavailable`, `area_cm2=null`, `status=uncalibrated`, `research_only=true` and `clinical_approved=false`. The mask stays internal. File limit 10 MiB. The model requires 32–4096 pixels per side, at most eight million pixels and aspect ratio at most 5. Missing models and invalid upstream results fail closed.

From the repository root, run `dotnet test backend/MediScan.Tests --filter FullyQualifiedName~WoundResearchTests`. Set `MEDISCAN_AI_PYTHON` to the project interpreter if outside the checkout. Without the model the real-host test expects unavailability. Repeat with `MEDISCAN_WOUND_CHECKPOINT` and `MEDISCAN_WOUND_SHA256` set for the test process to exercise inference.
