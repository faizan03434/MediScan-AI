# Manual Verification Guide

This guide defines three levels of verification for the integrated MediScan AI repository. Run all commands from a clean checkout of the integrated branch.

- **Level 1 — automated code checks.** Static and unit tests for the backend, AI server, mobile app and web admin.
- **Level 2 — service and API verification.** Start the stack and probe the public and internal APIs with curl. This level can be run without private checkpoints, datasets or patient data.
- **Level 3 — manual UI and security checks.** On-device and UI checks that require a physical device or emulator.

## Level 1: Automated code checks

### Backend (.NET)

```bash
cd backend
dotnet restore MediScan.sln
dotnet build MediScan.sln -c Release --no-restore
dotnet test MediScan.Tests/MediScan.Tests.csproj -c Release --no-build
```

Postgres-dependent tests are skipped unless a PostgreSQL test environment is configured. Use the environment variables from `.github/workflows/ci-backend.yml`.

### AI server (FastAPI)

```bash
cd ai-server
python -m venv .venv
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m pip install ruff pytest
.venv\Scripts\python -m unittest discover -s tests -v
ruff check . --select E,F,W --ignore E501
```

Syntax check of the core modules:

```bash
cd ai-server
python - <<'PY'
import ast
files = ["main.py", "config.py", "routers/anemia.py", "routers/skin.py",
         "routers/posture.py", "routers/eye.py", "routers/wound.py",
         "routers/tongue.py", "utils/image_utils.py", "utils/response_utils.py",
         "utils/auth_utils.py"]
for f in files:
    ast.parse(open(f, encoding="utf-8").read())
print("All syntax OK")
PY
```

Import check:

```bash
cd ai-server
python -c "import sys; sys.path.insert(0, '.'); from config import get_settings; from utils.response_utils import build_response, DetectionResponse; print('Utils OK')"
```

Focused research tests (wound protocol, calibration and cohort isolation):

```bash
cd ai-server
python -m pytest -q tests/test_wound_research.py tests/test_wound_unet.py tests/test_wound_annotations.py tests/test_preview.py
python -m unittest discover -s tests -p test_calibration_research.py -v
python -m unittest discover -s tests -p test_clinical_cohort_review.py -v
python -m unittest discover -s tests -p test_image_upload_security.py -v
```

### Mobile app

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

### Compose configuration

```bash
docker compose config > /dev/null
```

## Level 2: Service and API verification

Start the local stack from the repository root:

```bash
docker compose up -d --build
```

Wait for the services, then probe the health endpoints:

```bash
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS -H 'Authorization: Bearer <AI_API_KEY>' http://127.0.0.1:8000/health/ready
curl -fsS http://localhost:5000/api/v1/health
curl -fsS http://localhost:5000/api/v1/health/ready
```

`/health/ready` on the AI server requires the API key.

The AI server is published only on host loopback; the API is on port 5000.

Authentication for the internal AI server uses a bearer token. With no key:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/api/v1/models/status
# Expected: 401
```

With a wrong key:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -H 'Authorization: Bearer wrong-key' http://127.0.0.1:8000/api/v1/models/status
# Expected: 401
```

Model readiness (no checkpoint configured, so models stay not configured):

```bash
curl -sS -H 'Authorization: Bearer <AI_API_KEY>' http://127.0.0.1:8000/api/v1/models/status
curl -sS -H 'Authorization: Bearer <AI_API_KEY>' http://127.0.0.1:8000/api/v1/research/wound/status
curl -sS -H 'Authorization: Bearer <AI_API_KEY>' http://127.0.0.1:8000/api/v1/research/anemia/conjunctiva-roi/status
```

Expected: the model status reports the models as not configured; the wound status reports `segmentation_ready: false` with `stage: null`, `stage_status: "unavailable"` and `area_cm2: null`; the conjunctiva ROI status reports `ready: false` with reason `not_configured`.

The wound synthetic demo requires the `X-Research-Input: synthetic` header and a form image field:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8000/api/v1/research/wound/segment -H 'Authorization: Bearer <AI_API_KEY>' -F 'image=@synthetic.png'
# Expected: 403 Synthetic demo input required
```

With the synthetic header but no checkpoint configured:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8000/api/v1/research/wound/segment -H 'Authorization: Bearer <AI_API_KEY>' -H 'X-Research-Input: synthetic' -F 'image=@synthetic.png'
# Expected: 503 Research model unavailable
```

The skin triage and five-class endpoints require a model and fail closed:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: Bearer <AI_API_KEY>' -F 'image=@synthetic.png' http://127.0.0.1:8000/api/v1/research/skin/triage
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: Bearer <AI_API_KEY>' -F 'image=@synthetic.png' http://127.0.0.1:8000/api/v1/research/skin/five-class
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: Bearer <AI_API_KEY>' -F 'image=@synthetic.png' http://127.0.0.1:8000/api/v1/research/anemia/conjunctiva-roi
# All three: expected 503 (model not loaded / not configured)
```

Ordinary scan preview endpoints remain available without any research model and keep returning the fixed inconclusive research preview.

## Level 3: Manual UI and security checks

These checks require a physical device or emulator and are not runnable in the automated environment. Complete them on a device/emulator and record the results.

Mobile app (Expo/React Native):

1. Sign up and sign in; verify the email verification and token refresh flows.
2. Capture or upload a scan for each preview module (skin, anaemia, wound, posture, external eye, tongue, retina/fundus).
3. Confirm the scan result is the fixed inconclusive research preview: no confidence, diagnosis, urgency score or next-scan guidance.
4. Confirm consent is required before a scan is submitted.
5. Confirm the account, sign-out on all devices, and account deletion flows return a status receipt.
6. Confirm OCR (medication and document OCR) runs locally and does not call a cloud OCR service.

Web admin (React/Vite):

1. Sign in through the web session endpoints; confirm HttpOnly cookies and CSRF validation on unsafe requests.
2. Confirm admin-only routes are not available to patient or doctor roles.
3. Confirm the doctor-patient consent boundaries: a doctor sees scan metadata for consented patients only.

Backend and gateway security:

1. Upload a non-image file and an image with an unexpected content type; both must be rejected.
2. Upload an oversized image; the request must be rejected by the size limits.
3. Submit a malformed image; the pipeline must fail closed to the research preview.
4. Confirm the clinical policy gate rejects any upstream response that claims clinical approval.
5. Confirm no secrets are committed: check `git status` and search tracked files for key-like values.

Research demo restrictions (manual):

1. The wound synthetic demo on the gateway requires an Admin JWT and the `X-Research-Input: synthetic` header; a missing header returns HTTP 400.
2. Without a configured checkpoint, the wound demo returns HTTP 503; with a configured checkpoint, only synthetic fixtures are accepted and no research image enters scan history.
3. The conjunctiva ROI endpoint never returns an Hb estimate, anaemia label or medical advice.

## Recording method

Record every Level 1–2 command result so the verification is reproducible:

1. Run all commands in a clean checkout of the integrated branch.
2. Capture stdout/stderr of each command to a single text file (for example `verification.log`) and note the date, OS, and tool versions.
3. For Level 3, record device/emulator model and OS version, screenshots, and the checklist result for each item.
4. Use this table for the service/API checks:

| Check | Command | Expected result | Result (pass/fail) | Notes |

Suggested columns: check, command, expected, result, notes.

## Research API-only testing guidance

Private checkpoints, datasets and patient data are not required for the checks in this guide. The research endpoints can be probed with curl against the internal AI server only:

- Without a valid API key, all endpoints that require authentication return HTTP 401.
- With a valid API key but no checkpoint configured, model readiness endpoints report the models as not configured, and inference endpoints fail closed with HTTP 503.
- `GET /api/v1/research/wound/status` reports `segmentation_ready: false`, `stage: null`, `stage_status: "unavailable"` and `area_cm2: null`.
- `GET /api/v1/research/anemia/conjunctiva-roi/status` reports `ready: false` with reason `not_configured`.
- `POST /api/v1/research/wound/segment` without the `X-Research-Input: synthetic` header returns HTTP 403; with the header but no model it returns HTTP 503.
- `POST /api/v1/research/skin/triage`, `POST /api/v1/research/skin/five-class` and `POST /api/v1/research/anemia/conjunctiva-roi` return HTTP 503 when their models are not loaded.

These probes verify that the research boundary fails closed. They do not load any model, evaluate any dataset, or touch private data.
