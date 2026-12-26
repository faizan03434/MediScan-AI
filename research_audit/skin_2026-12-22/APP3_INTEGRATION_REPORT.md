# APP-3 Integration Report — Doctor Workflow Safety, Consent Scope, and Regression Hardening

Date: 2026-12-25
Repository: `D:\MediScan\MediScan-AI-research`
Branch: `research/skin-experiments`
Starting HEAD: `3700005692b7d8cdda53108da8b1f8b2656c6265` (`feat(auth): secure web admin cookie sessions`)
Commits: `cfbde93d11ae2d101838375de6fd250b2cb0048a` (`fix(doctor): enforce safe consent-scoped scan views`) and follow-up `fix(doctor): apply release policy to non-completed doctor scans` (local commits only; no push)

This report accompanies the APP-3A completion of the existing uncommitted APP-3 work. Clinical inference remains disabled and the application remains a research/development preview.

## 1. Actual changes made

- Preserved the existing uncommitted APP-3 consent-scope work in `DoctorService.cs`, `request-access.tsx`, and `DoctorConsentScopeTests.cs`, then completed the missing safety integrations.
- Added doctor-specific, metadata-only DTOs `DoctorScanResultDto` and `DoctorScanHistoryDto` with no `ImageUrl` or `ImageBlobName` properties (`backend/MediScan.Core/DTOs/Doctor/DoctorDtos.cs:69-93`).
- Updated `IDoctorService` and `DoctorController` doctor scan-history/detail contracts to return the doctor DTOs (`backend/MediScan.Core/Interfaces/IDoctorService.cs:28-32`; `backend/MediScan.API/Controllers/DoctorController.cs:114-137`).
- Updated `DoctorService` so every doctor-facing summary, history, and detail result passes through `ClinicalScanPolicy.Resolve` via one private projection path (`backend/MediScan.Core/Services/DoctorService.cs:341-375`). The patient summary uses the same resolved text (`DoctorService.cs:198-200`), and non-completed records preserve `Status` as metadata while still returning the exact policy abstention output.
- Removed doctor-facing image URLs and rendering: mobile doctor patient history now shows the neutral module icon placeholder instead of `ProtectedImage` (`apps/mobile/src/app/doctor/patient/[id].tsx:132-140`), and the doctor scan detail screen states the metadata-only boundary (`apps/mobile/src/app/doctor/patient/scan/[scanId].tsx:25`).
- Updated the mobile doctor service types to omit `imageUrl` (`apps/mobile/src/services/doctorService.ts:3-11,75-88`).
- Added regression tests and a dependency-free mobile metadata-only guard script:
  - `backend/MediScan.Tests/DoctorScanPolicyTests.cs`
  - `backend/MediScan.Tests/DoctorMediaAccessTests.cs`
  - `backend/MediScan.Tests/DoctorConsentScopeTests.cs` (extended existing APP-3 tests)
  - `apps/mobile/scripts/test-doctor-metadata-only.cjs`

## 2. Before/after behavior and safety/privacy reason

- Before: `DoctorService.MapScanToDto` copied stored `DetectionResult`, `ConfidenceScore`, `DetectionDetails`, `AiRecommendation`, next-scan fields, and `ImageUrl` directly. `PatientSummaryDto.LastScanResult` copied raw `DetectionResult`. Legacy or previously stored rows with unvalidated predictions/advice could therefore be surfaced to clinicians as if validated.
- After: doctor-facing summaries, history entries, and scan details are resolved through the same release-policy gate used by owner views (`ClinicalScanPolicy.Resolve`, `backend/MediScan.Core/Services/ClinicalScanPolicy.cs:50-55`). Completed policy-compatible records preserve their policy-compatible result; non-policy legacy records and non-completed records fail closed to the exact release abstention result, confidence representation, details, and recommendation from the policy while preserving non-clinical metadata such as `Status`. Legacy next-scan guidance/date fields are not exposed.
- Privacy reason: doctor consent authorizes metadata review only. Doctor DTOs no longer expose owner-only media URLs, and doctor screens no longer issue requests to `/api/v1/media` that would necessarily fail or imply image access.
- Owner behavior is unchanged: `ScanService.MapToDto` (`backend/MediScan.Core/Services/ScanService.cs:201-232`) and `MediaController.Get` (`backend/MediScan.API/Controllers/MediaController.cs:13-22`) were not modified. Owner media access remains owner-only, `no-store`, and audited as `Media.Read`.
- No historical database records were mutated; the policy is applied only during projection.

## 3. Consent-scan-type rules and regression coverage

- Empty explicitly selected scan-type lists are rejected by `ParseRequestedScanTypes` (`DoctorService.cs:251-266`), and the mobile request screen blocks submission when `allTypes` is false and zero types are selected (`apps/mobile/src/app/doctor/request-access.tsx:41-44,51,233`).
- Unknown, non-canonical, case-mismatched, and numeric enum values are rejected. Canonical names come from the existing `ScanType` enum.
- Omitted/null requested scope remains unrestricted (null stored scope); explicit scopes are stored as normalized canonical JSON.
- Stored scope parsing (`DoctorService.cs:270-287`) treats malformed, empty, null, object, unknown, or non-canonical explicit scopes fail-closed as no scan types.
- Summary (`DoctorService.cs:155-208`), history (`:212-236`), and detail (`:238-248`) apply the same active-consent check (`:298-316`) and scan-type filtering. Active consent requires `Granted`, no `RevokedAt`, and not expired.
- Regression coverage in `DoctorConsentScopeTests.cs`:
  - `ConsentRequestRejectsEmptyUnknownOrNonCanonicalScanTypes` (`:92`)
  - `RestrictedConsentFiltersSummaryHistoryAndScanDetail` (`:122`)
  - `OmittedConsentScopeRemainsUnrestricted` (`:189`)
  - `EmptyOrMalformedStoredScopeFailsClosed` (`:229-235`, six cases)
  - `RevokedConsentStillDeniesAccess` (`:269`)
  - Added `ExpiredConsentDeniesSummaryHistoryAndDetail` (`:285`)
  - Added `AdminRoleRouteAndServiceMismatchRemainsUnchanged` (`:318`)
- Existing consent-scope test expectations were updated to compare against `ClinicalScanPolicy.ForCurrentRelease` output because doctor projections now intentionally abstract legacy stored text.

## 4. Doctor result-policy, DTO, and image-access behavior

- New doctor DTOs expose `Id`, `ScanType`, `Status`, `DetectionResult`, `ConfidenceScore`, `DetectionDetails`, `AiRecommendation`, `NextScanRecommendation`, `NextScanDate`, `CreatedAt`, and `CompletedAt`, with no image URL/blob fields (`DoctorDtos.cs:72-93`).
- `ResolveStoredResult` and `MapScanToDto` reuse `ClinicalScanPolicy.Resolve`; no duplicate policy rules were added to the service (`DoctorService.cs:341-375`).
- `DoctorScanPolicyTests.cs:74` seeds both a policy-compatible current record and a deliberately unsafe legacy record (raw diagnosis, confidence `0.97`, clinical-approval details, legacy drug advice, next-scan fields, and image URLs). It verifies summary, history, and detail return the actual policy output for result text, confidence, details, and recommendation; preserve metadata; hide legacy values; expose no image URLs; and retain `Doctor.ViewPatientData` audits.
- `DoctorScanPolicyTests.cs:182` additionally seeds legacy `Pending` and `Failed` records and verifies they preserve status metadata while returning the exact policy abstention output for summary, history, and detail with no legacy result, confidence, details, recommendation, next-scan, or image values.
- `DoctorMediaAccessTests.cs:58` verifies a doctor with active consent receives 404 from `MediaController.Get`, no storage download occurs, and no media audit is added; the owner receives the PNG with `Cache-Control: no-store` and one `Media.Read` audit entry. A doctor retry after the owner read remains denied.
- `apps/mobile/scripts/test-doctor-metadata-only.cjs` verifies no doctor screen references `ProtectedImage`, `imageUrl`, or `/api/v1/media`, doctor service types omit `imageUrl`, and empty explicit consent selections are blocked.

## 5. Unresolved Doctor/Admin role policy decision

- Current behavior was intentionally preserved:
  - `DoctorController` doctor routes advertise `Authorize(Roles = "Doctor,Admin")` (`DoctorController.cs:42,53,100,113,130`).
  - `DoctorService.RequestConsentAsync` accepts only exact role `"Doctor"` (`DoctorService.cs:32-34`).
  - Mobile doctor portal visibility also allows `Admin` (`apps/mobile/src/app/doctor/index.tsx:27`).
- Regression test `AdminRoleRouteAndServiceMismatchRemainsUnchanged` locks the current discrepancy without changing authorization semantics.
- **Decision required from project owner:** Should `Admin` be permitted to access doctor endpoints (and if so, under what consent/audit/scope rules), or should those routes and the mobile portal be restricted to the `Doctor` role only? Until decided, no role/token semantics were changed.

## 6. Exact test/build commands and results

All commands ran in `D:\MediScan\MediScan-AI-research` or its listed subdirectory. No dependencies were installed and no external services were used.

- Backend:
  - Command: `dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-restore --logger "console;verbosity=minimal"`
  - Result: **171 passed, 0 failed, 5 skipped, total 176** in 10 s. The build compiled Core, Infra, Operations, Migrations.Postgres, API, and Tests.
  - Skipped: five opt-in `PostgresIntegrationTests` (`ConcurrentSelfDemotionsCannotRemoveBothAdministrators`, `CentralOtpSurvivesInstancesAndSharesFailureAndResendBudgets`, `ConcurrentCentralOtpClientsCannotDoubleIssueOrConsume`, `FreshProductionSchemaMigratesAndRoundTripsActualProviderTypes`, `ConcurrentRefreshClientsCanConsumeBearerOnlyOnce`) because `MEDISCAN_TEST_POSTGRES` is unset.
- AI server (no source changes; regression sanity check):
  - Command from `ai-server`: `$env:PYTHONDONTWRITEBYTECODE='1'; .\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`
  - Result: **202 passed, 1 skipped, 10 warnings** in 115.64 s. Warnings are existing third-party/deprecation warnings (pytest-asyncio fixture loop scope, Starlette BlockingPortal alias, Pydantic v2 config, SciPy L-BFGS-B options).
- Mobile scripts (with `NODE_PATH=D:\MediScan\MediScan-AI-research\apps\web-admin\node_modules` used only because `apps/mobile/node_modules` is absent):
  - `node scripts\test-session-security.cjs` — PASS (concurrent refresh, retry limit, expiry cleanup, login/logout races, latest-token revocation, private-store isolation).
  - `node scripts\test-capture-stability.cjs` — PASS (both lines: stable capture rules and malformed/contradictory evidence rejection).
  - `node scripts\test-notification-privacy.cjs` — PASS (generic payloads, logout/schedule races, cleanup, unsupported platforms, private-route coverage).
  - `node scripts\test-doctor-metadata-only.cjs` — PASS (metadata-only doctor screens, no owner-media fetches, empty explicit scope blocked).
- Web admin (no source changes):
  - `.\node_modules\.bin\tsc.cmd --noEmit` — PASS.
  - `.\node_modules\.bin\vite.cmd build --outDir C:\Users\User\AppData\Local\Temp\opencode\mediscan-web-build --emptyOutDir` — PASS (1081 modules, 3 files, 11.64 s, existing >500 kB chunk warning); temporary output removed.
- Integration/security regression coverage includes doctor result-policy enforcement, consent scope behavior, doctor owner-media denial, owner media preservation/audit, and unchanged role behavior. All tests use in-memory SQLite or temp/mocked fixtures.

## 7. Known limitations and skipped tests

- Five PostgreSQL integration tests remain skipped because no disposable PostgreSQL test environment was configured; no non-disposable/live database was used.
- `apps/mobile/node_modules` is absent, so mobile TypeScript compilation, ESLint, Expo bundling, and device UI tests were not run. Mobile changes were inspected and the dependency-free static/behavior checks above passed; no mobile packages were installed.
- Web-admin lint was not fixed (pre-existing ESLint 9 flat-config gap); no web-admin source was changed in this milestone.
- Live/cloud/SMTP/OAuth/AI-network/device/SCIN checks were not performed. Clinical inference remains disabled; scan results remain research-preview abstentions only.
- Doctor photo sharing remains intentionally unavailable. Any future image-sharing feature requires a separate owner-approved consent/privacy design, media authorization changes, and tests.

## 8. Confirmations: authentication, AI branches, and clinical boundary

- Mobile Bearer authentication and refresh/revoke behavior were not changed; session-security script passed.
- Web-admin APP-2.1 cookie authentication and CSRF behavior were not changed; no web-admin files were modified.
- AI-server code, all three research branches (skin, anaemia, wound), model weights, class ordering, taxonomies, preprocessing, calibration, thresholds, and inference routes were not modified.
- `ClinicalScanPolicy.ForCurrentRelease`, `ScanService`, `MediaController`, and owner scan/media behavior were not modified.
- Clinical inference remains disabled; the application remains research-only and not a validated diagnostic product.

## 9. SCIN, protected repository, and preserved work

- No SCIN downloader, finalizer, acquisition process, script, data, partial file, manifest, or checkpoint was touched. No raw SCIN images or restricted row-level metadata were accessed. No SCIN process was started or stopped.
- The protected original repository `D:\MediScan\MediScan-AI` was never modified or used for commands.
- Pre-existing uncommitted work was preserved, including `Untitled2.ipynb`, untracked Phase B/C AI work, and unrelated untracked audit artifacts. Only APP-3-specific files and this report are being committed; unrelated files remain unstaged. No destructive Git operations, history rewrites, or pushes were performed.

## 10. APP-3 file list

- `backend/MediScan.Core/DTOs/Doctor/DoctorDtos.cs`
- `backend/MediScan.Core/Interfaces/IDoctorService.cs`
- `backend/MediScan.Core/Services/DoctorService.cs`
- `backend/MediScan.API/Controllers/DoctorController.cs`
- `backend/MediScan.Tests/DoctorConsentScopeTests.cs`
- `backend/MediScan.Tests/DoctorScanPolicyTests.cs`
- `backend/MediScan.Tests/DoctorMediaAccessTests.cs`
- `apps/mobile/src/app/doctor/request-access.tsx`
- `apps/mobile/src/app/doctor/patient/[id].tsx`
- `apps/mobile/src/app/doctor/patient/scan/[scanId].tsx`
- `apps/mobile/src/services/doctorService.ts`
- `apps/mobile/scripts/test-doctor-metadata-only.cjs`
- `research_audit/skin_2026-12-22/APP3_INTEGRATION_REPORT.md`
