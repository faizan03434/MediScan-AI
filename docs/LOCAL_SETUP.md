# MediScan AI — Local Development Setup

## Running in GitHub Codespaces

A preconfigured Dev Container (`.devcontainer/devcontainer.json` + `.devcontainer/post-create.sh`) provisions **.NET 9 SDK**, **Python 3.11** (`ai-server/.venv` with CPU-only PyTorch), **Node.js 22**, and **Docker-in-Docker** automatically when you create a Codespace on the repository (4-core / 16 GB machine recommended).

### 1. Run the AI server test suite (129+ unit tests)
```bash
cd ai-server
AI_API_KEY=internal-dev-key .venv/bin/python -m unittest discover -s tests -v
```

### 2. Run the 5 PostgreSQL integration tests (and full .NET suite)
```bash
# Start Postgres 16 inside the Codespace via Docker-in-Docker
docker compose -f docker-compose.dev.yml up -d postgres

# Wait until healthy, then run the 5 [PostgresFact] concurrency/migration/OTP tests
until docker exec mediscan_postgres pg_isready -U mediscan_user -d mediscan_db; do sleep 1; done
MEDISCAN_TEST_POSTGRES="Host=127.0.0.1;Port=5432;Database=mediscan_db;Username=mediscan_user;Password=mediscan_pass" \
  dotnet test backend/MediScan.Tests/MediScan.Tests.csproj --filter "FullyQualifiedName~PostgresIntegrationTests"

# Run the complete backend test suite (SQLite + PostgreSQL)
MEDISCAN_TEST_POSTGRES="Host=127.0.0.1;Port=5432;Database=mediscan_db;Username=mediscan_user;Password=mediscan_pass" \
  dotnet test backend/MediScan.Tests/MediScan.Tests.csproj
```

### 3. Start services in Codespaces
Forwarded ports: `5000` (.NET API), `8000` (AI server, internal), `5173` (Admin Web), `5432` (PostgreSQL).
```bash
# Terminal 1 — AI server (internal loopback)
cd ai-server && .venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000

# Terminal 2 — .NET 9 API
cd backend/MediScan.API && dotnet run --urls http://0.0.0.0:5000

# Terminal 3 — Admin Web dashboard
cd apps/web-admin && npm run dev -- --host 0.0.0.0
```

---

## Prerequisites

| Tool | Version | Download |
|------|---------|----------|
| .NET SDK | 9.0+ | https://dotnet.microsoft.com/download |
| Python | 3.11+ | https://python.org/downloads |
| Node.js | 20+ | https://nodejs.org |
| Docker Desktop | Latest | https://docker.com/products/docker-desktop |
| Git | Latest | https://git-scm.com |

---

## Step 1 — Start Database + Redis (Docker)

```bash
# Only Postgres + Redis (no Docker needed for API/AI)
docker-compose -f docker-compose.dev.yml up -d

# Verify they're running
docker ps
```

If Docker is not installed yet:
- Download Docker Desktop: https://www.docker.com/products/docker-desktop
- Install and restart your machine
- Run the command above

---

## Step 2 — .NET API

```bash
cd backend

# Copy environment file
copy ..\env.example .env  # (edit values)

# Run database migrations
dotnet ef database update --project MediScan.Infra --startup-project MediScan.API

# Start API
dotnet run --project MediScan.API
# Runs on: http://localhost:5000
# Swagger:  http://localhost:5000/swagger
```

---

## Step 3 — FastAPI AI Server

```bash
cd ai-server

# Create virtual environment
python -m venv .venv
.venv\Scripts\activate       # Windows
# source .venv/bin/activate  # Mac/Linux

# Install CPU-only PyTorch first (smaller download)
pip install torch==2.4.1+cpu torchvision==0.19.1+cpu --index-url https://download.pytorch.org/whl/cpu

# Install all other dependencies
pip install -r requirements.txt

# Copy env file
copy .env.example .env

# Start server (bind to loopback)
uvicorn main:app --reload --host 127.0.0.1 --port 8000
# Runs on: http://127.0.0.1:8000
# Liveness: http://127.0.0.1:8000/health/live
# Docs:    http://127.0.0.1:8000/docs (requires AI_ENVIRONMENT=development and AI_DEBUG=true)
```

---

## Step 4 — React Native Mobile App

```bash
cd apps/mobile

# Install dependencies
npm install --legacy-peer-deps

# Copy env file
copy ..\..\env.example .env

# Start Expo
npx expo start

# Then press:
# a — Android emulator
# i — iOS simulator (Mac only)
# w — Web browser
# Scan QR code with Expo Go app on your phone
```

---

## Environment Variables

Copy `.env.example` to `.env` in the root and fill in:

```
# Required for local dev (minimum):
POSTGRES_PASSWORD=mediscan_pass
JWT_SECRET=any-string-min-32-characters-here
AZURE_OPENAI_API_KEY=         # Optional — GPT-4o recommendations
AZURE_STORAGE_CONNECTION_STRING=  # Optional — image storage
```

Azure Storage is optional for local dev — images won't be stored but scans still work.

---

## Full Docker Stack (Optional)

If you want everything in Docker:

```bash
docker-compose up -d
# API:       http://localhost:5000
# AI Server: http://localhost:8000
# pgAdmin:   http://localhost:5050 (with --profile tools)
```

---

## Model Files

AI models are NOT included in the repo (too large for GitHub).

For development, routers use **color/geometric analysis fallbacks** automatically when `.pt` files are missing — so you can test all endpoints without trained models.

To train models:
```bash
cd ai-server
python training/train_anemia.py --data_dir ./datasets/anemia
python training/train_skin.py   --data_dir ./datasets/ham10000
```

See `docs/TRAINING_GUIDE.md` for dataset download instructions.
