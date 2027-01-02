<div align="center">

# MediScan AI

**Image screening research prototype for skin, anaemia and wounds**

*Artificial Intelligence Lab Final Project · Session 2025–2028*<br/>
*Department of Computer Science · University of Engineering and Technology*

![Status: research preview](https://img.shields.io/badge/status-research_preview-0f766e?style=flat-square)
![Clinical validation: not established](https://img.shields.io/badge/clinical_validation-not_established-b91c1c?style=flat-square)
![Clinical inference: disabled](https://img.shields.io/badge/clinical_inference-disabled-475569?style=flat-square)

[The problem](#the-problem) · [Three AI modules](#three-ai-modules) · [How it works](#how-mediscan-works) · [Architecture](#system-architecture) · [Research](#research-status-and-experimental-work) · [Quick start](#quick-start) · [Documentation](#documentation)

</div>

> [!CAUTION]
> **Research and development preview — not for clinical use.** MediScan AI is not a medical device and has no clinical, legal, or privacy approval. Clinical inference is disabled in the current application: scans return an inconclusive research-preview outcome and must not be used for diagnosis, treatment, or triage decisions.

MediScan AI is a final-year engineering project for guided image capture, consent and review. Expo sends scans to the authenticated .NET 9 gateway, which calls an internal FastAPI service. Ordinary scans remain inconclusive. No research checkpoint is required for that workflow.

| Module | Research available on this branch | Still missing |
| --- | --- | --- |
| Skin | [Five-class internal evaluation](docs/skin-internal-results.md) and [synthetic demo](docs/skin-research.md) from [PR #9](https://github.com/faizan03434/MediScan-AI/pull/9), merged into `Bilal` | Independent lesion and device evaluation, validated abstention |
| Anaemia | [Grouped conjunctiva segmentation and paired ROI study](docs/ANEMIA_PHASE3C.md), [cross-site Hb experiments](docs/ANEMIA_PHASE2.md) | Reliable capture-to-Hb transfer and validated binary screening |
| Wound | [Binary U-Net study, synthetic demo and offline reference calibration](docs/WOUND_RESEARCH.md) | Five-stage classification and coin-calibrated area |

Check the branch before following research instructions. Integration targets `Bilal`. A merge there does not update `main`.

## The problem

Photo-based health tools are most useful when they make uncertainty visible instead of pretending every image has an answer. MediScan AI explores that idea for three screening areas:

- **Skin conditions** are visually varied and easy to confuse. A responsible tool needs to distinguish serious pigmented lesions from benign look-alikes and eczema, include explicit benign and inflammatory classes, and abstain when an image is out of scope or the model is uncertain.
- **Anaemia** is normally assessed with blood tests. Lower-eyelid conjunctival pallor is a potential non-invasive visual cue, but lighting, camera colour response, and individual differences make it a research question — not a replacement for haemoglobin testing.
- **Wound care** benefits from consistent photographic tracking, but staging healing and measuring area in cm² require reliable segmentation, scale calibration, longitudinal labels, and clinician review.

The engineering challenge is broader than model training: **consent, identity, secure image handling, auditability, and a fail-closed product boundary** must exist before any model output could safely be considered. MediScan AI prototypes that full path while keeping clinical claims off.

## Three AI modules

The proposal describes the intended clinical research programme. The repository implements the surrounding application workflow and separate research experiments; it does **not** implement the proposal's clinical models end to end. The proposal uses the spelling **anaemia**; code identifiers and model cards use `anemia` / `Anemia`.

### Skin screening

- **Proposal direction:** a five-class taxonomy — **Melanoma, Basal cell carcinoma (BCC), Benign keratosis (BKL), Melanocytic nevus (NV), Eczema**. Benign and eczema classes are explicit so harmless or inflammatory lesions are not forced into malignant categories.
- **Proposed method:** skin-region detection (YOLOv8n where used), an **EfficientNet-B3** principal classifier, and **MobileNetV3-Large** and **ResNet-50** baselines. HAM10000 is intended only for intermediate fine-tuning/external evaluation on compatible pigmented-lesion classes — **not** as an eczema source. Low-confidence predictions should be inconclusive.
- **What exists today:** a skin capture/upload workflow whose result is the fixed inconclusive research preview. A separate [synthetic five-class demo](docs/skin-research.md) is disabled by default. Offline research includes completed five-class baselines (EfficientNet-B3, MobileNetV3-Large, and ResNet-50), alongside **4-class and 6-class SkinDisNet-family** models and a separate **SCIN 40-label weighted-differential** multi-label task. The SkinDisNet-family and SCIN experiments use different taxonomies and metrics from the proposal's five-class classifier; no five-class model or YOLOv8n skin-region detector is wired into the live scan flow.

### Anaemia screening

- **Proposal direction:** binary **Anaemic / Normal** screening from lower-eyelid conjunctival pallor, with proposed eyelid-region localisation, **EfficientNet-B4**, and colour/pallor analysis. Any clinical use would require haemoglobin-based validation.
- **Implementation.** The internal research endpoint can return a segmented conjunctiva crop. It is separate from the mobile preview and provides no Hb estimate. The [original regression study](docs/ANEMIA_RESEARCH.md) and subsequent paired analysis run offline. The earlier CP-AnemiC classification card uses different labels and data.

### Wound assessment

- **Proposal direction:** five healing stages — **Fresh, Granulating, Infected, Chronic, Healed** — with wound detection/analysis, proposed segmentation/OpenCV measurement, reference-coin calibration for approximate wound area in **cm²**, and **EfficientNet-B3**.
- **What exists today:** a wound capture/upload workflow whose result is the fixed inconclusive research preview. Research explores **binary wound segmentation** with a U-Net on provider masks. There is no five-stage classifier, coin detection/calibration, cm² measurement, or clinical wound assessment in the application.

Additional preview workflows for posture, external eye, tongue, and retina/fundus exist in the app and research notes. They are outside the three-module proposal scope and are not clinically validated.

## How MediScan works

A scan is treated as a **photo record and research preview**, not a diagnosis. The live path validates the request, normalises the image, calls an internal preview endpoint, routes the response through the fail-closed `ClinicalScanPolicy` gate, then stores the safe result and audit trail.

```mermaid
flowchart TD
    A["User selects a scan workflow<br/>in the mobile app"] --> B["Guided camera capture or gallery upload<br/>review and consent"]
    B --> C["POST /api/v1/scan<br/>JWT auth, validation, rate limits"]
    C --> D["Sanitised image handling<br/>allowlist, size bounds, normalisation"]
    D --> E["Internal FastAPI endpoint<br/>/api/v1/detect/{module}"]
    E --> F{"Validated response is<br/>policy-compatible?"}
    F -->|"Yes"| G["Keep validated research-preview result"]
    F -->|"No — malformed or claims approval"| H["Fail closed to release policy"]
    G --> I["Inconclusive outcome<br/>confidence unavailable, no next-scan guidance"]
    H --> I
    I --> J["Persist scan record and audit event"]
    J --> K["History, detail and comparison<br/>owner-scoped media"]

    R["Offline research training and evaluation"] -.->|"not wired to live scans"| S["Research model cards and reports<br/>clinical_approved=false"]
```

- **No clinical classification is shown.** The current preview response is fixed at `"Inconclusive — clinical model not validated"` with no diagnostic claim.
- **Research stays separate.** Offline training and opt-in research endpoints never supply the ordinary scan result.
- **Optional GPT-4o recommendations are gated off.** `RecommendationService` exists behind `Recommendation:Enabled` (disabled by default), has no current scan endpoint caller, and is intended only for non-diagnostic guidance.

## System architecture

```mermaid
flowchart TB
    subgraph Clients["Clients"]
        Mobile["Mobile app<br/>Expo / React Native<br/>JWT bearer + refresh"]
        Admin["Web admin<br/>React / Vite<br/>HttpOnly cookie session + CSRF"]
    end

    subgraph Gateway["ASP.NET Core .NET 9 API — public gateway"]
        API["REST API /api/v1"]
        Controls["Identity, RBAC, doctor consent,<br/>account data / deletion, audit"]
        Policy["ClinicalScanPolicy<br/>single fail-closed gate"]
        Rec["RecommendationService<br/>optional GPT-4o layer"]:::optional
    end

    subgraph Storage["Data and storage"]
        DB[("SQLite (dev default)<br/>PostgreSQL (supported)")]
        Media["Owner-scoped image storage<br/>local or optional Azure Blob"]
        Audit["Audit and operational records"]
    end

    subgraph AI["Internal AI server — FastAPI"]
        Normalize["Image normalisation"]
        Preview["Research-preview detect endpoints<br/>fixed inconclusive result"]
        Support["Capture guidance · local OCR<br/>model readiness status"]
        SkinTriage["Skin research and conjunctiva ROI<br/>isolated from scans"]:::optional
    end

    Research["Offline research pipeline<br/>training, evaluation, aggregate model cards"]:::research

    Mobile -->|"HTTPS · JWT"| API
    Admin -->|"HTTPS · cookie + CSRF"| API
    API --- Controls
    API --- Policy
    API --- Rec
    API --> DB
    API --> Audit
    API --> Media
    API -->|"internal HTTP + API key"| Normalize
    API -->|"internal HTTP + API key"| Preview
    API -->|"internal HTTP + API key"| Support
    Preview --> Policy
    SkinTriage -.-> Research
    Rec -.->|"disabled by default; no production caller"| OpenAI["Azure OpenAI GPT-4o"]:::optional
    Media -.->|"optional cloud backend"| Blob["Azure Blob Storage"]:::optional

    classDef optional fill:#f8fafc,stroke:#94a3b8,stroke-dasharray: 5 5,color:#475569;
    classDef research fill:#f5f3ff,stroke:#8b5cf6,stroke-dasharray: 5 5,color:#4c1d95;
```

The .NET API is the only public application gateway. The FastAPI service is internal and API-key protected; in Docker Compose it is published only on host loopback (`127.0.0.1:8000`). Direct local API runs default to SQLite, while Compose uses PostgreSQL 16. Optional Azure Blob and Azure OpenAI settings are configuration-gated; the GPT-4o recommendation layer is disabled by default. Research training, evaluation, and the separate research skin-triage endpoint are not part of the live diagnostic path.

## Technology stack

- **Mobile app:** Expo ~54, React Native 0.81, React 19, TypeScript, Expo Router, TanStack Query, Zustand, Axios, Expo Camera and SecureStore.
- **Web admin:** React 18, Vite 6, TypeScript, Tailwind CSS 3, React Router, TanStack Query, Axios, Recharts.
- **Backend API:** .NET 9 / ASP.NET Core, Entity Framework Core 9, ASP.NET Identity, JWT bearer authentication, Serilog, Swashbuckle; SQLite and PostgreSQL providers.
- **AI server:** FastAPI, Uvicorn, Pydantic, Pillow, OpenCV, NumPy, scikit-learn, PyTorch/torchvision, timm, Ultralytics (YOLOv8), and local OCR (EasyOCR or Windows OCR fallback).
- **Storage and local stack:** SQLite (direct local default), PostgreSQL 16, local file-storage fallback, optional Azure Blob Storage, Docker Compose.
- **Checks:** xUnit backend tests, Python `unittest` and Ruff, TypeScript/ESLint mobile checks, web-admin type/build checks, and GitHub Actions workflow definitions for component and security/research checks.

## Model development, evaluation, and proposal targets

> [!IMPORTANT]
> All three skin checkpoints cleared the numerical accuracy target in an internal image-level test. No result authorises clinical deployment.

- **Skin screening — proposal target: ≥85% accuracy (met internally only).** Proposed work: five-class skin taxonomy; skin-region detection with YOLOv8n where used; EfficientNet-B3 as principal classifier; MobileNetV3-Large and ResNet-50 baselines; HAM10000 only for compatible pigmented-lesion classes, not eczema; confidence-based inconclusive handling.
- **Anaemia screening — proposal target: ≥85% accuracy (not established).** Proposed work: binary Anaemic / Normal screening from lower-eyelid conjunctival pallor; proposed eyelid-region localisation; EfficientNet-B4 with colour/pallor analysis; clinical validation against haemoglobin measurements.
- **Wound assessment — proposal target: ≥80% wound-stage accuracy (not established).** Proposed work: five healing stages; wound detection/analysis; segmentation/OpenCV measurement; reference-coin calibration for approximate wound area in cm²; EfficientNet-B3.

How research is actually evaluated in this repository:

- **Leakage-aware splits and provenance:** patient-group splits are used where group identity is usable (6-class SkinDisNet-family research); image-level splits are used where patient identifiers are unavailable (the five-class skin validation baselines and anaemia) and are labelled as such. Deduplication, split provenance, and hashes are recorded in tracked research cards/reports.
- **Task-appropriate metrics:** classification research reports balanced accuracy, ordinary accuracy, per-class precision/recall/F1, confusion matrices, and ROC AUC where relevant. Segmentation reports Dice and IoU. Calibration, test-time augmentation, and selective abstention are research topics, not evidence of clinical safety.
- **SCIN reporting rule:** SCIN weighted-differential research uses **Average Precision (AP) per label and macro mAP**; these are ranking metrics for a multi-label task, **not classification accuracy**. ML-4 or similar SCIN benchmark numbers must never be presented as five-class accuracy.
- **What must happen before clinical claims:** task-specific labels, verified patient identity, an untouched external cohort (including appropriate local/site/device data), clinician review, calibration and subgroup/uncertainty analysis, and legal/privacy approval.

## Research status and experimental work

[What the three models measure](docs/MODULE_EVIDENCE.md) explains the results, evidence limits and private model setup. Skin predicts a category, eyelid and wound segmentation locate pixels, and separate colour experiments estimate haemoglobin. These tasks have different success measures.

The repository includes research code, aggregate model cards, and reports. Results below are **internal research observations**, not product accuracy, clinical accuracy. See [AI research](docs/AI_RESEARCH.md), [training update](docs/TRAINING_UPDATE_2026_10_25.md), and [implementation status](docs/IMPLEMENTATION_STATUS.md).

### Skin research

**1 January 2027.** The validation-selected MobileNetV3-Large correctly classified 2,591 of 2,668 held-out images (97.11%, macro F1 96.60%). It missed two of 462 melanoma-labelled images. A development-only audit linked 236 lesion IDs across training and validation, and original dimensions alone predicted 85.16% of validation labels. Interpretation is limited to this internal image split. See the [three-model evaluation](docs/skin-internal-results.md) and [development audit](docs/skin-research.md).

**Five-class validation baselines (31 December 2026 snapshot):** Three full validation baselines were completed on the same shared validation split and provenance using dataset-provided folder labels. MobileNetV3-Large is the current leading validation candidate by macro-F1, followed by ResNet-50 and EfficientNet-B3.

| Model | Validation accuracy | Balanced accuracy | Macro-F1 | Current role |
|---|---:|---:|---:|---|
| MobileNetV3-Large | 96.8141% | 96.2974% | 96.3171% | Leading validation candidate |
| ResNet-50 | 96.8141% | 96.2011% | 96.1749% | Fixed secondary comparison |
| EfficientNet-B3 | 96.4018% | 94.8835% | 95.3645% | Fixed secondary comparison |

The validation figures above are separate from the held-out results. See the [historical model tracker](docs/research/MEDISCAN_MODEL_TRACKER_2026-12-30.md) for the December baseline record.

- **6-class SkinDisNet-family (`skindisnet-multimodal-v1`):** ConvNeXt-Tiny image features plus a metadata MLP, patient-group split. Tracked internal held-out test: **46.21% balanced accuracy**, **55.51% ordinary accuracy** (validation balanced accuracy 44.07%). There is no external clinical validation; patient-ID semantics and source permissions remain unresolved, including the SkinDisNet CC BY-NC 4.0 noncommercial restriction.
- **4-class SkinDisNet-family ensemble:** the tracked `skin-4class-ensemble-65-35` card reports a logit-adjusted held-out test of **60.79% balanced accuracy** and **71.81% ordinary accuracy**. Its classes are Dermatitis/Eczema, Scabies, Seborrheic Dermatitis, and Tinea Corporis — not the proposal's five classes, and not directly comparable to the 6-class result.
- **SCIN weighted-differential:** a separate **40-label multi-label** research formulation, evaluated with AP/mAP rather than classification accuracy. A separate 3-class SCIN subset expansion (Acne, Eczema, Tinea) has 154 images (137 train / 8 validation / 9 test); eight validation and nine test cases are far too few for clinical conclusions.

### Anaemia research

- **Segmentation.** The MobileNetV3-Small U-Net achieved mean Dice 0.8205 on 38 development images from 23 provider patient groups. One image failed the separate ROI quality checks. See the [cohort, training and paired results](docs/ANEMIA_PHASE3C.md).
- **Haemoglobin.** The two frozen colour regressors were applied to the same accepted images. Errors vary by training site. Segmentation overlap and continuous Hb error cannot establish binary screening accuracy.
- **Earlier classification experiment.** The following two points apply only to the historical CP-AnemiC card.

- **`anemia-hybrid-v1`:** frozen ConvNeXt-Tiny features + PCA(32) + conjunctival colour features + logistic regression. Internal **image-level** CP-AnemiC conjunctival test (53 images): **69.94% balanced accuracy**, **67.92% ordinary accuracy**, anaemic recall 81.82%, specificity 58.06%, ROC AUC 0.7566; validation balanced accuracy 59.70%.
- **Boundary:** patient identifiers are unavailable, so the split is not patient-independent. The source is a paediatric Ghana cohort under academic-use terms; there is no external test, no clinical haemoglobin/ground-truth review, and no clinical approval.

### Wound research

- **Development demo.** The [wound protocol](docs/WOUND_RESEARCH.md) covers the 96-pixel CPU baseline, verified 256-pixel development replay, restricted synthetic gateway and digital calibration fixtures. The API returns pixel counts only. Stage and physical area remain unavailable. Ordinary mobile scans stay inconclusive.
- **256-pixel development candidate:** on the same 109 development-validation masks, mean Dice **0.7536** / IoU **0.6465** versus the 96-pixel baseline's **0.6320** / **0.5030**. Architecture, initialization, optimization, loss and resolution changed together; patient independence is unverified and no test set or clinical validation was evaluated. It produced three zero-overlap masks, one of them empty. The default demo remains the 96-pixel model.

- **Historical 128-pixel U-Net:** original-mask **validation Dice 0.6983** and **IoU 0.5775** on 109 validation masks. Provider test masks are unavailable and patient identity is unverified.
- **Boundary:** this is mask-overlap research, not five-stage healing classification and not coin-calibrated area in cm². Dice and IoU are not classification accuracy.

### Other exploratory work

Separate exploratory notes cover posture, external-eye/conjunctivitis, retina/fundus, tongue, and nail/haemoglobin research. None is clinically validated; several remain blocked on label availability, permissions, or patient mapping.

**Research cards.** Recorded governance flags include `clinical_approved=false`, `legal_approved=false`, `privacy_approved=false`, and `training_authorized=false`; model cards also record `commercial_release_allowed=false`. Clinical inference remains disabled.

## Application features

### Mobile app (Expo / React Native)

- **Accounts and access:** email registration/login, email verification codes for registration/password reset/account deletion, Google sign-in/linking when configured, secure token storage, token refresh, and sign-out.
- **Screening workflows:** guided camera capture or gallery upload, review before submit, consent, and history for seven preview types — skin, anaemia, wound, posture, external eye, tongue, and retina/fundus (fundus is upload-only).
- **Scan records:** recent scans, history/detail, comparison, and fixed **inconclusive research-preview results** with no diagnostic output.
- **Privacy and account controls:** onboarding consent, privacy information, profile editing, account activity, JSON data export, sign-out on all devices, and account deletion with status receipt.
- **Doctor collaboration:** request, grant, deny, and revoke patient consent; consenting doctors view scan metadata, not image bytes.
- **Medication helpers:** medication records and confirmed medicine-name lookup, plus local printed-English OCR with editable review and explicit confirmation. OCR does not verify prescriptions or handwriting.

### Web admin (React / Vite)

- Admin-only sign-in through backend web session endpoints using **HttpOnly cookies + CSRF protection**, with session refresh and logout.
- Dashboard overview, user management, scan review, and audit history.

### Backend and AI services

- **.NET API:** JWT auth and refresh rotation for mobile, cookie/CSRF web auth, RBAC, doctor consent boundaries, upload validation and sanitisation, scan orchestration and persistence, owner-scoped media, admin/audit endpoints, account export/activity/deletion flows, and health/readiness endpoints.
- **FastAPI service:** API-key-protected image normalisation, research-preview detect endpoints, capture guidance, local OCR, model-readiness status, and the separate research skin-triage endpoint. Clinical inference is disabled.

**Note:** these capabilities exist in source; live SMTP, Google OAuth, cloud storage, physical-device acceptance, and production operations still require environment credentials, manual verification, and approvals. See [Implementation status](docs/IMPLEMENTATION_STATUS.md) and [Local setup](docs/LOCAL_SETUP.md).

## Privacy, safety, and responsible AI

- **Fail-closed clinical boundary:** a single `ClinicalScanPolicy` gate accepts only policy-compatible upstream responses; malformed, unapproved, or approval-claiming payloads are discarded. All seven preview modules return a fixed inconclusive research result with no confidence value, diagnosis, urgency score, or next-scan guidance surfaced to the user.
- **Governance flags stay false:** `clinical_approved=false`, `legal_approved=false`, `privacy_approved=false`, `training_authorized=false`; research cards add `commercial_release_allowed=false`. Inclusion of a dataset or model is research-only and does not imply licence clearance.
- **The recommendation layer is not a diagnostician:** the optional Azure OpenAI GPT-4o integration is disabled by default (`Recommendation:Enabled` absent/false) and has no production scan caller. If enabled, it would send prompt context to an external provider; it must stay off until legal/privacy review approves a non-diagnostic use.
- **Access and data controls:** mobile uses JWT bearer tokens with refresh rotation; web admin uses HttpOnly cookies with CSRF validation. The backend enforces role checks and doctor-patient consent; consenting doctors see scan metadata only, while image bytes stay owner-scoped. Uploads pass content-type, size, sanitisation, and normalisation checks. Document OCR runs locally and does not call a cloud OCR service.
- **Auditability and lifecycle:** audit events, account activity, account export, all-device sign-out, and account-deletion flow are implemented. See [Security and privacy](docs/SECURITY_AND_PRIVACY.md).
- **No compliance claim:** the project is not certified for HIPAA, GDPR, clinical use, or any regulatory regime. Do not use real patient data, commit secrets, or deploy for real users without ethics/privacy review, regulatory assessment, security hardening, and operational readiness.

## Project team and academic context

| Context | Detail |
| --- | --- |
| **Project** | MediScan AI — AI-Powered Multi-Disease Health Screening Application |
| **Course** | Artificial Intelligence Lab Final Project |
| **Session** | 2025–2028 |
| **Department** | Department of Computer Science, University of Engineering and Technology |
| **Supervisor** | Miss Nimra Akram |
| **Team** | Muhammad Faizan, Muhammad Bilal, Waqar Musa Loon, Bisma Shahid |

This repository records academic project work. It does not imply clinical endorsement, regulatory approval, or institutional certification.

## Quick start

**Prerequisites:** .NET SDK 9+, Node.js 20+ (CI uses Node 22), Python 3.11 for the AI server, and optional Docker Desktop. See the [Development guide](docs/DEVELOPMENT.md) for database, environment, OAuth/SMTP, and test details.

Start from the integration branch for the skin and anaemia research code. In a fresh directory run

```bash
git clone --branch Bilal https://github.com/faizan03434/MediScan-AI.git
cd MediScan-AI
```

Start the local backend stack from the repository root

```bash
docker compose up -d --build
```

- API: `http://localhost:5000` · internal AI server: `http://127.0.0.1:8000` (loopback only) · PostgreSQL: `localhost:5432`.
- Prefer running components directly? Use the [Development guide](docs/DEVELOPMENT.md) and [Local setup](docs/LOCAL_SETUP.md). Use `.env.example` and `ai-server/.env.example` for local overrides, and never commit real secrets or patient data.
- Compose defaults are for local development only; do not expose them as a public deployment. See [Deployment notes](docs/DEPLOYMENT.md).

### Run the mobile client

With the gateway running, set the device-reachable API URL as described in the [development guide](docs/DEVELOPMENT.md). From the repository root run

```bash
cd apps/mobile
npm ci
npm start
```

### Optional private research models

Use Python 3.11 from `ai-server` with `python -m pip install -r requirements.txt -r anemia_research/requirements.txt`. For a direct local service, set a generated `AI_API_KEY` matching the gateway's `AiServer__ApiKey` and run `python -m uvicorn main:app --host 127.0.0.1 --port 8000`. Keep checkpoints outside Git and provision only authorized copies.

- **Skin.** Set `AI_FIVE_CLASS_SKIN_CHECKPOINT_PATH` to the pinned MobileNetV3-Large file. Follow the [demo protocol](docs/skin-research.md) for the Compose mount, Development-only gateway switch, Admin authentication, synthetic-input declaration and audit test. Public weight redistribution remains unresolved.
- **Anaemia.** For the internal ROI service set both `AI_ANEMIA_CONJUNCTIVA_CHECKPOINT_PATH` and `AI_ANEMIA_CONJUNCTIVA_CHECKPOINT_SHA256` from an independently verified manifest. An authenticated `GET /api/v1/research/anemia/conjunctiva-roi/status` checks segmentation readiness. The separate `GET /api/v1/models/anemia/status` stays disabled for Hb screening. No .NET or mobile route forwards images to this segmenter.

## Documentation

The [module evidence guide](docs/MODULE_EVIDENCE.md) links the merged skin and anaemia work and the separate [wound contribution](https://github.com/faizan03434/MediScan-AI/pull/11). Check which branch you have before provisioning a checkpoint.

| Guide | What it covers |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | Components, interfaces, scan data flow, and local topology |
| [Development guide](docs/DEVELOPMENT.md) | Per-component setup, checks, environment configuration, and database |
| [Local setup](docs/LOCAL_SETUP.md) | Detailed local/Codespaces setup and dev-container notes |
| [Auth setup](docs/AUTH_SETUP.md) | Email OTP/SMTP, Google sign-in, native build notes, and readiness checks |
| [AI research](docs/AI_RESEARCH.md) | Research scope, proposal-vs-SCIN distinction, metrics rules, and governance flags |
| [Model and verification tracker — 31 December 2026](docs/research/MEDISCAN_MODEL_TRACKER_2026-12-30.md) | Five-class skin validation results, safe-evaluator readiness, and workstream status |
| [Implementation status](docs/IMPLEMENTATION_STATUS.md) | Tracked engineering/research checkpoints and open gates |
| [Training update — 25 Oct 2026](docs/TRAINING_UPDATE_2026_10_25.md) | Earlier tracked research validation batch, data caveats, and remaining work |
| [Medical training runs](docs/MEDICAL_TRAINING_RUNS.md) | Earlier pilot training/evaluation notes and methodology limits |
| [Security and privacy](docs/SECURITY_AND_PRIVACY.md) | Implemented access/privacy controls, limitations, and responsible use |
| [Deployment notes](docs/DEPLOYMENT.md) | Local Compose topology, production cautions, and checklist |
| [Model card template](docs/MODEL_CARD_TEMPLATE.md) | Research model reporting and governance fields |

## Status, limitations, and roadmap

### What is in place

- Multi-surface prototype: Expo mobile app, React/Vite web admin, .NET 9 API, FastAPI AI service, SQLite/PostgreSQL persistence, and local/optional Azure storage.
- Authentication and authorization, doctor-patient consent, owner-scoped media, audit/activity records, account export, all-device sign-out, and queued account deletion with a status receipt.
- Research-preview scan flow with fail-closed policy, image normalisation, local OCR, capture guidance, and model-readiness reporting.
- Offline research code and aggregate model cards, plus CI workflow definitions for component checks and selected security/research checks.

### Known limitations

- **No clinical validation or approval, and no production readiness.** Clinical inference is disabled; optional GPT-4o recommendations are disabled by default.
- **Proposal gaps:** the five-class research demo is isolated from patient scans. Five-stage wound classification, coin-calibrated measurement and haemoglobin-based validation are still outstanding.
- **Evidence gaps:** small, internal, and often single-source cohorts; unresolved patient identity and source licences; image-level five-class skin and legacy CP-AnemiC splits; no provider test masks for wound research; no external local/device validation cohort.
- **Integration and operations gaps:** live SMTP, Google OAuth, cloud storage, and physical-device acceptance still require configuration and manual verification. Production key management, backup/restore validation, monitoring/retention, and compliance review remain open. Local Compose includes a Redis 7 service that current backend code does not use.
- **Reproducibility limits:** research datasets, checkpoints, and private artifacts are intentionally not committed; results cannot be reproduced without separately obtained, permitted data.

### Next gates

1. **Evaluation:** address source confounding, separate related lesions and obtain a fresh evaluation cohort for future skin experiments. Verify the reference labels for anaemia and wound work.
2. **Data governance:** resolve source/licence permissions, patient identity, label review, and external cohorts before further training or release work.
3. **Validation before integration:** complete task-specific datasets, leakage-aware splits, calibration/abstention analysis, and independent clinician-reviewed evaluation with honest model cards.
4. **Product integration only after approval:** wire any future model output through a reviewed policy path; add cross-surface contract tests and physical-device/accessibility QA.
5. **Operational hardening:** secrets, HTTPS, backups/restore, retention and deletion across copies, monitoring/incident response, and privacy/legal/clinical review.

## References and acknowledgements

- **Proposal context:** the project team supplied the proposal. See the [skin research record](docs/skin-research.md) for implementation differences and limitations.
- **HAM10000:** Tschandl, Rosendahl & Kittler, *The HAM10000 dataset, a large collection of multi-source dermatoscopic images of common pigmented skin lesions*, Scientific Data 5, 180161 (2018). A proposal resource for compatible pigmented-lesion classes only, not an eczema source.
- **SCIN:** [Google Research SCIN](https://github.com/google-research-datasets/scin). SCIN data-use terms apply; it is used in separate 40-label weighted-differential research, not the proposal's five-class task.
- **FUSeg:** [uwm-bigdata/wound-segmentation](https://github.com/uwm-bigdata/wound-segmentation). Provider masks are used in binary wound-segmentation research; patient mapping and source permissions still require review.
- **SkinDisNet-family datasets and CP-AnemiC:** research sources recorded in tracked model cards and reports. Original noncommercial, academic-use, and licence terms remain in force; inclusion here is not licence clearance.
- **Open-source software:** thanks to the maintainers of Expo and React Native, React and Vite, .NET and Entity Framework Core, FastAPI, PyTorch/torchvision, timm, OpenCV, Pillow, scikit-learn, EasyOCR, and the other libraries supporting this prototype.
- **Team and supervisor:** listed under [Project team and academic context](#project-team-and-academic-context).

No clinical endorsement, regulatory approval, or institutional certification is implied.

> [!NOTE]
> **Licence:** no `LICENSE` file is present in this repository snapshot; no open-source licence is granted or implied. Add a licence before external distribution.
