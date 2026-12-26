# MediScan AI

MediScan AI is a final-year, research-stage health screening project that combines a mobile capture app, a .NET API, a FastAPI AI service, and a web admin dashboard. The repository explores photo-based screening workflows for **skin conditions**, **anaemia indicators**, and **wound assessment/measurement support**, alongside medication reference and account-management features.

> **Research and development preview only.** MediScan AI is not production-ready and does not provide medical diagnoses. Clinical inference is intentionally disabled in the current application flow (`clinical_approved=false` in research model status; scan results return an inconclusive research outcome). Do not use this system for clinical decision-making.

## Project purpose

The project aims to prototype an end-to-end, privacy-aware screening workflow:

- Capture or upload a guided image from a mobile device.
- Send the image through a controlled backend pipeline.
- Run research-stage AI preprocessing/inference services behind an internal API.
- Store scan history, consent, and audit-related records with role-based access controls.
- Provide an admin interface for operational oversight.

The goal is to demonstrate software engineering, secure application design, and responsible AI research practices for a university project. It is not a validated medical device or clinical deployment.

## Screening modules (project scope)

| Module | Intended scope | Current application status |
|---|---|---|
| Skin screening | Research support for skin-condition screening workflows. Proposal planning used a five-class skin task; SCIN research experiments use a separate 40-label weighted-differential setup (see [AI research](docs/AI_RESEARCH.md)). | Capture/upload workflow exists; clinical diagnosis is disabled and scan outputs are inconclusive. |
| Anaemia screening | Eye/nail pallor / anaemia-related screening research. | Capture/upload workflow exists; clinical diagnosis is disabled. |
| Wound assessment & measurement | Wound image capture and research-stage wound assessment/measurement support. | Capture/upload workflow exists; clinical diagnosis is disabled. |

The mobile/API also contains additional research-preview capture routes (e.g., posture, eye, tongue, retina/fundus upload) and medication/document workflows. These are not clinically validated.

## Main features

### Mobile app (Expo / React Native)
- Email registration/login, OTP verification, password reset, and Google sign-in/link flows (when configured).
- Guided camera capture and saved-photo upload with review before submit.
- Scan history, scan detail, comparison, and profile/account flows.
- Medication search/barcode lookup, medication history, prescription/document OCR review and confirmation.
- Doctor/patient consent workflow screens.
- Account data export, activity, deletion request/status, and session revocation.

### Backend API (ASP.NET Core / .NET 9)
- JWT authentication for mobile/API clients.
- Cookie + CSRF web session flow for the web admin (`/api/v1/auth/web/*`).
- Scan upload, scan history/detail/compare/delete endpoints.
- Internal AI-server integration for image normalization, preview, capture guidance, and OCR.
- Doctor consent and patient-scan access boundaries.
- Admin user/scan/audit endpoints.
- Account export, account activity, and account deletion flows.
- Health/readiness endpoints.

### AI server (FastAPI / Python)
- Internal image normalization (`/api/v1/images/normalize`).
- Screening preview endpoint (`/api/v1/detect/{module}`) used by the backend.
- Research skin triage endpoint (`/api/v1/research/skin/triage`).
- Capture guidance endpoint (`/api/v1/capture/{module}`).
- Offline document OCR endpoint (`/api/v1/documents/ocr`).
- Model/status and health endpoints.

### Web admin (React / Vite)
- Admin login using web cookie session.
- Dashboard, users, scans, and audit pages.
- Uses backend `/api/v1` endpoints with credentials and CSRF handling.

## System architecture

```text
Mobile app (Expo) / Web Admin (React)
        | HTTPS (JWT for mobile, cookie+CSRF for web admin)
        v
ASP.NET Core API (.NET 9)  ---------------------> PostgreSQL / SQLite
        |                                          (EF Core)
        | internal HTTP + API key (X-API-Key / Bearer as implemented)
        v
FastAPI AI Server (Python 3.11)
        |
        +--> image normalization / OCR / capture guidance / model status
        +--> research model artifacts (local, not committed)
```

The backend is the public application gateway. The AI server is intended to be internal; in Docker Compose it is bound to host loopback (`127.0.0.1:8000`) and is also reachable by the API container on the internal Docker network.

## Technology stack

- **Mobile:** Expo ~54, React Native 0.81, TypeScript, Expo Router, Axios, TanStack Query, Zustand.
- **Web admin:** React 18, Vite 6, TypeScript, Tailwind CSS, Axios, TanStack Query.
- **Backend:** ASP.NET Core (.NET 9), EF Core, Identity/JWT, Serilog, Swagger (development).
- **AI server:** FastAPI, Uvicorn, Pydantic, Pillow/OpenCV/NumPy, PyTorch/torchvision (for research/training environments as needed).
- **Data/storage:** SQLite for local development default; PostgreSQL supported; local file storage fallback; optional Azure Blob configuration.
- **CI:** GitHub Actions for backend, AI server, mobile, web admin, security scan, and selected research/security checks.

## Repository structure

```text
.
├── apps/
│   ├── mobile/                 # Expo React Native app
│   └── web-admin/              # React/Vite admin dashboard
├── ai-server/                  # FastAPI AI service, tests, training/research code
├── backend/                    # .NET solution (API/Core/Infra/Tests/etc.)
├── docs/                       # Project documentation and research reports
├── infrastructure/             # Compose/init scripts, preview helpers
├── research_audit/             # Audit/report artifacts
├── docker-compose.yml          # Local multi-service stack
├── docker-compose.dev.yml      # Dev compose variant
└── .env.example                # Root compose environment template
```

## Prerequisites

For local development (based on repository configuration):

- **.NET SDK 9.0+** (and .NET 9 runtime; projects target `net9.0`).
- **Node.js 20+** (CI uses Node 22).
- **Python 3.11** for the AI server (matches Docker/CI pins).
- **Docker Desktop** (optional; required for Docker Compose/Postgres/Redis workflow).
- Git.

> Windows note: the AI integration tests expect a Python executable. The test fixture checks `MEDISCAN_AI_PYTHON` first, then `ai-server/.venv/Scripts/python.exe` on Windows or `ai-server/.venv/bin/python` on Linux/macOS.

## Local development setup

### 1. Clone

```bash
git clone https://github.com/faizan03434/MediScan-AI.git
cd MediScan-AI
```

### 2. Configure environment (safe local defaults)

- Root compose variables: copy `.env.example` to `.env` only if you want to override Docker Compose defaults.
- Backend API: `backend/MediScan.API/appsettings.json` contains development-only defaults. For local secrets/overrides use environment variables or a local `.env`/`appsettings.Local.json` as supported by the codebase (do not commit secrets).
- AI server: copy `ai-server/.env.example` to `ai-server/.env` if needed.
- Mobile: create `apps/mobile/.env` / `.env.local` only for local values such as `EXPO_PUBLIC_API_URL` or Google client IDs.

Do not commit real credentials, tokens, patient data, or private keys.

### 3. Start with Docker Compose (optional)

```bash
docker compose up -d --build
```

Services (default compose):
- API: `http://localhost:5000` (container port 8080 mapped to 5000)
- AI server: `http://127.0.0.1:8000` (host loopback only)
- PostgreSQL: `localhost:5432`
- Redis: `localhost:6379`
- pgAdmin (optional profile): `http://localhost:5050`

## Backend setup (.NET API)

From the repository root:

```bash
cd backend
dotnet restore MediScan.sln
dotnet build MediScan.sln -c Release
dotnet run --project MediScan.API
```

Default local URLs (from `launchSettings.json`): `http://localhost:5000` and `https://localhost:5001`.

Useful endpoints:
- Health: `GET /api/v1/health`
- Readiness: `GET /api/v1/health/ready`
- Swagger (development): `/swagger`

### Database and migrations

- Default local provider is **SQLite** (`Database:Provider=sqlite`, `Data Source=mediscan_dev.db`).
- PostgreSQL is supported by setting `Database__Provider=postgresql` and a PostgreSQL connection string.
- The API applies EF Core migrations automatically on startup (`Database.Migrate()`), including the `--initialize-database` maintenance path.
- Manual migration command (if needed):

```bash
dotnet ef database update --project MediScan.Infra --startup-project MediScan.API
```

## AI server setup (FastAPI)

```bash
cd ai-server
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux/macOS
# source .venv/bin/activate

pip install --upgrade pip
pip install -r requirements.txt
# or, for a lighter local runtime, use requirements_minimal.txt and install only needed extras

uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

Local checks:
- Liveness: `http://127.0.0.1:8000/health/live`
- Readiness: `http://127.0.0.1:8000/health/ready` (requires API key)
- Docs: enabled only when `AI_ENVIRONMENT=development` and `AI_DEBUG=true`

## Web admin setup

```bash
cd apps/web-admin
npm ci
npm run dev
```

- Dev server: `http://localhost:5173`
- API base URL default: `http://localhost:5000/api/v1` (override with `VITE_API_URL`)

## Mobile app setup

```bash
cd apps/mobile
npm ci --legacy-peer-deps
npx expo start
```

Useful scripts:
- `npm run android` / `npm run ios` / `npm run web`
- `npm run type-check`
- `npm run lint`
- `npm run test:capture`
- `npm run test:session`
- `npm run test:privacy`

The mobile app resolves the API base URL from `EXPO_PUBLIC_API_URL`, Expo host URI, or localhost fallback depending on platform.

## Testing and CI

### Backend (.NET)
```bash
cd backend
dotnet test MediScan.Tests/MediScan.Tests.csproj -c Release
```

CI (`.github/workflows/ci-backend.yml`) restores/builds/tests on Ubuntu and creates a Python venv for real FastAPI integration tests. It also runs a Docker build/health check.

### AI server (Python)
```bash
cd ai-server
python -m unittest discover -s tests -v
```

CI (`.github/workflows/ci-ai-server.yml`) installs dependencies, runs unit tests, ruff checks, syntax/import checks, and a Docker build/start check.

### Mobile
```bash
cd apps/mobile
npm ci --legacy-peer-deps
npx tsc --noEmit
npm run lint
npm run test:capture
npm run test:session
npm run test:privacy
```

### Web admin
```bash
cd apps/web-admin
npm ci
npx tsc --noEmit
npm run build
```

Other workflows in `.github/workflows/` include security scanning and selected research/upload-security checks.

## Authentication, access control, and privacy

- Mobile/API uses JWT bearer tokens; refresh tokens are supported by the backend auth flow.
- Web admin uses HttpOnly cookie session endpoints plus CSRF protection for unsafe requests.
- Role-based controls exist for user/doctor/admin scenarios; doctor access to patient scans requires consent checks.
- Scan/media access is owner-scoped in backend routes.
- Image normalization and controlled upload handling are used before storage/processing.
- Audit logging exists for administrative and selected account actions.

See [Security and privacy](docs/SECURITY_AND_PRIVACY.md) and [Auth setup](docs/AUTH_SETUP.md).

## AI research and evaluation overview

MediScan AI includes research code and reports under `ai-server/training/`, `ai-server/evaluation/`, and `docs/`. The repository distinguishes:

- **Product behavior:** safe, inconclusive scan outputs; no clinical diagnosis claims.
- **Research experiments:** offline model training/evaluation artifacts and reports.

Important research notes:
- Proposal skin scope (five classes) is different from the SCIN weighted-differential research setup (40 labels, multi-label metrics).
- **Average Precision (AP / mAP)** is used for multi-label research evaluation; it is **not** classification accuracy.
- ML-4 SCIN benchmark reports are research results (e.g., macro mAP metrics) and must not be presented as five-class classifier accuracy.
- Governance flags remain: `clinical_approved=false`, `legal_approved=false`, `privacy_approved=false`, `training_authorized=false`.

See [AI research](docs/AI_RESEARCH.md) and [Implementation status](docs/IMPLEMENTATION_STATUS.md).

## Current status

- Working as a local development/research prototype with backend, AI server, mobile, and web-admin components.
- CI workflows exist for build/test/lint/security checks.
- Clinical inference remains disabled for safety.
- Research artifacts and reports exist, but external clinical validation, regulatory review, and production hardening are incomplete.

## Known limitations

- Not a medical device; no clinical diagnosis or treatment recommendations.
- Model performance is limited by dataset size, label quality, class imbalance, and lack of external clinical validation.
- Some datasets/research artifacts are local-only and intentionally not committed.
- Docker Compose/dev settings are for local development; production deployment requires secure secret management, HTTPS, hardened infrastructure, and compliance review.
- Email/Google/OAuth and some device-specific flows require real credentials and manual verification.

## Roadmap (high level)

- Improve data governance and dataset documentation.
- Strengthen external validation and calibration for research models.
- Expand automated integration and device/end-to-end testing.
- Harden deployment, observability, and secret management.
- Complete legal/privacy/clinical review before any real-world pilot.

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [Development guide](docs/DEVELOPMENT.md)
- [AI research](docs/AI_RESEARCH.md)
- [Security and privacy](docs/SECURITY_AND_PRIVACY.md)
- [Deployment notes](docs/DEPLOYMENT.md)
- [Model card template](docs/MODEL_CARD_TEMPLATE.md)
- [Implementation status](docs/IMPLEMENTATION_STATUS.md)
- [Local setup](docs/LOCAL_SETUP.md)
- [Auth setup](docs/AUTH_SETUP.md)

## License and acknowledgements

No repository license file was detected in the current workspace snapshot. Add a `LICENSE` file before external distribution.

Acknowledgements:
- Project contributors and supervisors/team members as recorded by the repository history.
- Open-source frameworks and libraries used by the mobile, backend, and AI components.
