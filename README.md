# MediScan AI

**AI-Powered Multi-Disease Health Screening Application**

Artificial Intelligence Lab Final Project (Semester 4), Session 2025–2028.

> [!CAUTION]
> This repository is a research preview, not a medical device. MediScan AI has no clinical, legal, or privacy approval. Clinical inference is disabled: ordinary scans return a fixed inconclusive research preview.

| | |
| --- | --- |
| **Project** | MediScan AI — AI-Powered Multi-Disease Health Screening Application |
| **Course** | Artificial Intelligence Lab Final Project |
| **Department** | Department of Computer Science, University of Engineering and Technology |
| **Supervisor** | Miss Nimra Akram |
| **Team** | Muhammad Faizan, Muhammad Bilal, Waqar Musa Loon, Bisma Shahid |

## What the application contains

A multi-surface prototype: an Expo/React Native mobile app, a React/Vite web admin, a .NET 9 API gateway, a FastAPI AI service, SQLite (default) or PostgreSQL, local file storage, and optional Azure Blob. The gateway controls access, consent and the result a user can receive. The gateway applies [ClinicalScanPolicy](backend/MediScan.Core/Services/ClinicalScanPolicy.cs) to ordinary scans. All ordinary scan results are the fixed inconclusive research preview; no confidence value, diagnosis, urgency score or next-scan guidance is surfaced.

A scan is treated as a photo record and research preview. The mobile app sends the image to the authenticated .NET gateway. The gateway validates the request, sanitises the image, calls the internal FastAPI normalization and preview endpoints, applies the clinical policy gate, and stores the safe result with an audit trail.

[Test a model in the existing app](docs/MANUAL_VERIFICATION.md#development-model-tests). A Development Admin can select a synthetic image or, with separate permission and configuration, a de-identified research image. Review it before upload. The app shows experimental skin scores, conjunctiva mask coverage or wound pixels without creating a patient scan. A successful upload checks the software. Accuracy requires a labelled evaluation cohort.

Research endpoints are opt-in and separate from patient scans. The FastAPI service is internal and API-key protected; in Docker Compose it is published only on host loopback. The optional GPT-4o recommendation layer is disabled by default and has no production scan caller.

## The three proposal modules

The proposal targets five-class skin classification (Melanoma, BCC, BKL, NV, Eczema) with explicit benign and inflammatory classes, binary anaemia screening from lower-eyelid pallor, and five-stage wound healing classification with coin-calibrated area. Proposal targets: skin accuracy >= 85% and macro-F1 >= 0.80 (melanoma recall >= 0.85), anaemia accuracy >= 85% and sensitivity >= 85%, wound stage accuracy >= 80%, and latency <= 5 seconds per scan. See the [model evidence matrix](docs/PROPOSAL_ALIGNMENT.md#model-evidence-matrix) for the populations and evidence gaps.

### Skin

On the [internal image-level held-out test](docs/skin-internal-results.md), MobileNetV3-Large matched 2,591 of 2,668 folder labels (97.11% accuracy, 96.60% macro F1). It missed 2 of 462 melanoma-labelled images. **97.11% measures agreement on that partition.** Real-world clinical accuracy and the independence of test patients and lesions remain unknown.

The separate [development audit](docs/skin-research.md) found that original image dimensions alone predicted 2,272 of 2,668 **validation** labels (85.16%). Development training and validation shared 236 matched lesion IDs. Resizing can leave source, background and acquisition cues intact. These findings raise serious concerns about shortcuts and generalization. They do not establish that the CNN used those cues, that test lesions overlapped or that the score was miscalculated.

The proposed EfficientNet-B3 principal classifier and YOLOv8n region crop are absent from ordinary scans. The optional MobileNet demo is separate.

### Anaemia

Conjunctiva segmentation (38 development images from 23 provider groups): mean Dice 0.8205, IoU 0.7024. Paired ROI-to-Hb mean absolute error: 3.8251 g/dL for the India-trained model and 1.0690 g/dL for the Italy-trained model, on 37 images from 22 groups. Binary anaemia screening accuracy or sensitivity is not established.

### Wound

The 96-pixel U-Net on 109 development-validation masks: mean Dice 0.6320, IoU 0.5030. The verified 256-pixel candidate, on the same masks: Dice 0.7536, IoU 0.6465; it is development-validation only. The runtime demo remains the 96-pixel model. Five-stage classification and coin-calibrated area are not available: wound research results keep stage null, stage_status unavailable and area_cm2 null.

Dice and IoU are segmentation overlap measures, not classification accuracy.

## Quick start

Prerequisites: .NET SDK 9+, Node.js 20+ (CI uses Node 22), Python 3.11 for the AI server, and Docker Desktop optional.

```bash
git clone https://github.com/faizan03434/MediScan-AI.git
cd MediScan-AI
docker compose up -d --build
```

API: http://localhost:5000. Internal AI server: http://127.0.0.1:8000 (loopback only). PostgreSQL: localhost:5432.

Run the mobile client from the repository root with `cd apps/mobile`, `npm ci`, then `npm start`.

## Documentation

| Guide | Contents |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | Components, interfaces, scan data flow, local topology |
| [Development guide](docs/DEVELOPMENT.md) | Per-component setup, checks, environment configuration |
| [Local setup](docs/LOCAL_SETUP.md) | Detailed local/Codespaces setup |
| [Integration history](docs/INTEGRATION_HISTORY.md) | PR heads, integration merges and complete incoming commit log |
| [Clinical validation plan](docs/CLINICAL_VALIDATION_PLAN.md) | Clinical partners, cohort requirements and evaluation design |
| [Module evidence](docs/MODULE_EVIDENCE.md) | What the three models measure, evidence limits, reproducibility |
| [Skin research](docs/skin-research.md) | Skin experiments, caveats and licence notes |
| [Skin internal results](docs/skin-internal-results.md) | Skin evaluation numbers |
| [Anaemia Phase 3C](docs/ANEMIA_PHASE3C.md) | Conjunctiva segmentation and paired Hb study |
| [Anaemia research](docs/ANEMIA_RESEARCH.md) | Anaemia regression study |
| [Wound research](docs/WOUND_RESEARCH.md) | Wound segmentation protocol, replay and demo |
| [Manual verification](docs/MANUAL_VERIFICATION.md) | Three verification levels and check commands |
| [Proposal alignment](docs/PROPOSAL_ALIGNMENT.md) | Proposal items and implementation status |
| [Security and privacy](docs/SECURITY_AND_PRIVACY.md) | Implemented controls, limitations |
| [AI research](docs/AI_RESEARCH.md) | Research scope, metric rules, governance flags |
| [Anaemia Phase 2](docs/ANEMIA_PHASE2.md) | Cross-site conjunctiva colour and Hb experiments |
| [Implementation status](docs/IMPLEMENTATION_STATUS.md) | Tracked engineering and research checkpoints |
| [Model card template](docs/MODEL_CARD_TEMPLATE.md) | Research model reporting and governance fields |
| [Deployment notes](docs/DEPLOYMENT.md) | Compose topology and cautions |

## Status, limitations, and remaining work

- Measured results are internal research observations, not product accuracy or clinical accuracy.
- Remaining work: independent skin lesion evaluation, patient-level and clinical validation for skin and anaemia, five-stage wound classification, coin calibration for cm² area, source licence resolution and external validation cohorts.
- Datasets, checkpoints and private artifacts are intentionally not committed; see the module evidence guide for the authorized provisioning process.
- Live SMTP, Google OAuth, cloud storage, and physical-device acceptance still require configuration and manual verification.

## Security, privacy, and responsible use

- The gateway accepts only fixed inconclusive text, zero confidence, no follow-up timing, known preview advice and flat, typed preview metadata for the selected module. Unexpected advice, duplicate keys, nested values and clinical claims trigger the safe fallback.
- All preview modules return a fixed inconclusive research result with no confidence value, diagnosis, urgency score or next-scan guidance.
- Governance flags stay false: clinical_approved=false, legal_approved=false, privacy_approved=false, training_authorized=false; model cards add commercial_release_allowed=false.
- Access controls: mobile uses JWT bearer tokens with refresh rotation; web admin uses HttpOnly cookies with CSRF validation; the backend enforces role checks and doctor-patient consent.
- This project is not certified for HIPAA, GDPR, clinical use or any regulatory regime.

## Team and academic context

Listed in the table at the top. This repository records academic project work and does not imply clinical endorsement, regulatory approval, or institutional certification.

## Manual verification

See [docs/MANUAL_VERIFICATION.md](docs/MANUAL_VERIFICATION.md).
