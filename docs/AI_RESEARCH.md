# AI Research

## Purpose

This document summarizes the AI research components in the repository and the boundaries between research experiments and the application.

## Research scope in this repository

The AI server and training code include experiments related to:
- Skin condition screening research
- Anaemia-related image research
- Wound image/segmentation research
- Supporting OCR/capture guidance utilities

The application-facing scan flow is intentionally conservative: results are returned as inconclusive/research-preview outputs and do **not** represent clinical diagnoses.

## Important distinction: proposal skin classes vs SCIN experiment

- The project proposal/planning scope for skin screening is a **five-class** problem. See the [completed image-level test](skin-internal-results.md) and [development leakage audit](skin-research.md). The December tracker is a historical snapshot.
- The SCIN-related research work in this repository is a **different research formulation**: a **40-label weighted-differential** (multi-label) experiment.

These are not the same task and their metrics are not interchangeable.

## Metrics (reporting rules)

- For SCIN multi-label experiments, use **Average Precision (AP)** per label and **macro mAP** (mean AP).
- **Average Precision is not classification accuracy.**
- Do not report SCIN weighted-differential mAP as "five-class accuracy".
- Do not present ML-4 as a production or clinical-accuracy result.

## Governance flags

Research model/reporting must preserve governance flags:

- `clinical_approved=false`
- `legal_approved=false`
- `privacy_approved=false`
- `training_authorized=false`

These flags indicate the work is research-only and not approved for clinical or legal deployment.

## Data and artifact handling

- Do not commit raw datasets, restricted manifests, patient/case identifiers, or private dataset paths.
- Do not commit model checkpoints/weights.
- Keep local experiment outputs outside version control when they contain sensitive or large artifacts.
- Use redacted/synthetic examples for documentation.

## Model status in the app

The AI server exposes model/status endpoints, and the backend uses internal AI endpoints for normalization/preview. The current product policy keeps clinical inference disabled and returns safe/inconclusive results.

## Related files

- `ai-server/training/` — training scripts and research utilities
- `ai-server/evaluation/` — evaluation utilities
- `ai-server/services/skin_inference.py` — research inference service
- `docs/IMPLEMENTATION_STATUS.md` — implementation/research status notes
- `docs/MODEL_CARD_TEMPLATE.md` — model reporting template
- [Model and verification tracker (31 December 2026)](research/MEDISCAN_MODEL_TRACKER_2026-12-30.md) — five-class skin validation baselines, safe-evaluator readiness, and workstream status
