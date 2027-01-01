# Anaemia Phase 3 — Peruvian conjunctiva qualification and segmentation

**Development-only research.** No Hb estimate, anaemia classification, patient-facing inference or clinical claim. This phase closes the gap between ordinary conjunctiva photographs and the segmented inputs used by earlier Hb research models; it does **not** validate Hb inference from phone photos.

## Source and acquisition

Valles et al. (2026), DOI `10.17632/pvzy2yvk8s.1`, CC BY 4.0. Official archive: `MendeleyData_Conjunctiva_Dataset.zip` (4,322,477,090 bytes, SHA-256 `794ae46c7426bee50d9b3795fcb4988c38199d0cea2a22c5592b55cde84b49c1`). Phase 2 already acquired the metadata and COCO annotations (`phase2-v1/peru-metadata1`), plus a 262,144-byte ZIP tail. Published tables: 195 patients, 404 visits, 432 lossless PNG images, 202 with manual conjunctiva polygons.

The full ZIP is 4.32 GB (10 MB per PNG) and the available transfer to the S3 archive was capped near 0.35 MB/s, so the complete image archive was **not** downloaded. Instead, 44 annotated PNG members (457 MB) were extracted by resumable HTTP Range requests using the Phase 2 ZIP central directory, without downloading duplicate copies. Every acquired file was verified for decoded image, dimensions (`3000x4000`), published SHA-256, patient/visit/Hb mapping, `has_segmentation` flag, COCO image ID/filename, polygon coordinate bounds and bbox bounds. Acquisition artifacts stay in the private experiment root (`phase3-v1/acquisition_manifest.json`, `phase3-v1/quarantine.json`, `phase3-v1/images_raw`) and are excluded from Git.

**Limitation:** the historical inventory included a verified 44-image subset of the 202 annotated images (36 distinct patients; 8 patients contribute two images each), selected deterministically as the first annotated image of the first 36 patients by patient ID plus 8 second annotated images. The reserved test images (7) were never used for training, model selection, threshold tuning or debugging.

### Duplicate/conflict quarantine

One image digest appeared across two visits with conflicting Hb. Both records were quarantined. No visit identifiers or measurements are reproduced here.

## Patient-grouped splits

Seed 42, target fractions 0.65 / 0.20 / 0.15, patient IDs ordered by `SHA-256("42:" + patient_id)`, one patient group assigned per partition first, then greedily to the partition furthest below target. Manifests are written to `phase3-v1/splits/splits.json` with `splits.sha256` and per-partition canonical hashes. No patient, duplicate image or conflicting record crosses partitions.

| Partition | Patients | Images |
|---|---:|---:|
| train | 23 | 28 |
| validation | 7 | 9 |
| test (reserved, unused) | 6 | 7 |

Segmentation evaluation is independent of the preserved 28-image original Eyes-Defy-Anemia Hb reserve; that reserve was not accessed.

## Model and training

- Architecture: `unet-mobilenetv3-small-imagenet1k-v1` — compact three-level U-Net decoder on a MobileNetV3-Small ImageNet-1K encoder (pinned weights SHA-256 `047dcff4addef86ea5bc2eff13c9614dc11f47ab1160d0a71a25e7db994f4e1f`), single foreground logit; 4,404,694-byte checkpoint.
- Ground truth: COCO polygons rasterized at original `3000x4000` resolution, checked for foreground fraction 0.001–0.60 and >= 80% largest connected component, then NEAREST-resized to `256x256` alongside BICUBIC image resize (exact alignment enforced).
- Loss: `0.5 * BCEWithLogits + 0.5 * soft Dice`; AdamW lr `5e-4`, weight decay `1e-4`, gradient clip 2.0, ReduceLROnPlateau (factor 0.5, patience 3), batch size 4, max 30 epochs, early stopping patience 8 on validation Dice (+0.002 min delta), fixed threshold 0.5 (no tuning), seed 42.
- Training-only paired spatial augmentation: horizontal/vertical flips, ±10° rotation (BICUBIC image / NEAREST mask), 0.82–1.0 zoom crop.
- Checkpoint: `phase3-v1/run1/best.pt`, SHA-256 `db4c80cb5d1c7f0f0e140d95fbcb134a62ea31996f3008892e9cf4ff27044b47` (best epoch 25 of 30, training elapsed 197.7 s). Loaded only via `weights_only=True` with SHA-256 verification. Checkpoint and encoder weights remain private outside Git.

## Development validation (9 images, 7 patients)

| Metric | Value |
|---|---:|
| Mean Dice | 0.7041 |
| Mean IoU | 0.5521 |
| Mean precision | 0.6390 |
| Mean recall | 0.8157 |
| Empty predictions / failed examples | 0 / 0 |
| CPU latency (mean / median) | 128.6 ms / 111.1 ms |

Private overlays show missed narrow regions and spill onto adjacent eyelid skin. Retain all example images and identifiers in private storage.

Descriptive sensitivity (not used for selection):

| Input resolution | 192 | 256 (trained) | 384 |
|---|---:|---:|---:|
| Mean Dice | 0.6115 | 0.7041 | 0.7549 |

| Simulated capture degradation | half-resolution | JPEG q40 |
|---|---:|---:|
| Mean Dice | 0.6630 | 0.6844 |

Resolution and illumination sensitivity are substantial; these are development observations on 9 validation images, not robustness guarantees.

## ROI extraction interface and integration safety

`anemia_research.conjunctiva_service.ConjunctivaRoiService` loads the pinned checkpoint safely and returns a bounded conjunctiva crop (max 1024 px/side), full-resolution binary mask, bbox, foreground fraction, largest-component fraction, mean probability, input/crop size, simple contrast/edge quality metrics, image/model SHA-256, `research_only=True`, `clinical_approved=False` and a disclaimer. It rejects empty/tiny/fragmented/low-quality regions, malformed or out-of-bounds images with `ConjunctivaRoiError`. `roi_color_features` produces the existing 8-feature colour vector compatible with `anemia_research.models.preprocess` for future comparisons; it emits no Hb value or label.

The internal service exposes `POST /api/v1/research/anemia/conjunctiva-roi` and `GET /api/v1/research/anemia/conjunctiva-roi/status`. Use a strong internal bearer key and both checkpoint settings described in the [README](../README.md). The response contains an image crop and provenance. Treat both as private. Do not forward patient images or store responses in scan history.

## Historical scope

Phase 3 used a small acquisition subset. Its acquisition scripts and private manifests are outside Git. Do not rerun the original acquisition or replace the historical split. See [Phase 3C](ANEMIA_PHASE3C.md) for the expanded study and current commands.

## Remaining limitations

- Only 44 of 202 annotated images (36 of 121 annotated patients) were acquired; the model has not seen the remaining 158 annotated images or the 7 reserved segmentation test images.
- Ordinary smartphone photographs differ in field of view, eyelid retraction, illumination and white balance from both the Peruvian clinical captures and Eyes-Defy-Anemia provider segments. Extracted ROI colour statistics are **not** calibrated to the existing 8-feature colour Hb model or EfficientNet-B4; no Hb accuracy is claimed or measured here.
- Fixed 0.5 threshold and intake quality checks are engineering guards, not clinical quality or diagnostic criteria.
- Dataset labels are provider/clinical visit labels from a pregnant-woman cohort; sex, age, illumination and acquisition-site confounding remain. No external or patient-independent validation has been performed.
