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
# Expected: 403 Research input is not enabled
```

With the synthetic header but no checkpoint configured:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8000/api/v1/research/wound/segment -H 'Authorization: Bearer <AI_API_KEY>' -H 'X-Research-Input: synthetic' -F 'image=@synthetic.png'
# Expected: 503 Research model unavailable
```

The skin triage and five-class endpoints require a model and fail closed:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: Bearer <AI_API_KEY>' -F 'image=@synthetic.png' http://127.0.0.1:8000/api/v1/research/skin/triage
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: Bearer <AI_API_KEY>' -H 'X-Research-Input: synthetic' -F 'image=@synthetic.png' http://127.0.0.1:8000/api/v1/research/skin/five-class
curl -sS -o /dev/null -w '%{http_code}\n' -X POST -H 'Authorization: Bearer <AI_API_KEY>' -H 'X-Research-Input: synthetic' -F 'image=@synthetic.png' http://127.0.0.1:8000/api/v1/research/anemia/conjunctiva-roi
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

## Development model tests

Use the existing **Medical Scans** screen. Ordinary capture and upload still save a fixed inconclusive preview. These separate tests use the same gallery, photo review and authenticated API client. They bypass scan creation, storage, advice and reminders.

### Local services

Use the integrated `Bilal` checkout. Install the Level 1 dependencies. Set process variables in private terminals. Use a generated secret of at least 32 random bytes encoded as hex for both `AI_API_KEY` and `AiServer__ApiKey`. Keep it off the phone. Use a separate random `Jwt__Secret` of at least 64 characters on the gateway. Never commit settings, credentials, examples or weights.

Provision only approved private checkpoint copies. Check each file with `Get-FileHash -Algorithm SHA256 -LiteralPath $file`. Give FastAPI the path to the file on its own host. The skin loader pins the digest in code. Set the other two digest variables to the values below, never to an arbitrary download's digest.

| App module | FastAPI path variable | SHA-256 variable and expected digest | Gateway switch |
|---|---|---|---|
| Skin Disease | `AI_FIVE_CLASS_SKIN_CHECKPOINT_PATH` | Built in · `7af984d23d4313eadc7f2527d606585123f7ff4f4ee6563e6e74c3e6de3c47c4` | `Research__FiveClassDemo=true` |
| Anemia Detection | `AI_ANEMIA_CONJUNCTIVA_CHECKPOINT_PATH` | `AI_ANEMIA_CONJUNCTIVA_CHECKPOINT_SHA256` · `8f2eca0af12acccb6836b795b90eeb10230f064fde98f1e1aa800e46b9e320c4` | `Research__ConjunctivaDemo=true` |
| Wound Measurement | `AI_WOUND_CHECKPOINT_PATH` | `AI_WOUND_CHECKPOINT_SHA256` · `96a7227786b854b335e2b46c5c0ccb5b2ac4b53342218cb7aa0e7d2408b6b67a` | `Research__WoundDemo=true` |

1. In `ai-server` set `AI_ENVIRONMENT=development` and `AI_DEBUG=false`. Run `python -m uvicorn main:app --host 127.0.0.1 --port 8000` in the project environment. With the private bearer key, check `/health` → `skin_five_class_research.ready` and the two segmentation status routes above. A missing or mismatched checkpoint leaves that model unavailable.
2. At the root set `ASPNETCORE_ENVIRONMENT=Development`, `AiServer__Url=http://127.0.0.1:8000` and the required gateway switches. Use an existing local Admin account. For a fresh local database, run `dotnet run --project backend/MediScan.API --no-launch-profile -- --initialize-database` and follow the [administrator provisioning instructions](OPERATIONS_RUNBOOK.md) before starting the gateway. Run `dotnet run --project backend/MediScan.API --no-launch-profile -- --urls http://127.0.0.1:5000`.
3. Synthetic testing is the default once a module is enabled. For other images, **first** establish permission for this exact local use, remove identifiers and metadata, and exclude all patient records and reserved evaluation data. Only then set `AI_ALLOW_AUTHORIZED_IMAGES=true` on FastAPI and `Research__AllowAuthorizedImages=true` on the gateway. Restart both. An operator declaration cannot establish consent or detect a mislabelled photo. Use trusted devices and networks, protected temporary storage and no request-body logging, traffic recording or shared debugging sessions. Multipart processing can temporarily buffer files on disk.
4. For Android over USB, authorize the development computer and run `adb reverse tcp:5000 tcp:5000`. From `apps/mobile` set `EXPO_PUBLIC_API_URL=http://127.0.0.1:5000/api/v1` and `EXPO_PUBLIC_RESEARCH_TESTS=true`. Run `npx expo start --clear` and open the development app. For a networked phone use a trusted HTTPS gateway URL ending in `/api/v1`. Plain HTTP over Wi-Fi is blocked for authorized images. Never expose FastAPI to the phone.

### Check the output

Sign in as **Admin**. Choose a module under **Medical Scans**, then **Experimental model test · Admin**. Choose the truthful declaration and a single JPEG, PNG or WebP up to 10 MiB. Check the image and declaration. Tap **Confirm and run model**. Use **Close test** to discard the view. Avoid live auto-capture for these checks.

- **Skin** displays MobileNetV3-Large's top label and five uncalibrated scores. Even unrelated images can receive high scores.
- **Anemia** uses a lower-eyelid photo. The 384 px MobileNetV3-Small U-Net returns mask coverage and padded crop bounds in oriented image pixels, with exclusive right and bottom edges. Poor or fragmented regions can be rejected. No image crop, Hb estimate or binary prediction goes to the app.
- **Wound** displays the 96 px U-Net's foreground count at input resolution and whether the mask is empty, interior or touching the edge. Stage and physical area stay unavailable. The 256 px development candidate is outside this app contract.

Check that history is unchanged and the audit contains the operator, module and declaration event without pixels or predictions. Verify a non-Admin is forbidden and disabling a module denies even Admin. A missing declaration gives 400 at the gateway and 403 at FastAPI. A missing model gives 503. Never change a real input's declaration to work around a refusal. Disable by clearing all research switches and checkpoint variables, restarting both services and restarting Expo without the public flag.

### Compare the same bytes

For an explicitly authorized, metadata-free image, set the private process variable `RESEARCH_IMAGE` to its filename and use Python in the AI environment on the host with both real-input switches enabled. Choose `skin/five-class`, `anemia/conjunctiva-roi?summary=true` or `wound/segment`. Inspect only locally. For synthetic images change the declaration to `synthetic`.

```python
import os
from pathlib import Path
import httpx

route = "skin/five-class"
path = Path(os.environ["RESEARCH_IMAGE"])
mime = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}[path.suffix.lower()]
headers = {"Authorization": "Bearer " + os.environ["AI_API_KEY"], "X-Research-Input": "authorized-research"}
with path.open("rb") as photo:
    response = httpx.post("http://127.0.0.1:8000/api/v1/research/" + route, headers=headers,
                          files={"image": ("input", photo, mime)}, timeout=60, trust_env=False)
if response.status_code == 200:
    result = response.json()
    print({k: result[k] for k in ("top_class", "probabilities", "bbox", "foreground_fraction", "area_px") if k in result})
else:
    print("HTTP", response.status_code)
```

Compare scores multiplied by 100 and rounded to three decimals, or compare the region bounds, mask coverage or pixel count. Phone pickers can recompress photos. Use identical bytes for a strict comparison. A match checks forwarding and formatting. It cannot measure clinical accuracy.

For a repeatable synthetic check without a phone, build Release as above, install mobile dependencies and use Node 22+. Set `MEDISCAN_AI_PYTHON` to the AI interpreter, `MEDISCAN_MOBILE_RESEARCH_SMOKE=1` and `MEDISCAN_DEMO_CHECKPOINT`, `MEDISCAN_ROI_CHECKPOINT`, `MEDISCAN_WOUND_CHECKPOINT` to the three verified paths in order. From the root run `dotnet test backend/MediScan.Tests -c Release --no-build --filter FullyQualifiedName~ResearchWorkflowTests --logger "console;verbosity=detailed"`. This runs the mobile web upload and result code in Node with simulated platform and token storage, real local servers and an isolated database. It checks direct responses, safe rejection and history isolation. Clear the smoke variables afterward.

## Recording method

Record every Level 1–2 command result so the verification is reproducible:

1. Run all commands in a clean checkout of the integrated branch.
2. Record only redacted outcomes, dates, OS and tool versions. Exclude credentials, private paths and per-image outputs.
3. For Level 3, record device/emulator model and OS version, synthetic-only screenshots, and the checklist result for each item.
4. Use this table for the service/API checks:

| Check | Command | Expected result | Result (pass/fail) | Notes |

Suggested columns: check, command, expected, result, notes.
