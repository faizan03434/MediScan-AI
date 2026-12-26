# APP-6 — Real .NET ↔ FastAPI Cross-Service Integration

Date: 2026-12-26 (local)
Repository: `D:\MediScan\MediScan-AI-research`
Protected original repo (untouched): `D:\MediScan\MediScan-AI`
Branch: `research/skin-experiments`
HEAD before APP-6 commit: `0bdde244d303386ac4217d6593279c2544fd264e` (`fix(authz): separate doctor and admin access boundaries`)

## 1. Baseline and safety checks

- Verified repository root, branch, HEAD, recent commits, and full `git status --short` before editing.
- Confirmed APP-1..APP-5 commits present locally (`3700005`, `cfbde93`, `e735402`, `7d29683`, `7d4f0e9`, `0bdde24`).
- Preserved all existing modified/staged/untracked work (`Untitled2.ipynb` modified; Phase B/C AI-server directories/scripts; historical `research_audit` files; `APP4_1_MOBILE_VERIFICATION.md`; `SCIN_IMAGE_ACQUISITION_REPORT.md`). None modified or staged by APP-6.
- No Git reset/clean/rebase/amend/history rewrite/push. No dependency changes or installs. No SCIN/data/model/taxonomy/preprocessing/calibration/threshold/inference changes.
- `D:\MediScan\MediScan-AI` was only inspected read-only; no tracked diffs and no files modified.

## 2. Actual source contract map (verified from current source)

### FastAPI (actual mounted app: `ai-server/main.py`)

| Contract | Verified source |
|---|---|
| App startup | `main.py` lifespan validates runtime settings, creates `models_dir`, builds `SkinInferenceService` from `os.getenv("SKIN_MODEL_VERSION")` / `settings.skin_model_version`, calls `load()`, stores in `app.state.skin_inference` |
| Health liveness | `GET /health/live` (unauthenticated) returns `{"status":"running","clinical_inference_enabled":false}` |
| Readiness | `GET /health/ready` (Bearer required) returns 200/503 from `skin_service.readiness_status()`; includes `clinical_approved=false`, `loaded_members` |
| Normalize route | `POST /api/v1/images/normalize`, multipart field `image` (`UploadFile`), `Depends(verify_api_key)` |
| Normalize auth | `Authorization: Bearer <AI_API_KEY>` via `utils/auth_utils.verify_api_key`; constant-time compare; 401 on missing/wrong scheme/wrong key with `WWW-Authenticate: Bearer`, body `Invalid or missing API key.` |
| Normalize input | Allowed `image/jpeg`, `image/png`, `image/webp` (415 otherwise); `MAX_INPUT = 10 MiB` read bound (413 over); decode limits `MAX_DECODED_PIXELS = 20_000_000`, `MAX_IMAGE_EDGE = 10_000`, allowed formats JPEG/PNG/WebP, single frame (`utils/image_utils.pil_from_bytes`) |
| Normalize output | PNG via `BoundedOutput` (`MAX_OUTPUT = 15 MiB`, 413 over); `200 image/png` with `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`; invalid/corrupt bytes -> 400 `Invalid image format.`; disguised unsupported format (e.g. GIF bytes as PNG) -> 415 |
| Preview route | `POST /api/v1/detect/{module}`, multipart field `image` (`UploadFile`), `Depends(verify_api_key)` |
| Preview modules | `MODULES = {"anemia","skin","posture","eye","wound","tongue","retina"}`; unknown module -> 404 |
| Preview input/errors | Same allowed content types (415); read `max_image_size_mb * 1024 * 1024 + 1` (default 10 MiB -> 413 over); decode failure (including pixel/edge/disguised) caught and mapped to 422 `Image could not be decoded` |
| Preview success schema | `DetectionResponse` (`utils/response_utils.py`): `result: str`, `confidence: float`, `details: dict|None`, `recommendation: str|None`, `next_scan_days: int|None`, `disclaimer: str` (default disclaimer text) |
| Preview current-release body | `result="Inconclusive — clinical model not validated"`, `confidence=0`, `details={"module":module,"mode":"research_preview","clinical_inference":false,"width":...,"height":...,"comparison_eligible":false,"expected_image_modality":"fundus" if retina else "external_photo","image_modality_verified":false}`, fixed non-diagnostic recommendation, `next_scan_days=null`; no `clinical_approved` field in response (posture confirmed by fixed response/tests) |
| Legacy diagnostic routers | Not mounted in `main.py`; only `capture_guidance`, `image_storage`, `screening_preview`, `research_skin`, `document_ocr`, `model_status` routers included |

### .NET services (verified from current source)

| Contract | Verified source |
|---|---|
| AI client config | `AiInferenceService` reads `AiServer:Url` and `AiServer:ApiKey`; `Program.cs` registers typed client with `Timeout = 60s` |
| AI endpoint map | `/api/v1/detect/anemia`, `/skin`, `/posture`, `/eye`, `/wound`, `/tongue`, `/retina` for the seven `ScanType` values |
| AI request | Multipart `image` with declared content type; `Authorization: Bearer <apiKey>`; internal deadline 45s; `ResponseHeadersRead`; bounded 64 KiB response parse; strict JSON contract (`result` non-empty <=256 chars, numeric finite `confidence` in [0,1], object `details`, optional matching `details.module`); JSON/shape violation -> `HttpRequestException("Image service returned invalid metadata.")` / contract message |
| AI policy gate | `AiInferenceService` calls `ClinicalScanPolicy.Resolve(candidate, scanType)` once; `ScanService` applies `ClinicalScanPolicy.Resolve` to upstream result before persistence; only policy-compatible upstream values survive; anything else fails closed to current release abstention |
| Normalize client | `SanitizedImageStorageService` uploads bounded <=10 MiB stream as multipart `image` to `{AiServer:Url}/api/v1/images/normalize` with Bearer `AiServer:ApiKey`; internal deadline 30s; 400/413/415/422 mapped to safe `ArgumentException`; `EnsureSuccessStatusCode()` for auth/upstream failure; requires response `image/png`, bounded <=15 MiB body, PNG 8-byte signature; stores only normalized bytes via inner storage; never falls back to raw upload |
| Normalize client registration | `Program.cs` `image-storage` HttpClient timeout 30s; wrapped in `AccountStorageService` with owner row lock/transaction and `StoredMedia` inventory/compensation |
| Scan orchestration | `ScanController` validates auth/type/content-type/size (10 MiB request limit), calls `ScanService`; `ScanService` persists Processing record, uploads via `AccountStorageService -> SanitizedImageStorageService`, runs AI, applies policy, persists Completed; on any failure marks Failed, clears `CompletedAt`, `DetectionResult`, `ConfidenceScore`, `DetectionDetails`, `AiRecommendation`, `NextScanRecommendation`, `NextScanDate`, writes fixed safe audit code (`processing_timeout` for `OperationCanceledException`, otherwise `scan_processing_failed`) |

## 3. Real local FastAPI test harness (`FastAiServerFixture`)

- Starts the actual installed app with existing venv Python:
  `D:\MediScan\MediScan-AI-research\ai-server\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port <ephemeral> --log-level warning`
- No reload, no external bind, no package installation. Verified `.venv` contains Uvicorn before writing harness.
- Dynamic free port chosen by binding a `TcpListener` on `127.0.0.1:0` and closing it before launch.
- Startup readiness polls actual `GET /health/live` on loopback until HTTP 200 (90s bound); early process exit or timeout fails with bounded captured output (test key redacted; max 500 chars/line and 8k total).
- `SKIN_MODEL_VERSION=app6-disabled` and `SKIN_MODEL_MODE=app6-disabled` are passed through the existing configuration mechanism (`main.py` env read / `SkinInferenceService`) so the research skin triage service reports `invalid_configuration` and loads no checkpoint. `AI_MODELS_DIR` points at a fixture-owned temp directory, which is deleted after the run. `AI_ENVIRONMENT=development`, `AI_DEBUG=false`. No production `.env` or secrets are read/written by the harness.
- Test-only API key is generated at runtime with `RandomNumberGenerator.GetBytes(32)` (64 hex chars) and passed only through child env `AI_API_KEY` and in-process `AiServer:ApiKey` configuration. It is never written to disk, logs, reports, or failure assertions; `AssertNoSecret` gives generic failure text; captured child output redacts it.
- The fixture is an xUnit `IClassFixture` shared by all real-HTTP tests (one FastAPI process for the test class). Cleanup handles both normal teardown and startup failure: kills only the exact child process tree it started (`Kill(entireProcessTree: true)`), waits/disposes it, and removes only its own temp directory.
- A stale test-server process set left by an earlier interrupted run was identified by exact fixture command line/loopback ephemeral port and stopped; no unrelated Python or SCIN processes were touched. Post-run checks confirmed zero uvicorn test servers and zero `mediscan-app6-*` temp dirs remaining.
- No checkpoint/model loaded or invoked: `/health/ready` returns 503 with `ready=false`, `clinical_approved=false`, `loaded_members=[]`; preview/normalize routes return fixed responses without touching `app.state.skin_inference`.

## 4. Synthetic fixtures used (no dataset/patient data)

All images are generated in memory:
- 1×1 red PNG base64 bytes (valid synthetic PNG for normalize/detect/orchestration).
- 1×1 GIF base64 bytes (valid gadget only for disguised-format rejection as PNG).
- `PngWithDimensions(width,height)`: copies synthetic PNG and rewrites IHDR width/height with recomputed CRC32:
  - `10000 × 2001` = 20,010,000 pixels > `MAX_DECODED_PIXELS` (pixel budget).
  - `10001 × 1` -> edge > `MAX_IMAGE_EDGE` (edge budget).
- `10 MiB + 1` byte buffer with PNG prefix for oversize upload rejection.
- UTF-8 marker bytes `private-synthetic-marker` for corrupt-image rejection and non-disclosure assertions.
- Disposable in-memory SQLite + per-test temp root (`mediscan-app6-*`) for integrated scan lifecycle; temp root deleted in `DisposeAsync`.

## 5. Real HTTP requests exercised

Actual `HttpClient` requests to `http://127.0.0.1:<ephemeral>`:

### Normalization endpoint (`POST /api/v1/images/normalize`)
- Valid PNG with correct Bearer key -> 200, `image/png`, `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, PNG signature bytes.
- Missing key -> 401, no key in body.
- Invalid key (runtime-generated wrong key) -> 401, neither key in body.
- Unsupported declared media type `image/gif` -> 415.
- Disguised GIF bytes declared `image/png` -> 415, no raw marker in body.
- Corrupt bytes -> 400, body does not echo marker.
- Pixel-budget PNG (`10000×2001`) -> 413, body mentions resolution limit.
- Edge-budget PNG (`10001×1`) -> 413.
- Oversized 10 MiB + 1 PNG -> 413.

### Preview endpoint (`POST /api/v1/detect/{module}`)
- All supported mounted modules: `anemia`, `skin`, `posture`, `eye`, `wound`, `tongue`, `retina` -> 200; exact current-release `Inconclusive — clinical model not validated`, `confidence=0`, `next_scan_days=null`, `details.clinical_inference=false`, no `clinical_approved=true` (field absent), `details.module` matches route, `details.mode=research_preview`, no key leaked.
- Same seven modules through real .NET `AiInferenceService.RunInferenceAsync` -> parses JSON, passes `ClinicalScanPolicy.Resolve`, returns policy-safe result (exact abstention text, `ConfidenceScore=0f`, `NextScanDays=null`, `clinical_inference=false`, matching module/mode).
- Missing key -> 401; wrong key -> 401 (no key disclosure); unknown module `not-a-module` -> 404; unsupported content type -> 415; corrupt image -> 422 (marker not echoed); disguised GIF as PNG -> 422; pixel-budget image -> 422 (existing preview fail-closed behavior preserved).

### .NET client/auth/health edge cases
- `AiInferenceService` with runtime wrong key against real FastAPI -> `HttpRequestException` (401), exception message contains neither key.
- `SanitizedImageStorageService` via controller with wrong key -> upload fails closed (401 -> `HttpRequestException`), scan marked Failed with all result/confidence/recommendation/completion fields null, no raw or normalized files stored, no `StoredMedia` row, audit `scan_processing_failed` with no key disclosure.
- Real normalization succeeds then AI call uses wrong key -> `HttpRequestException`, scan marked Failed with all result fields cleared, normalized file only, `StoredMedia` owner row matches, audit fixed safe code, owner `GetScan` returns safe failed representation.
- Real normalization succeeds then AI call hangs on controlled local TCP stub with 1s HttpClient timeout -> `OperationCanceledException`, scan marked Failed with all result fields cleared, audit code `processing_timeout`, owner detail safe.
- Real AI endpoint `/health/ready` with test key -> 503, `ready=false`, `clinical_approved=false`, `loaded_members=[]`, no key in body.
- Controlled local TCP stubs (kept separate from real FastAPI proof): closed localhost port -> AI transport unavailable throws safely; hanging listener with 2s HttpClient timeout -> `OperationCanceledException` with no key; fixed HTTP response with malformed JSON -> `HttpRequestException("Image service returned invalid metadata.")`, body marker not echoed, key not disclosed.
- Existing APP-4 `SanitizedStorageTests` controlled-handler cases (malformed/non-PNG normalization payloads, failure statuses never fall back to raw storage) remain passing as part of full backend suite.

### Integrated lifecycle (`ScanController -> ScanService -> AccountStorageService -> SanitizedImageStorageService -> real FastAPI normalize -> AiInferenceService -> real FastAPI detect -> ClinicalScanPolicy -> SQLite`)
- `[Theory]` for all three proposal branches: `SkinDisease/skin`, `Anemia/anemia`, `Wound/wound`.
- Valid synthetic upload completes: `Status=Completed`, result is exact abstention text, `ConfidenceScore=null`, `NextScanRecommendation=null`, `NextScanDate=null`, `DetectionDetails` has `clinical_inference=false` and matching module, stored file is normalized PNG signature, history/detail consistent and policy-safe.
- Failure paths listed above cover normalization failure, AI auth failure after normalization, and AI timeout after normalization; no unsafe partial successful result or raw fallback.
- Audit behavior unchanged: success `Scan.Create` with fixed fields, failure fixed safe error code with no exception detail/secret.

## 6. Test results

### Focused real cross-service integration
Command:
`dotnet test backend/MediScan.Tests/MediScan.Tests.csproj -c Release --no-restore --filter "FullyQualifiedName~RealAiServerIntegrationTests" --logger "console;verbosity=minimal"`
Result: **PASS — 28 passed, 0 failed, 0 skipped, total 28** (duration ~16 s, `MediScan.Tests.dll net9.0`).

### Full backend suite
Command:
`dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-restore --logger "console;verbosity=minimal"`
Result: **PASS — 223 passed, 0 failed, 5 skipped, total 228** (duration ~25 s).
Skipped (5, opt-in Postgres; `MEDISCAN_TEST_POSTGRES` unset, **not claimed passed**):
`PostgresIntegrationTests.ConcurrentSelfDemotionsCannotRemoveBothAdministrators`, `CentralOtpSurvivesInstancesAndSharesFailureAndResendBudgets`, `ConcurrentCentralOtpClientsCannotDoubleIssueOrConsume`, `FreshProductionSchemaMigratesAndRoundTripsActualProviderTypes`, `ConcurrentRefreshClientsCanConsumeBearerOnlyOnce`.

### Full AI-server suite
Command (from `ai-server`):
`.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`
Result: **PASS — 206 passed, 1 skipped, 10 warnings** (293.15 s).
Skip is the existing environment-dependent symlink test; warnings are pre-existing pytest-asyncio/Starlette/Pydantic/sklearn deprecation warnings. No new AI-server source changes.

### Existing mobile scripts (no mobile source change; still executed)
From `apps/mobile`:
- `node scripts/test-session-security.cjs` — PASS (exit 0)
- `node scripts/test-capture-stability.cjs` — PASS (exit 0)
- `node scripts/test-notification-privacy.cjs` — PASS (exit 0)
- `node scripts/test-doctor-metadata-only.cjs` — PASS (exit 0)
- `node scripts/test-compare-policy.cjs` — PASS (exit 0)

## 7. Gaps, limitations, and notes

- No `WebApplicationFactory`/TestServer package exists in the test project; controller is called directly with an authenticated owner `ClaimsPrincipal`, matching the APP-4 approach. ASP.NET HTTP middleware/auth wiring itself is not re-hosted here; full-stack HTTP boundary is covered on the actual outbound .NET `HttpClient` services to actual FastAPI process.
- The FastAPI research skin triage service is disabled via existing configuration env for this harness so no checkpoint is loaded; therefore APP-6 proves preview/normalize do not depend on or invoke a model, not that a default startup with model loading enabled is lightweight. `/health/ready` explicitly reports not loaded.
- Default FastAPI preview maps decode/pixel/edge failures to 422 while normalize returns 413/400/415/401 per route; existing behavior was preserved and asserted, not changed.
- No live database/PostgreSQL, patient data, SCIN data, external APIs, or real medical images were used. Postgres opt-in tests remain skipped.
- Malformed/unsafe response parser edge cases that real FastAPI cannot emit are tested with separate local controlled TCP/HTTP stubs and existing `SanitizedStorageTests`, clearly separated from real FastAPI transport proofs.
- No production source defect was demonstrated; no production code was changed. No dependency versions/installations changed.

## 8. Confirmations

- Clinical inference remains disabled; `clinical_inference=false`; `clinical_approved=false` posture preserved; `ClinicalScanPolicy` unchanged as single release gate; patient results remain inconclusive abstention with no fabrications.
- All three proposal branches (`skin`, `anemia`, `wound`) remain in scope and were exercised end-to-end over real HTTP.
- No model/checkpoint/weight, taxonomy, preprocessing, calibration, threshold, class-order, or inference code changes.
- No mobile Bearer auth changes; no web-admin cookie/CSRF auth changes; Doctor/Admin role separation, APP-3 consent rules, doctor metadata-only privacy, owner-only media access unchanged.
- SCIN data/manifests/downloader/finalizer, protected original repo `D:\MediScan\MediScan-AI`, and unrelated research work (including `Untitled2.ipynb`, Phase B/C files, historical reports) were untouched.
- APP-6 files for commit: `backend/MediScan.Tests/RealAiServerIntegrationTests.cs` and `research_audit/skin_2026-12-22/APP6_CROSS_SERVICE_INTEGRATION.md`. Commit message: `test(integration): verify backend and AI service contracts`.
