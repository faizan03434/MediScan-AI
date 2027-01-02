# Architecture

## Overview

MediScan AI is a multi-component prototype:

- **Mobile app** (`apps/mobile`): Expo/React Native client for patients/users.
- **Web admin** (`apps/web-admin`): React/Vite dashboard for admin operations.
- **Backend API** (`backend/MediScan.API`): ASP.NET Core (.NET 9) gateway for auth, scans, media, doctor/admin flows, and data access.
- **AI server** (`ai-server`): FastAPI service for image normalization, screening preview, OCR, capture guidance, and model status.
- **Database/storage**: SQLite (default local) or PostgreSQL via EF Core; local storage fallback and optional Azure Blob.

## Component responsibilities

### Mobile app
- Collects user input and captures/uploads images.
- Calls backend REST endpoints (`/api/v1/...`) using JWT bearer auth.
- Handles token refresh and secure token storage.
- Displays scan history/results as returned by backend (inconclusive research preview in current clinical policy).

### Web admin
- Uses backend web-auth endpoints (`/api/v1/auth/web/*`).
- Stores session via HttpOnly cookies; sends CSRF token for unsafe requests.
- Provides dashboard/users/scans/audit views.

### Backend API
- Authenticates and authorizes requests.
- Validates uploads and enforces request limits.
- Stores scan records and metadata.
- Calls AI server for normalization/preview/OCR/capture guidance.
- Applies clinical safety policy (inconclusive result path).
- Exposes health/readiness endpoints.

### AI server
- Provides internal endpoints protected by API key (`x-api-key` / bearer as configured).
- Normalizes images and serves preview/model-status/OCR/capture guidance.
- Keeps docs disabled unless development debug mode is explicitly enabled.

## Data flow (scan)

```text
Mobile app
  -> POST /api/v1/scan (multipart image + scanType, JWT)
Backend API
  -> validates auth/rate limit/file
  -> POST /api/v1/images/normalize (internal AI server)
  -> POST /api/v1/detect/{module} (internal AI server preview)
  -> stores sanitized image + scan record (EF Core/storage)
  -> returns scan DTO (safe/inconclusive per policy)
Mobile app
  -> GET /api/v1/scan/{id} / history / compare
```

## Key interfaces

### Backend API routes (selected)
- Auth: `/api/v1/auth/*` (mobile JWT) and `/api/v1/auth/web/*` (admin cookie/CSRF)
- Scans: `/api/v1/scan`, `/api/v1/scan/{id}`, `/api/v1/scan/history`, `/api/v1/scan/recent`, `/api/v1/scan/compare`
- Media: `/api/v1/media/{blobName}`
- Documents OCR: `/api/v1/documents/ocr`
- Capture guidance: `/api/v1/capture/guide`
- Doctor/consent: `/api/v1/doctor/*`
- Admin: `/api/v1/admin/*`
- Health: `/api/v1/health`, `/api/v1/health/ready`

### AI server routes (selected)
- `GET /health/live`, `GET /health/ready`
- `POST /api/v1/images/normalize`
- `POST /api/v1/detect/{module}`
- `POST /api/v1/research/skin/triage`
- `POST /api/v1/capture/{module}`
- `POST /api/v1/documents/ocr`
- `GET /api/v1/models/status`

## Deployment topology (local/dev)

Docker Compose (`docker-compose.yml`) runs Postgres, Redis, API, and AI server. The AI server is published only on host loopback (`127.0.0.1:8000`) while the API uses the internal Docker network (`http://ai-server:8000`).

## Security boundaries

- Public clients talk to backend API only.
- AI server requires internal API key.
- Web admin uses CSRF-protected cookie auth.
- Mobile uses bearer tokens.
- Clinical inference is disabled/fail-closed in app policy.
