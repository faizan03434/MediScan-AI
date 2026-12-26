# APP-4 — Patient Scan Lifecycle Integration and Reliability

Date: 2026-12-25 (local)
Branch: `research/skin-experiments`
HEAD before APP-4 commit: `7d29683014a0e45d8899b56027d7eeae1b96e0b0` (`fix(admin): report filtered audit pagination totals`)

## Scope and constraints

- APP-4 was resumed from the existing partial working tree (no restart, no unrelated-file overwrite/revert).
- No changes were made to `D:\MediScan\MediScan-AI` (protected original repo).
- No SCIN downloader/finalizer was modified, restarted, stopped, duplicated, or troubleshot. No SCIN raw images/restricted manifests/row-level records were accessed.
- No model weights, checkpoints, manifests, class ordering, taxonomy, preprocessing, calibration, or thresholds were modified. No model training.
- No dependencies installed/upgraded.
- No secrets, patient records, or sensitive image information are included in this report.
- Pre-existing unrelated work was preserved: `Untitled2.ipynb`, Phase B/C AI-server work (`ai-server/dataset_engineering/`, `evaluation/`, `research_contracts.py`, `schemas/`, Phase B/C scripts/tests), and existing historical research reports under `research_audit/skin_2026-12-22/`.

## Actual end-to-end request path (verified)

1. **Mobile capture/review/upload** (`apps/mobile/src/app/scan/[type].tsx`, `services/scanService.ts`, `utils/upload.ts`): user consents, captures/selects photo, reviews locally, then submits multipart `FormData` (`scanType`, `image`) to `POST /api/v1/scan` via authenticated Axios client (`services/api.ts`, Bearer token + refresh flow). Mobile upload uses platform-appropriate file/blob; local review does not upload until explicit submit.
2. **API auth/validation boundary** (`backend/MediScan.API/Controllers/ScanController.cs`): `[Authorize]` controller; `[RequestSizeLimit(10 * 1024 * 1024)]` on `POST`; validates `scanType` enum, image presence/non-empty, allowed MIME (`image/jpeg|png|webp`), and size <= 10 MB; reads stream and calls `IScanService.CreateScanAsync`.
3. **Scan orchestration** (`backend/MediScan.Core/Services/ScanService.cs`): creates `ScanRecord` with `Processing`, saves; uploads/sanitizes image through `IStorageService`; resets stream; runs `IAiInferenceService.RunInferenceAsync`; resolves result through `ClinicalScanPolicy.Resolve(...)` (single release gate); persists completed safe fields/audit on success; on exception marks `Failed`, clears completion/result fields, persists failure + audit code (`processing_timeout` for `OperationCanceledException`, else `scan_processing_failed`), rethrows.
4. **Account-owned storage/sanitization** (`backend/MediScan.API/Services/AccountStorageService.cs`, `backend/MediScan.Infra/External/SanitizedImageStorageService.cs`, `backend/MediScan.Infra/Storage/LocalStorageService.cs`): AccountStorageService requires active owner and `scans/<userId>`/`prescriptions/<userId>` folder, holds owner-row update lock in transaction, records `StoredMedia`, compensates by deleting stored blob on DB failure. SanitizedImageStorageService validates MIME, bounds input (10 MB), posts to FastAPI `/api/v1/images/normalize` with internal Bearer key, requires 200 + `image/png` + PNG signature, bounds normalized output (15 MB), stores only normalized PNG under owner folder, returns owner-only media URL (`/api/v1/media/{blobName}`); processor 400/413/415/422 becomes `ArgumentException` (no raw fallback).
5. **FastAPI normalize contract** (`ai-server/routers/image_storage.py`, `utils/image_utils.py`): requires internal API key; accepts only JPEG/PNG/WebP; enforces max input bytes, decoded pixel/edge budgets, single still image; decodes with Pillow (`exif_transpose`, RGB), strips metadata, re-encodes PNG; returns `image/png` with `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`; invalid format -> 400, oversized/resolution -> 413, bad MIME/animated/unsupported -> 415.
6. **FastAPI patient preview route** (`ai-server/main.py`, `routers/screening_preview.py`): mounted route is `POST /api/v1/detect/{module}` (modules include anemia/skin/posture/eye/wound/tongue/retina). Legacy per-disease routers exist as files but are not mounted by `main.py`. Route requires internal API key, validates MIME/size, decodes image, returns fixed safe abstention response: `Inconclusive — clinical model not validated`, confidence 0, `clinical_inference=false`, `comparison_eligible=false`, modality metadata, no diagnosis/severity/medicine recommendation, `next_scan_days=null`.
7. **.NET AI inference client** (`backend/MediScan.Infra/External/AiInferenceService.cs`): posts multipart image to configured AI server detect endpoint with internal Bearer key; 45s timeout; reads bounded response (64 KB, streamed); strictly parses JSON contract (`result` string, numeric confidence 0..1, `details` object, optional recommendation, optional next_scan_days) and enforces module match; then applies `ClinicalScanPolicy.Resolve` before returning.
8. **Clinical release gate** (`backend/MediScan.Core/Services/ClinicalScanPolicy.cs`): single gate. Policy-compatible result is preserved only when it matches the release-safe abstention shape (same detection text, zero confidence, no next-scan guidance, details not claiming clinical approval). Any malformed/unsafe/upstream clinical claim fails closed to `ForCurrentRelease(scanType)`.
9. **Persistence/DTO/audit**: completed scans store policy-safe result, null confidence/next-scan fields, safe details/recommendation, image URL/blob name, timestamps. `MapToDto` returns policy-safe values for completed scans; failed scans return `Photo processing failed` with no confidence/next-scan; processing returns `Processing photo`. Audit logs are metadata-only (`Scan.Create` success/failure, `Scan.Read/HistoryRead/RecentRead/CompareRead/Delete`, `Media.Read`); failure audit stores stable code (`processing_timeout` / `scan_processing_failed`), not upstream payload.
10. **Read/compare/media** (`ScanController`/`ScanService`/`MediaController.cs`): history/recent/detail/compare/delete are owner-scoped queries (`UserId` filter). Compare requires two different owned scans of same type and returns newer scan DTO with comparison JSON (`ClinicalComparisonAvailable=false`, `ClinicalInference=false`, null confidences). Media endpoint serves only owned scan/prescription blob names, detects MIME by signature, sets `Cache-Control: no-store`, audits successful reads. Cross-user/non-owned media returns NotFound; no media read audit for denied access (existing behavior, covered).

## Defects found / fixes applied

1. **Failed scan persistence could retain unsafe/completion metadata (backend, fixed).**
   - Evidence: `ScanService.CreateScanAsync` set `Status=Failed` in catch but did not clear `CompletedAt`/result fields before saving; a completion-save failure after `scan.CompletedAt`/AI result assignment could leave completion metadata/result fields on a failed record.
   - Fix: in catch, before failure save, clear `CompletedAt`, `DetectionResult`, `ConfidenceScore`, `DetectionDetails`, `AiRecommendation`, `NextScanRecommendation`, `NextScanDate`.
   - File/symbol: `backend/MediScan.Core/Services/ScanService.cs` (`ScanService.CreateScanAsync` catch block).

2. **Mobile compare screen could fabricate a clinical trend/confidence difference (mobile, fixed/hardened).**
   - Evidence: previous compare UI computed a “Model output difference” from `confidenceScore ?? 0` and presented it as a trend-like comparison. For the active abstention release, confidence 0 is a policy sentinel (and DTO maps confidence to null), not a real model confidence.
   - Fix: removed trend delta/fabricated confidence math and “Model output difference” display; kept photo-history interval and owner image comparison; added explicit “Clinical change not assessed / photo history only / no diagnosis” messaging; confidence row now renders only when both confidence values are non-null and > 0 (defensive against sentinel 0); disclaimer updated to non-clinical language.
   - Files: `apps/mobile/src/app/compare/[scanId].tsx`, `apps/mobile/scripts/test-compare-policy.cjs`.

3. **APP-4 integration/regression coverage gaps (tests added, no production behavior change).**
   - Added missing end-to-end controller→service→storage/sanitizer→AI client→DB/media assertions and mounted FastAPI normalize/preview contract assertions (see coverage below).

No other concrete lifecycle defect was evidenced. Existing behaviors retained intentionally: failed upload after AI/storage failure keeps stored sanitized photo/blob reference (current contract); `MediaController` does not audit denied reads; preview route maps decode/pixel errors to 422 fail-closed (existing tests/behavior).

## Files changed for APP-4

Source:
- `backend/MediScan.Core/Services/ScanService.cs`
- `apps/mobile/src/app/compare/[scanId].tsx`

Tests/scripts:
- `backend/MediScan.Tests/ScanLifecycleIntegrationTests.cs` (new)
- `ai-server/tests/test_image_storage.py`
- `ai-server/tests/test_preview.py`
- `apps/mobile/scripts/test-compare-policy.cjs` (new)

Report:
- `research_audit/skin_2026-12-22/APP4_SCAN_LIFECYCLE_INTEGRATION.md` (this file)

## Regression coverage added

### Backend (`backend/MediScan.Tests/ScanLifecycleIntegrationTests.cs`)
New integration tests (real `ScanController` + `ScanService` + `AccountStorageService` + `SanitizedImageStorageService` + `LocalStorageService` + real `AiInferenceService`; disposable SQLite in-memory; temp storage; mock HTTP for AI server boundary only; synthetic bytes only):
- Valid authenticated upload stores only normalized PNG, uses internal auth header, calls normalize+detect routes, persists policy-safe completed result, writes Scan.Create audit, serves owner media with no-store + PNG, and leaves no raw bytes on disk.
- Owner detail/history/recent/compare remain consistent and policy-safe; compare payload has `ClinicalComparisonAvailable=false`, `ClinicalInference=false`, null confidences, no fabricated confidence delta.
- Cross-user detail/history/recent/compare/delete/media denied; no cross-user media bytes served; no denied media audit entry.
- Owner delete soft-deletes and hides detail/history/recent/media.
- Controller validation rejects missing/empty image, undefined scan type, unsupported MIME (including GIF/text/html/SVG), and oversized image before service call.
- Submit endpoint metadata: `[Authorize]`, no `[AllowAnonymous]`, route, POST, `RequestSizeLimit(10 MB)`, form binding present.
- Disguised/unsupported image sanitization failure (normalizer 415) -> no raw storage, no detect call, scan Failed with cleared fields, failure audit code only.
- Raw storage failure -> failed scan, no StoredMedia/file, no detect call.
- AI unavailable -> failed scan, stable audit code, no upstream error detail leaked.
- AI timeout (`TaskCanceledException`) -> failed scan with `processing_timeout` audit code.
- Malformed/wrong-task AI response -> failed scan, no private marker leak in audit.
- Unsafe upstream prediction (`clinical_inference=true`, clinical-approved/diagnosis/drug text) is stored/returned as policy abstention; detail/history/recent remain policy-safe.
- Completion persistence failure (second SaveChanges throws) clears completion/result fields and marks scan Failed with failure audit; stored image reference remains (existing contract).
- Initial persistence failure prevents storage/AI/audit/media writes.
- Repeated identical submission creates distinct scans/blobs/audits under existing contract (no idempotency invented).

### AI server (mounted FastAPI tests)
`ai-server/tests/test_image_storage.py` additions:
- mounted `/api/v1/images/normalize` rejects unsupported MIME (415), disguised GIF-as-PNG (415), corrupt bytes (400 with stable detail, no private marker leak).
- mounted normalize enforces pixel/edge budgets (413) via `MAX_DECODED_PIXELS`/`MAX_IMAGE_EDGE`.
- existing normalize success assertions strengthened for `content-type: image/png` and `X-Content-Type-Options: nosniff` (no-store already covered).

`ai-server/tests/test_preview.py` additions:
- mounted `/api/v1/detect/{module}` rejects unsupported MIME (415) and oversized input (413, patched settings).
- mounted preview pixel/edge decode-limit failures fail closed (422) with no clinical output.

### Mobile
`apps/mobile/scripts/test-compare-policy.cjs` (new):
- static regression assertions: no `confidenceScore ?? 0`, no “Model output difference”, no confidence-delta vars, no fabricated decimal trend, compare states “Clinical change not assessed” / photo-history-only scope / no diagnosis, and confidence row requires explicit non-null and > 0 values (policy sentinel 0 cannot be shown as a percentage).

## Test/build results (exact)

### Focused
- Backend: `dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-restore --filter "FullyQualifiedName~ScanLifecycleIntegrationTests" --logger "console;verbosity=minimal"`
  - Result: **Passed 17, Failed 0, Skipped 0, Total 17** (Duration 5 s)
- AI server (`ai-server`): `.\.venv\Scripts\python.exe -m pytest tests/test_image_storage.py tests/test_preview.py -q -p no:cacheprovider`
  - Result: **12 passed, 2 warnings in 3.81s** (existing pytest-asyncio loop-scope deprecation warning; existing Starlette/Pydantic deprecation warnings)

### Full
- Backend: `dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-restore --logger "console;verbosity=minimal"`
  - Result: **Passed 193, Failed 0, Skipped 5, Total 198, Duration 12 s** (`MediScan.Tests.dll net9.0`)
  - Skipped (5, opt-in Postgres): `PostgresIntegrationTests.ConcurrentSelfDemotionsCannotRemoveBothAdministrators`, `CentralOtpSurvivesInstancesAndSharesFailureAndResendBudgets`, `ConcurrentCentralOtpClientsCannotDoubleIssueOrConsume`, `FreshProductionSchemaMigratesAndRoundTripsActualProviderTypes`, `ConcurrentRefreshClientsCanConsumeBearerOnlyOnce`. `MEDISCAN_TEST_POSTGRES` was unset; these were **not passed**.
- AI server (`ai-server`): `.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`
  - Result: **206 passed, 1 skipped, 10 warnings in 127.24s (0:02:07)**
  - Skipped (1): `tests/test_phasec_dataset_engineering.py:804` `test_symlink_image_path_is_rejected_when_supported` — conditional `skipTest` when symbolic links unavailable on platform.
  - Warnings: existing pytest-asyncio loop-scope deprecation, Starlette `anyio.abc.BlockingPortal` deprecation, Pydantic class-based config deprecation, SciPy/ sklearn L-BFGS-B `disp/iprint` deprecation notices from existing research-improvement tests.

### Mobile scripts (existing required + new compare)
From `apps/mobile`:
- `node scripts\test-session-security.cjs` — **FAIL (exit 1)**: `Error: Cannot find module 'typescript'` (environment limitation; `apps/mobile/node_modules` absent).
- `node scripts\test-capture-stability.cjs` — **FAIL (exit 1)**: `Error: Cannot find module 'typescript'` (same limitation).
- `node scripts\test-notification-privacy.cjs` — **FAIL (exit 1)**: `Error: Cannot find module 'typescript'` (same limitation).
- `node scripts\test-doctor-metadata-only.cjs` — **PASS (exit 0)**: `PASS: doctor screens are metadata-only, no owner-media fetches, and empty explicit scan-type selections are blocked`.
- `node scripts\test-compare-policy.cjs` — **PASS (exit 0)**: `PASS: compare screen preserves null confidence and does not fabricate a clinical trend`.

Mobile limitations (documented): `apps/mobile/node_modules` is absent; no packages were installed. TypeScript/Expo compilation, Metro bundling, and device/emulator runtime checks were not run. The 3 TS-dependent static scripts could not execute in this environment because the `typescript` runtime module is unavailable outside `node_modules`; the two plain-Node static scripts passed.

## Security / ownership findings

- Auth/ownership: scan controller remains `[Authorize]`; no anonymous endpoints added. Scan read/history/recent/compare/delete are owner-scoped by `UserId`. Media endpoint serves only owner-owned scan/prescription blob names; cross-user access returns NotFound; denied reads are not audited (existing behavior).
- Upload bounds/validation: controller enforces scan type + non-empty file + MIME allowlist + 10 MB request/body checks; sanitizer enforces MIME, 10 MB input bound, 15 MB normalized bound, PNG signature/content-type; FastAPI normalize enforces auth, MIME, byte cap, decode pixel/edge caps, metadata stripping.
- Internal AI auth: .NET sanitizer and inference client send `Authorization: Bearer <AiServer:ApiKey>` to normalize/detect; FastAPI routes require API key.
- Fail-closed policy: malformed/unsafe upstream AI responses do not bypass `ClinicalScanPolicy`; unsafe prediction payloads are not surfaced in DTO/history/recent/detail and not stored as clinical claims.
- Failure safety: scan failures now clear completion/result fields before failed-state persistence; failure audits use stable codes and do not include upstream/private payload text.
- Media response hardening remains: `Cache-Control: no-store`, signature-based content type, owner-only lookup.
- No secrets/patient data/raw SCIN records were logged or embedded in tests/report.

## Confirmations (required)

- **Clinical inference remains disabled.** Patient scan preview endpoint returns fixed abstention (`clinical_inference=false`, confidence 0, no next-scan guidance). `ClinicalScanPolicy` remains the single release gate.
- **`clinical_approved=false` / no clinical approval path enabled.** No clinical-approved flags were enabled for patient inference; unsafe `clinical_approved/clinical_inference` claims are rejected/fail closed by policy.
- **All three proposal branches remain in scope.** Skin disease, anaemia, and wound healing remain represented in scan types/routes/UI/mobile module definitions and existing tests; no branch was removed or narrowed. (This APP-4 change did not alter scan-type taxonomy.)
- **No research model exposed through patient scan endpoint.** Patient `/api/v1/detect/{module}` preview remains the mounted safe route; legacy per-disease routers remain unmounted; no research model invocation added to patient pipeline.
- **No taxonomy/model/preprocessing/calibration/threshold/weights/manifest changes.**
- **Mobile Bearer auth unchanged.** Web-admin cookie/CSRF auth unchanged.
- **Doctor metadata-only behavior remains intact** (doctor metadata-only static script passed).
- **Owner image access remains intact** (integration/media tests pass).

## Remaining verified integration gaps / limitations

- No ASP.NET runtime-host integration test (`WebApplicationFactory`/TestServer) was added because the test project has no host test package and dependencies may not be installed. Auth/size-limit enforcement is covered by controller metadata/validation tests plus real service integration; middleware-level behavior is not runtime-host exercised here.
- Postgres migration/concurrency integration tests are opt-in and were skipped (`MEDISCAN_TEST_POSTGRES` unset).
- Mobile TS/Expo compile/device checks not run (`node_modules` absent; no installs). Three existing TS-based mobile static scripts could not execute in this environment for the same reason.
- AI preview pixel/edge decode-limit failures currently surface as HTTP 422 (existing fail-closed behavior); normalize surfaces 413 for size/pixel/edge budget. This contract difference is pre-existing and was documented by tests, not changed.
- Media denied-read audit is not emitted by current `MediaController` design (existing tests rely on no audit row).

## Implemented behavior vs production readiness

Implemented/verified in this pass: bounded integration hardening and regression coverage for the current local scan lifecycle contracts (controller validation, sanitization/storage boundary, internal AI auth/route contract, policy fail-closed, persistence/audit/status safety, owner scoping, mobile compare non-clinical presentation). This does **not** establish production clinical readiness, production deployment readiness, or external-service/runtime-host/Postgres/device validation beyond the reported local test scope.
