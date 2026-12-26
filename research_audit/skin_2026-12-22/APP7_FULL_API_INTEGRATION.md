# APP-7 — Full ASP.NET Core + FastAPI Patient Scan HTTP Integration

Date: 2026-12-26 (local)
Repository: `D:\MediScan\MediScan-AI-research`
Protected original repo (read-only): `D:\MediScan\MediScan-AI`
Branch: `research/skin-experiments`
HEAD before APP-7 commit: `41113cd640dc6c6370f88a442981f10d59deb85e` (`test(integration): verify backend and AI service contracts`)

## 1. Baseline and safety checks

- Verified repository root, branch, HEAD, recent commits, and full `git status --short` before editing.
- Confirmed APP-1 through APP-6 commits present locally (`3700005`, `cfbde93`, `e735402`, `7d29683`, `7d4f0e9`, `0bdde24`, `41113cd`).
- Preserved all existing work: modified `Untitled2.ipynb`; Phase B/C AI-server directories/scripts; historical `research_audit` files; `APP4_1_MOBILE_VERIFICATION.md`; `SCIN_IMAGE_ACQUISITION_REPORT.md`. None were modified or staged by APP-7.
- No Git reset, clean, rebase, amend, history rewrite, or push was performed. No dependency installation, upgrade, version change, or lockfile change was made.
- No SCIN data/downloader/finalizer/manifests/raw images were touched. No model assets/weights/checkpoints, inference code, clinical policy, taxonomies, preprocessing, calibration, or thresholds were changed.
- `ClinicalScanPolicy` remains the single release gate and was not modified. Clinical inference remains disabled (`clinical_inference=false`; no `clinical_approved=true`).
- `D:\MediScan\MediScan-AI` was inspected read-only. It has no tracked diffs from APP-7, and no files were written there.

## 2. Production hardening discovered by real full-host tests

APP-7 added real Kestrel + real FastAPI HTTP coverage and uncovered two real production issues. Both were fixed with minimal, scoped changes:

1. **`X-Content-Type-Options: nosniff` on owner media reads**
   - File: `backend/MediScan.API/Controllers/MediaController.cs`
   - The media endpoint already returned `Cache-Control: no-store` and `image/png` but did not send `X-Content-Type-Options: nosniff`.
   - Added `Response.Headers["X-Content-Type-Options"] = "nosniff";` alongside the existing headers.
   - Owner-only access, not-found behavior for non-owner/doctor/admin requests, and `Media.Read` audit logging remain unchanged.

2. **Web-admin CSRF validation after authentication (two-phase middleware)**
   - Files: `backend/MediScan.API/Services/WebAuthCsrf.cs`, `backend/MediScan.API/Program.cs`
   - The real browser flow exposed a production defect: `GET /api/v1/auth/web/csrf` after admin login generated an antiforgery request token bound to the authenticated admin, but `WebAuthCsrf` validated that token before `UseAuthentication`, where `HttpContext.User` was still anonymous. The result was a false 403 on authenticated web-admin state-changing requests such as `POST /api/v1/auth/web/logout`.
   - Fix: capture the requirement to validate CSRF **before** authentication (so cookie-to-`Authorization` promotion cannot hide cookie-authenticated requests), then run antiforgery validation **after** `UseAuthentication` and before `UseAuthorization`. `WebAuthCsrf.ValidateAsync` uses the pre-auth captured flag when present and retains the original `RequiresValidation` fallback for direct callers/unit tests.
   - Mobile Bearer requests remain exempt because `RequiresValidation` still applies only to `/api/v1/auth/web/*` unsafe requests or cookie-authenticated non-safe requests, and the existing `WebAuthCookies.IsCookieAuthenticatedRequest` semantics were preserved.
   - Verified end-to-end by the real-host test: login with CSRF succeeds, authenticated stats succeeds, missing-CSRF logout returns controlled 403, logout with a fresh post-login CSRF token succeeds, and subsequent cookie-auth stats returns 401. Existing `WebAuthSecurityTests` remain passing.

## 3. Real full-stack test harness

New file: `backend/MediScan.Tests/FullApiServerIntegrationTests.cs` (1806 lines; 16 executed test cases).

### Shared fixture

- `FullApiIntegrationFixture` is an xUnit `IClassFixture<FullApiIntegrationFixture>` implementing `IAsyncLifetime` and `IAsyncDisposable`.
- It reuses APP-6's `FastAiServerFixture` unchanged to launch the real FastAPI app from the existing venv (`uvicorn main:app --host 127.0.0.1 --port <ephemeral>`), with no reload and no installs.
- It starts a controlled loopback `FaultUpstreamProxy` (127.0.0.1, ephemeral port) for deterministic post-normalization failure paths.
- It starts three isolated real ASP.NET Core Kestrel hosts from the already-built `MediScan.API.dll` via `dotnet <dll> --urls http://127.0.0.1:<ephemeral>`:
  - `Main`: talks directly to the real FastAPI process.
  - `Fault`: talks through `FaultUpstreamProxy`, which forwards normal traffic to the real FastAPI process.
  - `Persistence`: talks directly to the real FastAPI process and uses a temporary SQLite trigger for completion-persistence failure.
- Each host runs with explicit Development/test configuration:
  - `ASPNETCORE_ENVIRONMENT=Development`, `DOTNET_ENVIRONMENT=Development`.
  - Disposable SQLite DB and storage/auth/OTP/ledger paths under `%TEMP%\mediscan-app7-<label>-<guid>`.
  - Per-host random JWT signing secret (32 random bytes as hex) and the shared runtime AI API key; DataProtection keys in temp.
  - External integrations disabled/empty: Azure storage, Azure OpenAI endpoint/key, OpenFDA key, SMTP credentials, Google client IDs, recommendation provider enabled=false.
  - `Logging`/`Serilog` minimum level Warning.
- No external bind, no reload, no repository/SCIN/model data touched. Process output capture is bounded (500 chars/line, 8 KB total) and redacts JWT signing secret and AI API key.
- Teardown kills only child processes started by the fixture (`Kill(entireProcessTree: true)`), awaits exit, disposes processes, stops the proxy/listener, and deletes only its own temp directories. Cleanup is idempotent for startup failures and normal teardown.

### Synthetic identities and real login tokens

- `TestApiHost.CreateIdentityAsync` inserts normal `ApplicationUser` rows into the host's real Identity schema with a real `PasswordHasher<ApplicationUser>` password hash, unique security stamp, active/confirmed state, and matching `IdentityUserRole<string>` row for the requested normal role (`User`, `Doctor`, or `Admin`). No fake authentication handler, no auth bypass, and no seeded/demo account is used.
- Tokens are obtained by real `POST /api/v1/auth/login` calls against the running API host; all role/owner tests use these real Bearer JWTs.
- Missing, malformed, wrong-key, and expired token cases use the same endpoint and signing/claim configuration as the running host. Wrong-key/expired tokens are signed/created with the same issuer, audience, `sub`, email, `jti`, nameidentifier, name, role, and `sst` security-stamp claims. All rejected cases must return 401 without disclosing tokens or keys.

### Synthetic images and data

- Synthetic 1x1 PNG bytes and a tiny GIF for disguised-format rejection.
- Oversized buffer: 10 MiB + 1 byte, with a private marker, using `Expect: 100-continue` so the server rejects it deterministically without a client-side transport exception.
- Private markers are embedded only to assert non-disclosure and no raw storage.
- No patient data, SCIN data, real medical images, or model checkpoints were used.

### Controlled fault injection

- `FaultUpstreamProxy` is a loopback-only raw TCP HTTP/1.1 proxy that forwards to the real FastAPI process. It can target only `/api/v1/detect/*` and `/api/v1/images/normalize`:
  - `DetectAuthFailure`: forwards detect with a runtime-generated wrong API key (real FastAPI returns 401).
  - `DetectUnavailable`: returns controlled 503 JSON for detect.
  - `DetectMalformed`: returns controlled 200 JSON with an invalid contract and private marker.
  - `DetectTimeout`: holds the detect response open past the real 45-second client deadline.
  - `NormalizeUnavailable`: returns controlled 503 JSON for normalize.
  - Normal mode forwards traffic unchanged to the real FastAPI process.
- `PersistenceFailureOnCompletion` creates a temporary SQLite trigger on the `Persistence` host that aborts any `UPDATE` of `ScanRecords.Status` to `Completed` with a private marker, then drops the trigger in `finally`. This exercises the real completion-persistence catch path and audit cleanup through HTTP.

## 4. Real HTTP test coverage

All requests below were made over real loopback HTTP with `HttpClient` against live Kestrel/FastAPI processes.

| Test | Real-HTTP coverage and key assertions |
|---|---|
| `HealthReady_RealHttp_ChecksSqliteAndFastAiLivenessWithoutClaimingClinicalReadiness` | `GET /api/v1/health` 200; `GET /api/v1/health/ready` 200 with `Cache-Control: no-store`, `status=ready`, `database=true`, `imageService=true`, `clinicalInferenceEnabled=false`, no secrets. |
| `Auth_RealHttp_RejectsMissingMalformedWrongKeyAndExpiredTokens_AndAcceptsRealLoginBearer` | Real login token works on `/api/v1/auth/profile` and `/api/v1/Scan/recent`; missing token on GET/POST and media returns 401; malformed JWT, wrong-key JWT, and expired JWT return 401; bodies disclose no tokens/keys; no scans created. |
| `ProposalBranches_RealHttp_NormalizePreviewAndPersistPolicySafeResults` (`SkinDisease/skin`, `Anemia/anemia`, `Wound/wound`) | Full `ScanController -> ScanService -> AccountStorageService -> SanitizedImageStorageService -> real FastAPI normalize -> AiInferenceService -> real FastAPI detect -> ClinicalScanPolicy -> SQLite` flow. Result is exact `Inconclusive — clinical model not validated`, API `ConfidenceScore=null`, no recommendations/dates, `CompletedAt` set, details `clinical_inference=false`, matching module, `mode=research_preview`, no `clinical_approved=true`, no diagnosis text. Stored media belongs to owner, file exists and has PNG signature, only `.png` stored under temp storage, success `Scan.Create` audit. |
| `ScanDetailHistoryRecentAndCompare_RealHttp_ReturnConsistentPolicySafeOwnerData` | Detail by id, history with type filter and pagination, empty filtered history, recent ordering, compare response. Compare preserves both policy text values, null confidences, `ClinicalComparisonAvailable=false`, `ClinicalInference=false`, no `"confidence":0` clinical payload, days difference non-negative. Owner audit actions include `Scan.Read`, `Scan.HistoryRead`, `Scan.RecentRead`, `Scan.CompareRead`. |
| `OwnerMediaAndCrossUserAccess_RealHttp_AreOwnerOnlyWithNoStoreAndNosniffHeaders` | Owner `GET /api/v1/media/...` returns 200, `image/png`, `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, and exact stored PNG bytes. Other user media/detail/delete/compare return 404 without blob disclosure; anonymous media returns 401. Other user's history/recent contain only their own scan. `Media.Read` audit contains owner only. |
| `RoleConsentAndMetadataBoundaries_RealHttp_SeparateDoctorAdminAndOwnerAccess` | User, Doctor, and Admin real accounts. Doctor without consent gets 401; admin and user cannot use doctor routes (403). Doctor requests consent and patient grants it through real HTTP; doctor patient scan history is metadata-only: exact policy result, `ConfidenceScore=0` (existing doctor projection contract, never a clinical score), recommendations/dates null, and raw response contains no `imageUrl`, `imageBlobName`, or `/api/v1/media/`. Doctor patient list works but no media links. Doctor media access stays 404 while owner media is 200. Admin-only stats works for Admin; doctor/user stats is 403; admin patient scan detail is 404. |
| `WebAdminCookieSession_RealHttp_EnforcesCsrfAndKeepsMobileBearerSeparate` | Real browser `CookieContainer`: GET `/api/v1/auth/web/csrf`; POST `/web/login` with CSRF returns 200, sets HttpOnly access/refresh cookies, body contains blank tokens and no JWT (`eyJ`); cookie-auth GET `/admin/stats` 200; fresh authenticated CSRF token; logout without CSRF returns controlled 403; logout with fresh CSRF returns 200; subsequent cookie-auth `/admin/stats` returns 401. |
| `ValidationFailures_RealHttp_RejectUnsupportedModuleMediaTypeAndOversizedInput` | Invalid media type `image/gif` 400 with fixed message; unsupported module and numeric undefined module 400; missing image 400 with fixed message; oversized >10 MiB upload returns controlled MVC 400 form-binding validation body (`Request body too large`) with no stack trace/exception text, no marker, no keys/token. No scan record, no `StoredMedia` row, no storage files. |
| `CorruptAndDisguisedImages_RealHttp_FailClosedWithControlled400AndNoRawStorage` | Corrupt bytes and GIF disguised as PNG return 400 with fixed `Photo could not be validated...` message; no raw marker or `GIF89a` reflected. Both scans persisted as Failed with all result/media fields cleared; no `StoredMedia` rows or files; both `Scan.Create` audits failed with `scan_processing_failed` and no secrets; history returns policy-safe failed entries without raw marker. |
| `AiPreviewAuthFailure_RealHttp_ReturnsControlled503AndFailedScanWithoutSecretDisclosure` | Real normalization succeeds; controlled detect call uses wrong AI key -> FastAPI 401; API returns controlled 503 message, no AI key/invalid token/secret in body; scan Failed with result fields cleared, normalized media retained under owner, audit `scan_processing_failed`; owner detail returns policy-safe failed DTO. |
| `AiPreviewUnavailableAndMalformed_RealHttp_ReturnControlled503AndFailedScans` | Controlled detect 503 and malformed 200 contract both return controlled 503 message without keys/markers; both scans Failed with result fields cleared, normalized media retained, audit `scan_processing_failed`. |
| `AiNormalizeUnavailable_RealHttp_FailsClosedWithoutRawStorage` | Controlled normalize 503 returns controlled 503; scan Failed with `ImageUrl`/`ImageBlobName` null, no `StoredMedia` row, no files, audit `scan_processing_failed`; no secrets. |
| `AiPreviewTimeout_RealHttp_ReturnsControlled503WithTimeoutAudit` | Controlled detect hold exceeds the real 45-second deadline; elapsed time >=40s; API returns controlled timeout 503 (`Processing timed out...`); scan Failed with cleared result fields, normalized media retained, audit `processing_timeout`; owner detail returns policy-safe failed DTO; no secrets. |
| `PersistenceFailureOnCompletion_RealHttp_ReturnsControlled500AndFailedScan` | Real SQLite trigger aborts Completed update; API returns controlled 500 generic error with no marker/secrets; scan is Failed (never Completed), result fields cleared, normalized media retained, audit `scan_processing_failed`; detail returns policy-safe failed DTO and no marker. |

## 5. Failure-path status summary

- Missing/malformed/wrong-key/expired Bearer token: **401**; no token/key leakage; no data created.
- Invalid media type, unsupported/undefined module, missing image: **400** with fixed API message.
- Oversized >10 MiB multipart upload: **400** controlled ASP.NET Core form-binding validation (`Request body too large`), deterministic with `Expect: 100-continue`; no storage, no scan rows, no marker/stack trace/secrets. Note: MVC form binding returns 400 rather than Kestrel 413 for this multipart controller path.
- Corrupt/disguised image: **400** fixed validation message, failed scan record, no raw/normalized storage.
- Normalize unavailable: **503** controlled service-unavailable message, failed scan, no media storage.
- AI auth failure / unavailable / malformed response after normalization: **503** controlled message, failed scan cleared of result fields, only sanitized normalized media retained, fixed audit code.
- Preview timeout (real 45s deadline): **503** controlled timeout message, `processing_timeout` audit, failed scan cleared of result fields.
- Completion persistence failure: **500** controlled generic error, failed scan (never Completed), result fields cleared, `scan_processing_failed` audit.
- Failed scans never expose a Completed/unsafe clinical result and never retain credentials, request markers, raw uploads, or exception details.

## 6. Test results

### Build

Command:
`dotnet build backend/MediScan.Tests/MediScan.Tests.csproj -c Release --no-restore -v:q`
Result: **PASS — 0 warnings, 0 errors**.

### Focused APP-7 real full-host tests

Command:
`dotnet test backend/MediScan.Tests/MediScan.Tests.csproj -c Release --no-build --filter "FullyQualifiedName~MediScan.Tests.FullApiServerIntegrationTests" --logger "console;verbosity=normal"`
Result: **PASS — 16 passed, 0 failed, 0 skipped** (1.8112 minutes; includes one real 45-second preview timeout test).

### Full backend suite

Command:
`dotnet test backend/MediScan.Tests/MediScan.Tests.csproj -c Release --no-build --logger "console;verbosity=normal"`
Result: **PASS — 239 passed, 0 failed, 5 skipped, total 244** (1.6467 minutes).
The 5 skipped tests are the existing opt-in PostgreSQL tests (`MEDISCAN_TEST_POSTGRES` unset); they are **not claimed passed**:
`PostgresIntegrationTests.ConcurrentSelfDemotionsCannotRemoveBothAdministrators`, `CentralOtpSurvivesInstancesAndSharesFailureAndResendBudgets`, `ConcurrentCentralOtpClientsCannotDoubleIssueOrConsume`, `FreshProductionSchemaMigratesAndRoundTripsActualProviderTypes`, `ConcurrentRefreshClientsCanConsumeBearerOnlyOnce`.

### Full AI-server suite

Command (from `ai-server`):
`.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`
Result: **PASS — 206 passed, 1 skipped, 10 warnings** (193.33 s).
The skip is the existing environment-dependent symlink test; warnings are pre-existing pytest-asyncio/Starlette/Pydantic/sklearn deprecation warnings. No AI-server source changes were made.

### Existing mobile scripts (no mobile source changes; all executed)

From `apps/mobile`:
- `node scripts/test-session-security.cjs` — PASS (exit 0): concurrent refresh, retry limit, expiry cleanup, login/logout races, latest-token revocation, private-store isolation.
- `node scripts/test-capture-stability.cjs` — PASS (exit 0): motion, invalid signals, eligibility, person framing, malformed/contradictory server evidence.
- `node scripts/test-notification-privacy.cjs` — PASS (exit 0): generic reminder payloads, logout/schedule races, cleanup, unsupported platforms, private-route coverage.
- `node scripts/test-doctor-metadata-only.cjs` — PASS (exit 0): doctor screens metadata-only, no owner-media fetches, empty explicit scan-type selections blocked.
- `node scripts/test-compare-policy.cjs` — PASS (exit 0): compare preserves null confidence and does not fabricate a clinical trend.

### Cleanup verification

- After focused and full runs, no `mediscan-app7-*` temp directories remained under `%TEMP%`.
- No leftover `MediScan.API` or Python test child processes remained.
- Temp DB/storage/auth/OTP/ledger paths and child processes were owned and removed by the fixture.

## 7. Scope confirmations

- No dependency versions, package references, lockfiles, or installs changed.
- No model/checkpoint/weight, inference, taxonomy, preprocessing, calibration, threshold, class-order, or clinical policy files changed.
- `ClinicalScanPolicy` remains unchanged and the single release gate. Patient scan results remain inconclusive research abstentions; clinical inference remains disabled; patient preview remains non-clinical.
- Mobile Bearer auth is unchanged. Web-admin cookie/CSRF auth remains HttpOnly-cookie based and CSRF-protected; the two-phase ordering fix makes authenticated web sessions work while retaining pre-auth cookie detection.
- Doctor/Admin role separation, APP-3 consent rules, doctor metadata-only privacy, and owner-only media access are unchanged and verified over real HTTP.
- Legacy diagnostic routers were not mounted or modified. No SCIN data/manifests/downloader/finalizer or unrelated research files were touched.
- Protected original `D:\MediScan\MediScan-AI` remained read-only and has no tracked APP-7 changes.

## 8. Limitations and notes

- The 5 PostgreSQL opt-in tests remain skipped because no isolated PostgreSQL environment was configured; they must not be reported as passed.
- The oversized multipart test asserts ASP.NET Core's actual controlled MVC 400 validation response rather than a 413, because `[ApiController]` form binding converts the request-body-too-large failure to a 400 validation problem for this controller path. It still verifies rejection and zero persistence/storage.
- Real full-host fixture startup creates three API child processes plus one FastAPI process; fixture is intentionally isolated and takes roughly 1.8 minutes including the real preview timeout.
- Tests are marked with trait `Category=FullHostIntegration` and named `FullApiServerIntegrationTests`, making them explicitly identifiable/opt-in via test filter.
- For the doctor metadata projection, `DoctorScanResultDto.ConfidenceScore` is `0f` (not null) for a policy-abstention scan because the existing doctor projection contract passes the resolved policy result's float value; this is covered by existing `DoctorScanPolicyTests` and is not a clinical confidence. Patient `ScanResultDto` APIs keep `ConfidenceScore=null`.

## 9. APP-7 files for commit

- Modified: `backend/MediScan.API/Controllers/MediaController.cs`
- Modified: `backend/MediScan.API/Program.cs`
- Modified: `backend/MediScan.API/Services/WebAuthCsrf.cs`
- New: `backend/MediScan.Tests/FullApiServerIntegrationTests.cs`
- New: `research_audit/skin_2026-12-22/APP7_FULL_API_INTEGRATION.md`

Commit message: `test(integration): verify full ASP.NET scan API flow`
