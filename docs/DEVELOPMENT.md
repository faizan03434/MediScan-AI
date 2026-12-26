# Development Guide

## Prerequisites

- .NET SDK 9.0+ (`net9.0` target)
- Node.js 20+ (CI uses Node 22)
- Python 3.11
- Docker Desktop (optional, for Compose/Postgres/Redis)

## Repository setup

```bash
git clone https://github.com/faizan03434/MediScan-AI.git
cd MediScan-AI
```

## Backend (.NET)

```bash
cd backend
dotnet restore MediScan.sln
dotnet build MediScan.sln -c Release
dotnet run --project MediScan.API
```

Local URLs (launch settings): `http://localhost:5000`, `https://localhost:5001`.

### Tests

```bash
cd backend
dotnet test MediScan.Tests/MediScan.Tests.csproj -c Release
```

Notes:
- CI runs tests on Ubuntu with SQLite and provisions a Python venv for real FastAPI integration tests.
- Some Postgres integration tests are skipped unless a PostgreSQL test environment is configured.

## AI server (FastAPI)

```bash
cd ai-server
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

### Tests

```bash
cd ai-server
python -m unittest discover -s tests -v
```

Set `AI_API_KEY` to your local/dev test key when required by your environment (see CI workflow examples for the test context).

## Web admin

```bash
cd apps/web-admin
npm ci
npm run dev
```

Build/check:

```bash
npx tsc --noEmit
npm run build
```

## Mobile app

```bash
cd apps/mobile
npm ci --legacy-peer-deps
npx expo start
```

Checks:

```bash
npx tsc --noEmit
npm run lint
npm run test:capture
npm run test:session
npm run test:privacy
```

## Docker Compose (local stack)

```bash
docker compose up -d --build
```

Default services: API (`localhost:5000`), AI server (`127.0.0.1:8000`), Postgres (`5432`), Redis (`6379`).

## Environment configuration

Use example files and local env vars only:

- `.env.example` (root compose)
- `ai-server/.env.example`
- `backend/MediScan.API/appsettings.json` (dev defaults; override locally)
- `apps/web-admin` supports `VITE_API_URL`
- `apps/mobile` supports `EXPO_PUBLIC_API_URL` and Google client IDs

Never commit real secrets.

## Database

- Default: SQLite (`Database__Provider=sqlite`).
- Optional: PostgreSQL (`Database__Provider=postgresql` + connection string).
- EF Core migrations are applied by the API on startup; manual update is also possible with `dotnet ef database update --project MediScan.Infra --startup-project MediScan.API`.

## Coding and safety notes

- Keep clinical/research safety claims conservative.
- Do not commit datasets, model checkpoints, secrets, or patient data.
- Preserve `clinical_approved=false` research governance in model status/reports.
