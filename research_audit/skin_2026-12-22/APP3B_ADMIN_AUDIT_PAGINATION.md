# APP-3B — Admin Audit Pagination Correctness

Date: 2026-12-25
Repository: `D:\MediScan\MediScan-AI-research`
Branch: `research/skin-experiments`
Starting HEAD: `e735402e4efd1d7287acbc7c7da38b0fa80cd909`
Commit subject: `fix(admin): report filtered audit pagination totals` (local only; no push)

## 1. Defect and root cause

`AdminController.GetAuditLogs` obtained only the current page from `IAuditService.GetLogsAsync` and set `totalCount = logs.Count`. Because the repository had already applied `Skip/Take`, `logs.Count` was the number of records on the current page (or zero on an empty page), not the number of records matching the filters. It also forced `totalPages` to at least 1 via `Math.Max(1, ...)`, so an empty filtered result reported one page instead of zero.

## 2. Actual filtering and pagination implementation

- `AuditService.GetLogsAsync` filters `AuditLogs` with `AsNoTracking` using:
  - `userId` exact match when non-empty;
  - `action` substring match (`Contains`) when non-empty;
  - `CreatedAt >= from` when `from` is supplied;
  - `CreatedAt <= to` when `to` is supplied.
- Filtering occurs before `OrderByDescending(a => a.CreatedAt)`, `Skip((page - 1) * pageSize)`, and `Take(pageSize)`.
- The same private `FilteredLogs(...)` query builder now feeds both:
  - `GetLogsAsync(...)` for the ordered page; and
  - `CountLogsAsync(...)` using EF Core `CountAsync()` for a database-side filtered count.
- `AdminController.GetAuditLogs` now calls `CountLogsAsync` for `totalCount` and calculates `totalPages = (int)Math.Ceiling((double)total / pageSize)`. It no longer derives totals from the returned page or clamps empty results to one page.
- Existing safe input validation remains unchanged: `page < 1` becomes `1`; `pageSize < 1` or `pageSize > 200` becomes `50`.
- The returned page query, filters, and `CreatedAt` descending ordering are unchanged. The response remains `ApiResponse<object>` with the same `items`, `totalCount`, `page`, `pageSize`, and `totalPages` properties (plus the existing `AuditLog` item schema).
- Web-admin `AuditPage.tsx` already consumes `totalCount`/`totalPages` from the API without locally recomputing them, and `Pagination` renders nothing for zero pages. No frontend source change was required.

## 3. Files changed

- `backend/MediScan.Core/Interfaces/IAuditService.cs` — added `CountLogsAsync` contract.
- `backend/MediScan.Infra/Repositories/AuditService.cs` — added shared `FilteredLogs` builder and database-side `CountLogsAsync`; page query uses the same builder.
- `backend/MediScan.API/Controllers/AdminController.cs` — `GetAuditLogs` uses the filtered count and computes zero pages for empty results.
- `backend/MediScan.Tests/AdminAuditPaginationTests.cs` — new regression tests.
- `backend/MediScan.Tests/PrescriptionReviewTests.cs` — test fake implements the new `IAuditService.CountLogsAsync` member; no behavior change.
- `research_audit/skin_2026-12-22/APP3B_ADMIN_AUDIT_PAGINATION.md` — this report.

## 4. Regression tests

`backend/MediScan.Tests/AdminAuditPaginationTests.cs` uses an in-memory SQLite fixture and real `AuditService`:

- `PagedResultsReportFullTotalAndDistinctOrderedRecords`: 7 matching records with page size 3; verifies `totalCount=7`, `totalPages=3`, distinct ordered pages, page 3 containing the final record, page 4 beyond the final page returning no records while still reporting `totalCount=7`/`totalPages=3`, and the exact existing response property schema.
- `FiltersReduceTotalCountBeforePagination`: verifies `userId`, action substring, `from`/`to` date range, and combined filters reduce `totalCount` and `totalPages` consistently with returned pages.
- `EmptyFilteredResultReturnsZeroCountAndZeroPages`: verifies no matching records returns empty items, `totalCount=0`, and `totalPages=0`.
- `InvalidPaginationInputRetainsExistingSafeDefaults`: verifies invalid page/page-size values fall back to page `1` and page size `50`.
- `AdminOnlyAuthorizationRemainsInPlace`: verifies `AdminController` retains `[Authorize(Roles = "Admin")]`, `GetAuditLogs` is not `[AllowAnonymous]`, and Admin policy succeeds for an Admin while Doctor, User, and anonymous principals are denied.

## 5. Exact verification results

- Focused tests:
  - Command: `dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-restore --filter "FullyQualifiedName~AdminAuditPaginationTests" --logger "console;verbosity=minimal"`
  - Result: **Passed 5, Failed 0, Skipped 0, Total 5**, 3 s.
- Full backend suite:
  - Command: `dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-restore --logger "console;verbosity=minimal"`
  - Result: **Passed 176, Failed 0, Skipped 5, Total 181**, 18 s.
  - The test build compiled `MediScan.Core`, `MediScan.Infra`, `MediScan.Operations`, `MediScan.Migrations.Postgres`, `MediScan.API`, and `MediScan.Tests`; no separate backend build was needed.
  - Skipped tests are the five opt-in `PostgresIntegrationTests` (`ConcurrentSelfDemotionsCannotRemoveBothAdministrators`, `CentralOtpSurvivesInstancesAndSharesFailureAndResendBudgets`, `ConcurrentCentralOtpClientsCannotDoubleIssueOrConsume`, `FreshProductionSchemaMigratesAndRoundTripsActualProviderTypes`, `ConcurrentRefreshClientsCanConsumeBearerOnlyOnce`) because `MEDISCAN_TEST_POSTGRES` is unset. They were not claimed as passing.
- Web-admin TypeScript check and production build were not rerun because no frontend files changed.

## 6. Remaining limitations

- Five PostgreSQL integration tests remain skipped without an isolated PostgreSQL test database; no live/non-disposable database was used.
- Count and page queries are two sequential database queries sharing the same filter builder; a concurrent audit insert between them could produce a transient count/page-size mismatch. This matches the existing pattern used by the other admin paginated endpoints and does not affect the correctness of filtered totals in steady state.
- Ordering remains `CreatedAt` descending, matching prior behavior; records with identical timestamps have no additional tie-breaker.

## 7. Confirmations

- Authorization is unchanged: `AdminController` remains `[Authorize(Roles = "Admin")]`, and no Doctor/Admin role semantics were touched.
- Audit event creation, retention, redaction, retention purge behavior, and query access policy were not changed.
- API response shape and property names are preserved; only `totalCount` and `totalPages` values are corrected.
- No changes were made to AI-server, mobile authentication, web-admin cookie authentication, consent behavior, scan policy, models, taxonomies, or dependencies.
- `Untitled2.ipynb`, Phase B/C research work, historical reports, SCIN files/processes, and the protected original repository were not touched. Unrelated pre-existing work remains unmodified and unstaged.
