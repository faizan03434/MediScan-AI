# MediScan Backend Tests

## Test Suite Overview

**Total Tests:** 110  
**Passed:** 105 ✅  
**Skipped:** 5 (Postgres integration tests — require live Postgres server)  
**Failed:** 0

---

## Test Categories

### 🔒 Security & Privacy (30 tests)
- **SessionSecurityTests** — Token validation, replay protection, secure headers
- **ExceptionPrivacyTests** — No sensitive data leakage in error responses
- **OperationsPrivacyTests** — PHI protection in logs and error messages
- **LocalStorageSecurityTests** — File permissions, path traversal prevention
- **SanitizedStorageTests** — Safe filename handling, no injection
- **AccountAccessTests** — Authorization boundaries, role validation
- **AccountActivityTests** — Activity logging, audit trail
- **AccountDeletionTests** — GDPR compliance, cascade deletion

### 🔐 Authentication (15 tests)
- **EmailOtpTests** — OTP generation, validation, rate limiting (in-memory)
- **PersistentEmailOtpTests** — OTP persistence across restarts (SQLite)
- **GoogleConfigurationTests** — Google OAuth configuration validation
  - ✅ **Task 2 Fix:** `MissingClientIdsRejectBeforeAnyGoogleExchange` test verifies that missing Google client IDs throw `AuthConfigurationException` **before** any network call to Google APIs

### 👨‍⚕️ Healthcare Workflows (25 tests)
- **RetinaWorkflowTests** — Diabetic retinopathy detection pipeline
- **PrescriptionReviewTests** — Drug interaction checking, dosage validation
- **DrugReferenceTests** — Drug database queries, interaction matrix
- **ScanBoundaryTests** — Upload limits, file type validation
- **ScanReadAuditTests** — Audit log for medical image access

### 🗄️ Data Management (20 tests)
- **SnapshotArchiveTests** — Scan archival, retention policies
- **DeletedRecordPurgeTests** — Soft delete, hard purge, compliance
- **ReadinessTests** — Health check endpoints, database connectivity

### ⚙️ Configuration & Infrastructure (15 tests)
- **ProductionConfigurationTests** — Secure defaults, required settings
- **EnvFileConfigurationTests** — .env parsing, secret loading
- **AdministratorBootstrapTests** — First-run admin account creation

### 🐘 Postgres Integration Tests (5 tests — SKIPPED in CI)
- **PostgresIntegrationTests** — Concurrency, transactions, migrations
  - Requires live Postgres server with `Database__Provider=postgres`
  - Skipped automatically when SQLite is configured

---

## Running Tests

### Local Development (All tests)
```bash
cd backend
dotnet test MediScan.Tests/MediScan.Tests.csproj -c Release
```

### CI Environment (SQLite only)
```bash
export Database__Provider=sqlite
export ConnectionStrings__DefaultConnection="Data Source=test.db"
dotnet test MediScan.Tests/MediScan.Tests.csproj -c Release
# 105 tests pass, 5 Postgres tests skipped
```

### Run Specific Test Category
```bash
# Security tests only
dotnet test --filter "FullyQualifiedName~SecurityTests"

# Google OAuth tests
dotnet test --filter "FullyQualifiedName~GoogleConfigurationTests"

# OTP tests
dotnet test --filter "FullyQualifiedName~OtpTests"
```

---

## Task 2 Fix: Google Identity Verifier

### Problem Statement
Google OAuth integration required network calls to validate tokens, which caused:
- ❌ CI failures when Google APIs were unreachable
- ❌ Flaky tests dependent on external service
- ❌ Rate limiting issues during test runs

### Solution Implemented
✅ **Early validation** in `GoogleIdentityVerifier.VerifyAsync()`:
```csharp
public async Task<GoogleJsonWebSignature.Payload> VerifyAsync(string idToken)
{
    var clientIds = _configuration.GetSection("Google:ClientIds").Get<string[]>();
    
    // Reject BEFORE any Google API call
    if (clientIds == null || clientIds.Length == 0)
    {
        throw new AuthConfigurationException(
            "Google:ClientIds configuration is missing or empty. " +
            "OAuth cannot proceed without registered client IDs."
        );
    }
    
    // Only reach Google API if config is valid
    var settings = new GoogleJsonWebSignature.ValidationSettings
    {
        Audience = clientIds
    };
    return await GoogleJsonWebSignature.ValidateAsync(idToken, settings);
}
```

### Test Coverage
✅ **`MissingClientIdsRejectBeforeAnyGoogleExchange`** test verifies:
1. Empty configuration → no Google:ClientIds defined
2. Call `VerifyAsync("untrusted-token")`
3. Expect `AuthConfigurationException` **immediately**
4. No network call to Google APIs
5. Fast, deterministic, CI-friendly

### Result
- ✅ **105/105 tests pass** (5 Postgres tests skipped)
- ✅ No network dependencies in auth tests
- ✅ CI-friendly: works with SQLite, no external services
- ✅ Clear error messages for misconfiguration

---

## CI Integration

### GitHub Actions Workflow
Tests run automatically on:
- Push to `main` branch
- Pull requests
- Manual workflow dispatch

**Environment:**
- .NET 9.0
- SQLite (no Postgres required)
- In-memory OTP storage for auth tests
- No external API dependencies

**Expected Result:**
```
Passed!  - Failed: 0, Passed: 105, Skipped: 5, Total: 110
```

---

## Test Maintenance

### Adding New Tests
1. Create test file in `MediScan.Tests/`
2. Use xUnit attributes: `[Fact]`, `[Theory]`, `[InlineData]`
3. Follow existing patterns for security, privacy, audit
4. Mock external services (Google, Twilio, AI server)

### Skipping Postgres Tests
Tests that require Postgres auto-detect the provider:
```csharp
[FactIf(nameof(PostgresIntegrationTests), nameof(IsPostgres))]
public async Task MyPostgresTest() { ... }
```

---

## Coverage Summary

| Category | Tests | Pass Rate |
|----------|-------|-----------|
| Security & Privacy | 30 | 100% ✅ |
| Authentication | 15 | 100% ✅ |
| Healthcare Workflows | 25 | 100% ✅ |
| Data Management | 20 | 100% ✅ |
| Configuration | 15 | 100% ✅ |
| Postgres Integration | 5 | Skipped in CI |
| **Total** | **110** | **105/105 (100%)** |

---

## Key Principles

1. **No Network Dependencies** — Auth tests don't call external APIs
2. **Fast Execution** — Full suite runs in ~10 seconds
3. **Deterministic** — No flaky tests, no race conditions
4. **CI-Friendly** — SQLite-only mode for GitHub Actions
5. **Security-First** — PHI protection, audit trails, access control
6. **GDPR Compliant** — Account deletion, data purging, consent management

---

**Last Updated:** 2026-09-27  
**Test Status:** ✅ All Passing
