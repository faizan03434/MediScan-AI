# Proposal Alignment and Evidence

This document maps the original project proposal to what the integrated repository actually contains. It records evidence and limits; it does not claim clinical validation.

Status vocabulary used in the table:

- **Implemented** — the proposal item is present in code and covered by recorded, reproducible checks.
- **Partially implemented** — part of the item is present, but a required piece is missing or unverified.
- **Not established** — the item has related work, but its required evidence is missing.
- **Not implemented** — no related work exists in the integrated code.
- **Not tested** — the item has no recorded measurement.

## Alignment table

| Proposal item | Status | What exists and limits |
| --- | --- | --- |
| Five-class skin classification (Melanoma, BCC, BKL, NV, Eczema) with explicit benign and inflammatory classes | Partially implemented | The five-class taxonomy is recorded, and offline five-class validation baselines plus a held-out run are recorded (see [skin internal results](skin-internal-results.md) and [module evidence](MODULE_EVIDENCE.md)). The five-class skin demo is isolated from patient scans and disabled unless a verified checkpoint is provisioned. |
| Binary anaemia screening from lower-eyelid conjunctival pallor, target accuracy >= 85% and sensitivity >= 85% | Not established | Conjunctiva segmentation (Dice 0.8205, IoU 0.7024 on 38 development images from 23 provider groups) and paired Hb regression (MAE 3.8251 g/dL India-trained, 1.0690 g/dL Italy-trained on 37 images from 22 groups) are recorded. Binary screening accuracy or sensitivity is not established. |
| Wound healing-stage classification (Fresh, Granulating, Infected, Chronic, Healed), target accuracy >= 80% | Not implemented | No stage classifier exists; the API keeps `stage: null`, `stage_status: "unavailable"`. |
| Wound segmentation with OpenCV measurement and 2.5 cm reference coin calibration, physical area in cm² | Partially implemented | Binary segmentation and offline planar calibration tooling exist, but no verified physical area in cm² (`area_cm2` stays null) and no reference-coin calibration was established. |
| EfficientNet-B3 principal classifier for skin and wound | Partially implemented | EfficientNet-B3 appears in offline validation baselines; it is not wired into the live flow. |
| EfficientNet-B4 for anaemia | Not implemented | No EfficientNet-B4 model or verified run exists in the integrated code. |
| MobileNetV3-Large and ResNet-50 baselines for skin | Implemented | Recorded validation baselines are present (see [skin internal results](skin-internal-results.md)). |
| YOLOv8n region-of-interest detection | Not implemented | No YOLOv8n ROI in the integrated code. |
| YOLOv8-Seg for masks | Not implemented | No YOLOv8-Seg in the integrated code. |
| ONNX export of the trained models | Partially implemented | `training/export_onnx.py` is present for a set of models; no proposal model export or verification is recorded. |
| GPT-4o recommendations | Partially implemented | The recommendation service exists but is disabled by default and has no production scan caller. |
| Datasets and 70/15/15 split (HAM10000 split by lesion) | Partially implemented | Several datasets are processed with recorded provenance and hashes; patient-level splits and the required 70/15/15 split are not established. |
| Latency <= 5 seconds per scan | Not tested | No latency measurement is recorded. |
| Deployment via FastAPI behind the .NET 9 gateway and the mobile app, with consent, audit and fail-closed clinical policy | Partially implemented | The multi-surface prototype with auth, RBAC, doctor-patient consent, audit and the fail-closed clinical policy gate is implemented; no production deployment is recorded. |

## Plain-English contribution summary

In plain English, the team built a working multi-surface prototype: a mobile app, a web admin, a .NET API gateway, a FastAPI AI service, SQLite/PostgreSQL persistence, authentication with role checks, doctor-patient consent, audit trails, and a fail-closed clinical policy that keeps every ordinary scan at a fixed inconclusive research preview. Alongside that, separate offline research recorded image-level skin classification results, conjunctiva segmentation with paired haemoglobin regression for anaemia, and binary wound segmentation at 96 and 256 pixels.

The proposal's clinical targets are not fully met: the five-class skin demo is isolated from patient scans, binary anaemia screening and five-stage wound classification have no established evidence, wound area in cm² is not established, YOLOv8n, YOLOv8-Seg, EfficientNet-B4 and the 5-second latency target are not implemented or not tested. All recorded model numbers are internal research observations with their limits; they do not establish clinical accuracy.

## References

- [Module evidence](MODULE_EVIDENCE.md)
- [Skin research](skin-research.md)
- [Skin internal results](skin-internal-results.md)
- [Anaemia Phase 3C](ANEMIA_PHASE3C.md)
- [Wound research](WOUND_RESEARCH.md)
- [Architecture](ARCHITECTURE.md)
- [Security and privacy](SECURITY_AND_PRIVACY.md)
