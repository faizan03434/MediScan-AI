# APP-5 — Doctor/Admin Role Separation and Authorization Consistency

Date: 2026-12-25 (local)
Repository: `D:\MediScan\MediScan-AI-research`
Protected original repo (untouched): `D:\MediScan\MediScan-AI`
Branch: `research/skin-experiments`
HEAD before APP-5 commit: `7d4f0e97df298f1be2b530d2441bb44bbfba8ce4` (`fix(scan): harden patient scan lifecycle integration`)

## Baseline / safety checks

- Verified repo root, branch, HEAD, and full working-tree status before editing.
- Confirmed APP-1..APP-4 commits present in recent history (`3700005`, `cfbde93`, `e735402`, `7d29683`, `7d4f0e9`).
- Preserved all existing modified/staged/untracked files (`Untitled2.ipynb` modified; pre-existing Phase B/C AI-server work and historical research audit files untracked). None modified/staged.
- No reset/clean/rebase/amend/history rewrite/push. No dependency install/upgrade. No SCIN/model/taxonomy/preprocessing/calibration/threshold/inference changes. No mobile Bearer or web-admin cookie/CSRF auth contract changes.

## Approved role design (implemented)

- **Doctor endpoints**: accessible only to users with the `Doctor` role.
- **Admin endpoints**: remain accessible only to `Admin` role under existing permissions.
- **Admin role alone does NOT grant doctor/patient endpoint access** (no admin-to-doctor bypass).
- **Patient access through doctor workflows always requires valid patient consent** plus existing scan-type scope enforcement. Doctor role alone is insufficient.

Rationale: least privilege / separation of duties. Administrative account management is not clinical access to patient scan data. Patient data disclosure requires an explicitly authorized clinical role and active patient consent.

## DoctorController endpoints inspected (all)

Controller: `backend/MediScan.API/Controllers/DoctorController.cs` (`[ApiController]`, `api/v1/[controller]`, class `[Authorize]`).

| Method | HTTP route | Before | After | Notes |
|---|---|---|---|---|
| `RequestConsent` | `POST /api/v1/doctor/consent/request` | `[Authorize(Roles="Doctor,Admin")]` | `[Authorize(Roles="Doctor")]` | Doctor workflow; sends consent request |
| `GetSentConsents` | `GET /api/v1/doctor/consent/sent` | `[Authorize(Roles="Doctor,Admin")]` | `[Authorize(Roles="Doctor")]` | Doctor workflow; lists sent requests |
| `GetReceivedConsents` | `GET /api/v1/doctor/consent/received` | class `[Authorize]` only | unchanged (class `[Authorize]`) | Patient-side action (own received consents) |
| `RespondToConsent` | `POST /api/v1/doctor/consent/{consentId}/respond` | class `[Authorize]` only | unchanged | Patient-side action (own consent response) |
| `RevokeConsent` | `DELETE /api/v1/doctor/consent/{consentId}` | class `[Authorize]` only | unchanged | Patient-side action (own consent revoke) |
| `GetMyPatients` | `GET /api/v1/doctor/patients` | `[Authorize(Roles="Doctor,Admin")]` | `[Authorize(Roles="Doctor")]` | Doctor workflow; consented patient summaries |
| `GetPatientScans` | `GET /api/v1/doctor/patients/{patientId}/scans` | `[Authorize(Roles="Doctor,Admin")]` | `[Authorize(Roles="Doctor")]` | Doctor workflow; consent+scope-filtered history |
| `GetPatientScan` | `GET /api/v1/doctor/patients/{patientId}/scans/{scanId}` | `[Authorize(Roles="Doctor,Admin")]` | `[Authorize(Roles="Doctor")]` | Doctor workflow; consent+scope-filtered detail |

No other controller exposes doctor/patient workflow operations through a different route (checked API controllers). Admin endpoints remain in `AdminController` only.

## Exact role changes / source references

- `backend/MediScan.API/Controllers/DoctorController.cs`
  - Updated class summary to state Doctor-only workflow access and no admin-to-doctor bypass.
  - Changed 5 doctor-workflow endpoint attributes from `Doctor,Admin` to `Doctor`: `RequestConsent`, `GetSentConsents`, `GetMyPatients`, `GetPatientScans`, `GetPatientScan`.
  - Patient-side endpoints (`GetReceivedConsents`, `RespondToConsent`, `RevokeConsent`) remain authenticated-user endpoints scoped by the authenticated patient identity in service queries.
- `backend/MediScan.Core/Services/DoctorService.cs` (no behavior change; reviewed for consistency)
  - `RequestConsentAsync` preserves existing defense-in-depth check: `doctor.Role != "Doctor"` => `UnauthorizedAccessException`. This now agrees with controller policy.
  - Other methods require active, non-revoked, non-expired consent for the specific doctor/patient pair (`RequireActiveConsentAsync`) and enforce scan-type scope; they do not contain conflicting admin-bypass assumptions.
- `backend/MediScan.Core/Interfaces/IDoctorService.cs` reviewed (contract unchanged).
- `backend/MediScan.Core/Entities/ApplicationUser.cs` reviewed: single `Role` string (`User|Doctor|Admin`); no schema/dual-role change.
- `backend/MediScan.Infra/Repositories/AuthService.cs` / `backend/MediScan.API/Program.cs` reviewed: JWT emits `ClaimTypes.Role` from `user.Role`; role provisioning remains `User/Doctor/Admin`. No auth token/cookie contract change.

## Admin endpoint preservation

`backend/MediScan.API/Controllers/AdminController.cs` unchanged (`[Authorize(Roles = "Admin")]` at class level). Existing admin functions preserved: stats, user list, user status/role updates, scan management, audit logs. No admin feature removed/restricted.

## Consent and scan-scope behavior (preserved)

- Consent must be `Granted`, not revoked, not expired (`RequireActiveConsentAsync`).
- Explicit scan-type scopes respected; empty/malformed/unknown/unsupported stored scopes fail closed (no type access). Null scope remains unrestricted (existing contract).
- Summary, history, and detail use same scope filtering.
- Doctor access remains metadata-only; no owner image access is granted (`/api/v1/media` remains owner-only).
- No second role system; existing role representation reused.

## Tests added/updated

Updated:
- `backend/MediScan.Tests/DoctorConsentScopeTests.cs`
  - Replaced outdated `AdminRoleRouteAndServiceMismatchRemainsUnchanged` with `DoctorRoutesRequireDoctorRoleAndServiceRejectsAdmin` (asserts doctor-workflow endpoints are `[Authorize(Roles="Doctor")]`, patient-side endpoints remain class-auth only, class authorize has no role restriction, and service rejects Admin request).

Added (same file, ASP.NET Core authorization-pipeline policy evaluation using `AuthorizationPolicyBuilder` + `IAuthorizationService`, consistent with existing admin tests):
- `DoctorRolePolicyAllowsDoctorAndRejectsAdminUserAndAnonymous` — Doctor passes Doctor policy; Admin/User/anonymous fail (covers 403-for-authenticated-non-doctor and unauthenticated-not-authorized at policy level).
- `DoctorWithoutConsentCannotRetrievePatientData` — doctor role alone is insufficient without consent.

Existing coverage retained/passing:
- Admin policy/endpoint authorization (`AdminAuditPaginationTests.AdminOnlyAuthorizationRemainsInPlace`).
- Consent scope filtering/empty+malformed fail-closed/expired/revoked denial (`DoctorConsentScopeTests`).
- Doctor media denied while owner media allowed+audited (`DoctorMediaAccessTests`).
- Doctor scan policy metadata-only behavior (`DoctorScanPolicyTests`).

## Test results

### Backend (focused)
- Command: `dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-restore --filter "FullyQualifiedName~Doctor|FullyQualifiedName~AdminAuditPaginationTests|FullyQualifiedName~DoctorMediaAccessTests" --logger "console;verbosity=minimal"`
- Result: **PASS — 22 passed, 0 failed, 0 skipped, total 22**

### Backend (full)
- Command: `dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-restore --logger "console;verbosity=minimal"`
- Result: **PASS — 195 passed, 0 failed, 5 skipped, total 200** (`MediScan.Tests.dll net9.0`)
- Skipped (5, opt-in Postgres; `MEDISCAN_TEST_POSTGRES` unset, **not passed**): `PostgresIntegrationTests.ConcurrentSelfDemotionsCannotRemoveBothAdministrators`, `CentralOtpSurvivesInstancesAndSharesFailureAndResendBudgets`, `ConcurrentCentralOtpClientsCannotDoubleIssueOrConsume`, `FreshProductionSchemaMigratesAndRoundTripsActualProviderTypes`, `ConcurrentRefreshClientsCanConsumeBearerOnlyOnce`

### Mobile scripts (existing, no installs)
From `apps/mobile`:
- `node scripts/test-session-security.cjs` — PASS (exit 0)
- `node scripts/test-capture-stability.cjs` — PASS (exit 0)
- `node scripts/test-notification-privacy.cjs` — PASS (exit 0)
- `node scripts/test-doctor-metadata-only.cjs` — PASS (exit 0)
- `node scripts/test-compare-policy.cjs` — PASS (exit 0)

Web-admin TS/build checks not run (no relevant web-admin source change).

## Mobile/web compatibility

- No frontend source changes. Web-admin contains no doctor-endpoint API calls; admin dashboard/navigation unaffected.
- Mobile doctor screens remain doctor-role workflows; doctor role retains access. Admin role no longer receives doctor endpoint access by role alone (intended). No mobile/web auth token/cookie contract changes.
- API authorization failures remain framework-standard (401 unauthenticated / 403 forbidden) for policy-protected endpoints.

## Future dual-role consideration (not implemented)

If a future requirement needs one account to act as both Admin and Doctor, handle as a separate design: explicit verified clinical-role assignment (not implicit admin inheritance), separate authorization policy, audited clinical access, and unchanged patient-consent/scope enforcement. No schema or dual-role support added now.

## Remaining authorization risks / notes

- No `WebApplicationFactory`/TestServer integration tests exist in the test project; pipeline behavior is verified via ASP.NET Core authorization policy evaluation + controller attribute assertions + service tests (consistent with existing repo pattern). Middleware-level 401/403 response wiring is not separately runtime-host tested here.
- Patient-side consent endpoints (`received/respond/revoke`) are intentionally available to any authenticated user but are scoped to the caller's own patient records by service queries.
- Role is represented as a single string claim/value (`User|Doctor|Admin`); multi-role claims are not supported by current design.
- Existing Postgres opt-in tests remain skipped when env var unset.

## Confirmation

- Clinical inference remains disabled; clinical policy unchanged.
- No SCIN/model/taxonomy/preprocessing/calibration/threshold/weights changed.
- Original repository untouched. No unrelated files staged/modified by APP-5.
