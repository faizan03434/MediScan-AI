# MediScan AI 🏥

> **Current status (4 October 2026): research development preview.** The original feature/compliance list below describes intended capabilities, not implemented or validated medical performance. Printed-English offline OCR, editable confirmation, exact medicine reference lookup and owner-scoped account activity are implemented. Skin intake contains 1,864 distinct decoded images across two sources; the six-class CNN scored 35.5% internal held-out balanced accuracy. MobileNet transfer training completed with 37.4% validation balanced accuracy and no new test evaluation. Additional anemia, fingernail and wound mirrors are [downloaded and audited](docs/MEDICAL_DATA_INTAKE.md), with data/rights issues retained in quarantine. See the [current implementation status](docs/IMPLEMENTATION_STATUS.md). Clinical inference, live medical ROI detection, Pakistan registration lookup and compliance work remain pending. Current captures deliberately return inconclusive. Use synthetic data only.
>
> Start with the [implementation audit and strategy](docs/PRODUCT_STRATEGY.md) and [iPhone QR preview guide](docs/IPHONE_PREVIEW.md). Actual local stack: .NET 9 API on port 5000, internal preview AI on 8000, Expo SDK 54 on 8081. Run `dotnet build backend/MediScan.sln`, then `./infrastructure/Start-Preview.ps1` after dependencies are installed.

A HIPAA-aware, AI-powered mobile health assistant that uses live camera for real-time medical detection, tracks health history, and gives actionable lifestyle + medication guidance.

---

## 🌟 Features

**Status key:** ✅ implemented · 🧪 capture works, result is always *"Inconclusive — clinical model not validated"* (research models exist offline only and are not served).

| Module | Intended capability | Current status |
|--------|---------------------|----------------|
| 🩸 Anemia | Eye/nail pallor screening | 🧪 Capture + upload only |
| 🦠 Skin | Eczema, fungal, acne classification | 🧪 Capture + upload only |
| 🦴 Posture & Scoliosis | Spine curve analysis | 🧪 Capture + upload only; no scoliosis model |
| 👁️ Eye | Cataract, jaundice, red eye | 🧪 Capture + upload only |
| 🔬 Retina | Fundus photo screening | 🧪 Upload only |
| 🩹 Wound | Size + healing stage | 🧪 Capture + upload only |
| 👅 Tongue | Deficiency / infection signs | 🧪 Capture + upload only |
| 💊 Medication | Barcode + label/prescription reading | ✅ Barcode lookup, offline printed-English OCR with editable confirmation, exact reference-name lookup (no handwriting, no Pakistan registry) |
| 📊 Health Dashboard | Scan history, reminders | ✅ History, reminders, account activity, data export, account deletion |

---

## 🏗️ Architecture

```
React Native (Expo) App
        │
  .NET 9 Web API (Gateway + Auth)
        │
   ┌────┴────┐
FastAPI    Azure OpenAI
AI Server  (Recommendations)
        │
PostgreSQL + Redis + Azure Blob
```

---

## 📁 Project Structure

```
mediscan-ai/
├── apps/
│   ├── mobile/          # React Native (Expo) — iOS & Android
│   └── web-admin/       # React Web Admin Dashboard
├── backend/
│   ├── MediScan.API/    # .NET 9 Web API
│   ├── MediScan.Core/   # Business Logic, Entities, DTOs
│   ├── MediScan.Infra/  # DB, Storage, External APIs
│   └── MediScan.Tests/  # Unit + Integration Tests
├── ai-server/           # FastAPI AI Inference Server
│   ├── models/          # Trained model files (.pt, .onnx)
│   ├── routers/         # Per-module API routes
│   ├── training/        # Model training scripts
│   └── utils/           # Preprocessing helpers
├── docs/                # Architecture docs, API specs
├── infrastructure/      # Docker, Azure IaC
└── .github/workflows/   # CI/CD pipelines
```

---

## 🚀 Quick Start (Local Dev)

### Prerequisites
- .NET 9 SDK **and .NET 9 runtime** (projects target `net9.0`). With only the .NET 10 SDK/runtime installed, the solution builds but `dotnet run`/`dotnet test` need `DOTNET_ROLL_FORWARD=Major` set in the environment.
- Node.js 20+ (CI uses 22; compatible with Expo 54)
- **Python 3.11** for the AI server (matches CI and the Dockerfile). The pinned `torch==2.4.1` / `numpy==1.26.4` have no wheels for newer Python versions.
- Node.js dependencies installed via `npm ci --legacy-peer-deps` (Expo CLI uses `npx`; global install not required)

### Configuration and secrets
`backend/MediScan.API/appsettings.json`, `ai-server/.env.example` and both compose files contain **dev-only** values (`Jwt:Secret`, `internal-dev-key`, `mediscan_pass`, …) so the local stack starts with no setup. Override them with environment variables or an ignored `.env` (see the root and per-service `.env.example` files). Outside the `Development` environment the API refuses to start unless `Jwt__Secret` is a generated value of 64+ characters and `AiServer__ApiKey` is 32+ characters without `internal-dev`. Optional services may be left unset without blocking startup. Without Azure Blob, storage falls back to local disk, and without Azure OpenAI, recommendations are skipped. SMTP and Google sign-in are different: email-code and Google sign-in flows fail at request time until they are configured (see [docs/AUTH_SETUP.md](docs/AUTH_SETUP.md)).

### 1. Clone the repo
```bash
git clone https://github.com/faizan03434/MediScan-AI.git
cd MediScan-AI
```

### 2. Start infrastructure (DB + Redis)

**Docker compose is optional.** The project auto-detects the database provider:

- **SQLite (default, local development):** No Docker required. Uses `backend/MediScan.API/mediscan_dev.db`. Set `Database__Provider=sqlite` (default from `appsettings.json`).
- **PostgreSQL (Docker compose or production):** Set `Database__Provider=postgres` and run `docker-compose up -d postgres redis` (or use `Start-Preview.ps1`).

If using Docker compose:
```bash
docker-compose up -d postgres redis
```

### 3. Start .NET API
```bash
cd backend/MediScan.API
dotnet run
# Runs on http://localhost:5000
```

### 4. Start AI Server

The AI server's canonical local port is **8000** everywhere (`appsettings.json` `AiServer:Url`, docker-compose, `Start-Preview.ps1`). Its `GET /` lists the routes it actually serves.

**Method A — Direct startup:**
```bash
cd ai-server
py -3.11 -m venv .venv          # Start-Preview.ps1 expects this .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
.venv/Scripts/python.exe -m uvicorn main:app --reload --port 8000
# Runs on http://localhost:8000
```

**Method B — Via Start-Preview.ps1:**
```bash
cd infrastructure
.\Start-Preview.ps1 -LanAddress <your-lan-ip>
# Starts AI on http://127.0.0.1:8000 (from ai-server/.venv), the backend on 5000 and Expo on 8081, then prints a QR code
.\Start-Preview.ps1 -AiPort 8001   # use another AI port, e.g. when the Docker AI server already owns 8000
```

**Note:** `Start-Preview.ps1` reuses anything already listening on the AI port, and it points the API at that port with `AiServer__Url`. If `ai-server/.venv` is missing it stops with setup instructions.

### 5. Start Mobile App
```bash
cd apps/mobile
npm install
npx expo start
```

---

## 🔐 HIPAA Compliance

> **Design goals, not a compliance claim.** No HIPAA or other compliance assessment has been carried out. See [docs/IMPLEMENTATION_STATUS.md](docs/IMPLEMENTATION_STATUS.md) for which controls are implemented.

- AES-256 encryption at rest
- TLS 1.3 in transit
- Full audit logging (who, when, what)
- Role-based access control (User, Doctor, Admin)
- Consent management before every scan
- Data retention policy with user control
- No PII in logs
- 2FA for Doctor accounts

---

## 🤖 AI Models

**No model is served. Clinical inference is disabled** (`ClinicalScanPolicy`), and every scan returns *"Inconclusive — clinical model not validated"*. The research experiments below were run offline. Their weights are not in this repository, and none meets the release gate (outside test set, verified patient separation, clinician-reviewed labels). Figures are internal, image-level and not clinical accuracy. Sources: `docs/QUALITY_90_2026_10_25.json`, `docs/TRAINING_UPDATE_2026_10_25.json`, `docs/NAIL_HB_RESEARCH_RESULTS_2026_10_25.json`, `docs/TONGUE_APPEARANCE_RESULTS_2026_10_25.json`.

| Task | Research model | Best internal result |
|------|----------------|----------------------|
| Skin (6 classes) | Small CNN / MobileNetV3 transfer | 35.5% test balanced accuracy (CNN); 39.0% validation (fine-tuned MobileNet) |
| Anemia (eyelid lining) | CNN classifier | 59.2% test balanced accuracy (53 images) |
| Anemia (nail Hb) | Regression | 1.54 g/dL test average error vs 2.00 for an averaging baseline |
| Eye (conjunctivitis) | CNN classifier | 97.9% test balanced accuracy (only 46 images) |
| Retina (4 classes) | Frozen-feature classifier | 84.1% test balanced accuracy |
| Posture (sitting, not scoliosis) | Two-head MLP | 90.2% test balanced accuracy (4 subjects) |
| Wound segmentation | U-Net | 0.698 validation Dice (no test masks) |
| Tongue (colour appearance) | CNN classifier | 49.1% validation balanced accuracy |

The originally planned YOLOv8 + EfficientNet detectors (the per-disease files in `ai-server/routers/`) were never trained and are not mounted.

---

## 🌐 External APIs

- **OpenFDA** — Drug information
- **Pakistan DAP** — Local drug registry
- **Azure OpenAI (GPT-4o)** — AI recommendations & advice
- **Local OCR** — Windows offline English OCR; optional EasyOCR for other hosts (see docs/OCR_AND_PRESCRIPTION.md)

---

## 📅 Development Phases

- **Phase 1** — Foundation (Auth, DB, API scaffold)
- **Phase 2** — Core AI Models (Train + Integrate all 6)
- **Phase 3** — Live Camera Integration
- **Phase 4** — Medication Scanner Module
- **Phase 5** — Polish, HIPAA Audit, Testing

---

## ⚠️ Disclaimer

MediScan AI is an **assistive tool** and does **not replace professional medical advice**. Always consult a licensed doctor before making any health decisions. All medication recommendations are informational only.

---

## 👨‍💻 Developer

Built with ❤️ by Faizan — AI/ML Engineer | .NET Developer | React Developer | Full Stack
