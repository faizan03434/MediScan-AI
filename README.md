# MediScan AI 🏥

> **Current status (4 October 2026): research development preview.** The original feature/compliance list below describes intended capabilities, not implemented or validated medical performance. Printed-English offline OCR, editable confirmation, exact medicine reference lookup and owner-scoped account activity are implemented. Skin intake contains 1,864 distinct decoded images across two sources; the six-class CNN scored 35.5% internal held-out balanced accuracy. MobileNet transfer training completed with 37.4% validation balanced accuracy and no new test evaluation. Additional anemia, fingernail and wound mirrors are [downloaded and audited](docs/MEDICAL_DATA_INTAKE.md), with data/rights issues retained in quarantine. See the [current implementation status](docs/IMPLEMENTATION_STATUS.md). Clinical inference, live medical ROI detection, Pakistan registration lookup and compliance work remain pending. Current captures deliberately return inconclusive. Use synthetic data only.
>
> Start with the [implementation audit and strategy](docs/PRODUCT_STRATEGY.md) and [iPhone QR preview guide](docs/IPHONE_PREVIEW.md). Actual local stack: .NET 9 API on port 5000, internal preview AI on 8001, Expo SDK 54 on 8081. Run `dotnet build backend/MediScan.sln`, then `./infrastructure/Start-Preview.ps1` after dependencies are installed.

A HIPAA-aware, AI-powered mobile health assistant that uses live camera for real-time medical detection, tracks health history, and gives actionable lifestyle + medication guidance.

---

## 🌟 Features

| Module | Description |
|--------|-------------|
| 🩸 Anemia Detection | Live camera scans eye/nail pallor to detect anemia |
| 🦠 Skin Disease Detection | Detects Eczema, Fungal, Acne types via camera |
| 🦴 Posture & Scoliosis | Backbone curve analysis using MediaPipe Pose |
| 👁️ Eye Disease Detection | Cataract, Jaundice, Red Eye early detection |
| 🩹 Wound Measurement | Wound size (cm) + healing stage from photo |
| 👅 Tongue Diagnosis | Color-based deficiency & infection detection |
| 💊 Medication Scanner | Barcode + OCR prescription scanner with drug info |
| 📊 Health Dashboard | Full scan history, trends, reminders |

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
- .NET 9 SDK
- Node.js 20+ (compatible with Expo 54)
- Python 3.11+
- Node.js dependencies installed via `npm ci --legacy-peer-deps` (Expo CLI uses `npx`; global install not required)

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

**Two methods:**

**Method A — Direct startup (port 8000):**
```bash
cd ai-server
# Activate virtual environment (optional; uses python directly)
python -m pip install -r requirements.txt
uvicorn main:app --reload --port 8000
# Runs on http://localhost:8000
```

**Method B — Via Start-Preview.ps1 (port 8001):**
```bash
cd infrastructure
.\Start-Preview.ps1 -LanAddress <your-lan-ip>
# The script auto-detects LAN address and starts AI on http://127.0.0.1:8001
# It also starts the backend (port 5000) and Expo (port 8081), then generates a QR code
```

**Note:** `Start-Preview.ps1` checks if port 8001 is already in use before starting AI. If you invoke `uvicorn main:app --port 8000` manually first, `Start-Preview.ps1` will skip AI startup (port conflict).

### 5. Start Mobile App
```bash
cd apps/mobile
npm install
npx expo start
```

---

## 🔐 HIPAA Compliance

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

| Detection | Architecture | Dataset |
|-----------|-------------|---------|
| Anemia | YOLOv8 + EfficientNet-B4 | Kaggle Anemia Eye Pallor |
| Skin Disease | YOLOv8 + EfficientNet-B3 | HAM10000 |
| Posture | MediaPipe Pose + YOLOv8-Pose | Public Pose Datasets |
| Eye Disease | YOLOv8-Seg + Color CNN | Kaggle Eye Datasets |
| Wound | YOLOv8-Seg + OpenCV | Wound Dataset |
| Tongue | YOLOv8 + MobileNetV3 | Custom Curated |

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
