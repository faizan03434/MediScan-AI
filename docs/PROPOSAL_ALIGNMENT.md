# Proposal Alignment and Evidence

This document maps the original project proposal to what the integrated repository actually contains. It records evidence and limits; it does not claim clinical validation.

Status vocabulary used in the table:

- **Implemented** — the proposal item is present in code and covered by recorded, reproducible checks.
- **Partially implemented** — part of the item is present, but a required piece is missing or unverified.
- **Not established** — the item has related work, but its required evidence is missing.
- **Not implemented** — no related work exists in the integrated code.
- **Not tested** — the item has no recorded measurement.

## Model evidence matrix

| Module / task | Proposal target | Measured result | Partition / population | Status | Remaining evidence needed |
| --- | --- | --- | --- | --- | --- |
| [Skin classification](skin-internal-results.md) | ≥85% accuracy, ≥0.80 macro F1, ≥0.85 melanoma recall | Accuracy / macro F1 / misses out of 462 melanoma images<br>MobileNetV3-Large 97.11% / 96.60% / 2<br>ResNet-50 97.08% / 96.43% / 0<br>EfficientNet-B3 96.55% / 95.43% / 1 | Same 2,668 images in one internal image-level held-out test | Point targets met on this partition. Patient and lesion independence unknown | Verified group IDs and a new cohort across devices and sites |
| [Conjunctiva segmentation](ANEMIA_PHASE3C.md) | Locate inner eyelid for screening | Mean Dice 0.8205, IoU 0.7024 | 38 Peruvian validation images, 23 provider groups | Development only | Independent capture and mask evaluation |
| [Hb estimation and binary screening](ANEMIA_PHASE3C.md#paired-roi-to-hb-development-replay) | ≥85% accuracy and ≥85% sensitivity for binary screening | Automatic-region Hb MAE in g/dL<br>India-trained 3.8251, Italy-trained 1.0690 | Same 37 accepted images, 22 groups. None below 10 g/dL | Exploratory regression. Binary accuracy and sensitivity unknown | Linked lab results across the intended Hb range and prespecified screening criteria |
| [Wound masks](WOUND_RESEARCH.md) | Segment the wound | Mean Dice / IoU<br>96 px 0.6320 / 0.5030<br>256 px 0.7536 / 0.6465 | Same 109 original-size validation masks | 96 px demo baseline. 256 px development candidate only | Grouped evaluation including small wounds |
| [Wound stage and area](WOUND_RESEARCH.md) | ≥80% stage accuracy and area by 2.5 cm reference coin | Stage accuracy unavailable. `area_cm2=null`, `status=uncalibrated` | No qualified stage cohort. Digital calibration fixtures only | No validated measurement or stage output | Adjudicated stages, known scale and physical reference areas |
| [Scan latency](skin-internal-results.md) | ≤5 seconds per scan | Offline batch timing only | CPU evaluation loop | End-to-end target unverified | Timed device-to-result scans on representative devices and networks |
| [Clinical validation](CLINICAL_VALIDATION_PLAN.md) | Evidence for intended use | No confirmatory study established | All modules | Clinical inference disabled | Clinical partners, approvals and independent cohorts |

Accuracy counts correct labels. Macro F1 gives each class equal weight when balancing false positives and misses. Dice and IoU compare predicted pixels with manual masks. Hb mean absolute error (MAE) measures average distance from linked haemoglobin. Two colour models applied to the same 37 images yield 74 comparisons, with one of the original 38 images rejected.

## Alignment table

| Proposal item | Status | What exists and limits |
| --- | --- | --- |
| Five-class skin classification (Melanoma, BCC, BKL, NV, Eczema) | Partially implemented | MobileNetV3-Large was selected on validation macro F1 before the [internal image-level held-out test](skin-internal-results.md). The opt-in synthetic demo is separate from ordinary scans. |
| Binary anaemia screening from lower-eyelid pallor | Not established | [Conjunctiva masks and exploratory Hb estimates](ANEMIA_PHASE3C.md) do not establish binary screening performance. |
| Wound healing-stage classification (Fresh, Granulating, Infected, Chronic, Healed) | Not established | A dataset readiness audit exists. No evaluated five-stage classifier is provisioned. The API returns `stage=null` and `stage_status=unavailable`. |
| Wound segmentation with OpenCV measurement and 2.5 cm reference coin calibration, physical area in cm² | Partially implemented | Binary segmentation and offline planar calibration tooling exist, but no verified physical area in cm² (`area_cm2` stays null) and no reference-coin calibration was established. |
| EfficientNet-B3 principal classifier for skin and wound | Partially implemented | B3 was an offline skin comparison, including on the fixed test panel. Ordinary scans do not invoke a B3 skin or wound-stage classifier. |
| EfficientNet-B4 for anaemia | Partially implemented | [Frozen B4 research](ANEMIA_PHASE2.md) and [embedding comparisons](ANEMIA_PHASE3C.md) exist. There is no validated binary B4 screening path. |
| MobileNetV3-Large and ResNet-50 baselines for skin | Implemented | Both have [development validation](skin-research.md) and [held-out test results](skin-internal-results.md). |
| YOLOv8n region-of-interest detection | Not established | Generic person framing is separate from a trained lesion or eyelid detector. Ordinary scans and the fixed skin panel use no YOLOv8n region crop. |
| YOLOv8-Seg for masks | Not established | The evaluated eyelid and wound segmenters use U-Net architectures. |
| ONNX export of the trained models | Partially implemented | `training/export_onnx.py` is present for a set of models; no proposal model export or verification is recorded. |
| GPT-4o recommendations | Partially implemented | The recommendation service exists but is disabled by default and has no production scan caller. |
| Datasets and 70/15/15 split (HAM10000 split by lesion) | Partially implemented | The [five-class split](skin-research.md) was approximately 70/15/15 by image (12,454 training, 2,668 validation, 2,668 test). It was not a lesion-grouped HAM10000 split. |
| Latency ≤5 seconds per scan | Not established | Offline CPU batch timing excludes parts of the device-to-result workflow. |
| Deployment via FastAPI behind the .NET 9 gateway and the mobile app, with consent, audit and fail-closed clinical policy | Partially implemented | The multi-surface prototype with auth, RBAC, doctor-patient consent, audit and the fail-closed clinical policy gate is implemented; no production deployment is recorded. |

## Plain-English contribution summary

In plain English, the team built a working multi-surface prototype: a mobile app, a web admin, a .NET API gateway, a FastAPI AI service, SQLite/PostgreSQL persistence, authentication with role checks, doctor-patient consent, audit trails, and a fail-closed clinical policy that keeps every ordinary scan at a fixed inconclusive research preview. Alongside that, separate offline research recorded image-level skin classification results, conjunctiva segmentation with paired haemoglobin regression for anaemia, and binary wound segmentation at 96 and 256 pixels.

The image-level skin scores meet the numerical classification targets on this partition. Screening benefit, calibrated physical area and representative end-to-end latency remain unverified. See the [clinical validation plan](CLINICAL_VALIDATION_PLAN.md).

## References

- [Module evidence](MODULE_EVIDENCE.md)
- [Skin research](skin-research.md)
- [Skin internal results](skin-internal-results.md)
- [Anaemia Phase 3C](ANEMIA_PHASE3C.md)
- [Wound research](WOUND_RESEARCH.md)
- [Architecture](ARCHITECTURE.md)
- [Security and privacy](SECURITY_AND_PRIVACY.md)
