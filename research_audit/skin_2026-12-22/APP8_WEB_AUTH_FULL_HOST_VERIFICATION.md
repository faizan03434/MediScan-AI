# APP-8 — Full-Host Web-Admin Cookie Authentication and CSRF Lifecycle Verification

Date: 2026-12-26 (local)
Repository: `D:\MediScan\MediScan-AI-research`
Protected original repository (read-only, never modified): `D:\MediScan\MediScan-AI`
Branch: `research/skin-experiments`
HEAD before APP-8 commit: `fbfbe8d1df979386893c60e7a5287956b87e2de6` (`test(integration): verify full ASP.NET scan API flow`)

**Evidence convention:** `Verified` = executed against a real Kestrel process or exact command in this repository; `Implemented` = changed in this worktree; `Recommendation` / `Limitation` = not implemented or not covered.

---

## 1. Executive summary

**Verified:** The complete web-admin cookie authentication and CSRF lifecycle was exercised through real Kestrel HTTP (Development) and real Kestrel HTTPS (Production) using a disposable, isolated full-host fixture. All 13 APP-8 full-host tests passed:

- CSRF bootstrap, HttpOnly cookie, pairing, cross-session/tampered/unknown token rejection.
- Admin web login cookie issuance, no token in JSON body, hash-only refresh storage, `/me` restoration, role denial for Doctor/User, generic invalid-credential response, refresh-token cleanup on denied login.
- `/me` rejection of missing, malformed, expired, wrong-key, and security-stamp-invalidated access cookies; refresh rejection after stamp rotation with cookie clearing.
- Development vs Production Secure/SameSite/path/custom-cookie-name/lifetime behavior.
- Production HTTPS credentialed CORS with explicit origins, untrusted-origin rejection (GET/POST preflight), missing Origin/Referer not bypassing CSRF.
- Post-auth CSRF validation for admin mutations, refresh, and logout; cross-session and cookie/token mismatch rejection; invalid CSRF has no side effects on refresh rows, cookies, or session.
- Refresh rotation, old-token replay reuse detection (revokes all active refresh tokens for the user), session-B revocation after reuse, missing/invalid/oversized/expired refresh clearing, expired-access-cookie refresh flow with anonymous vs authenticated CSRF binding.
- Logout revocation/clearing, expired-access-cookie logout, missing-refresh logout, repeated idempotent logout, and documented stateless access-JWT behavior until expiry.
- Mobile Bearer login/profile/refresh/reuse/revoke unchanged; cookie promotion only without `Authorization`; invalid explicit Bearer not replaced by cookie; cookie-only mobile route CSRF behavior.
- Auth rate limit still enforced (30 permits per 10-minute fixed window per IP; 31st `GET /auth/web/csrf` returns 429).
- Web-admin frontend contract (`api.ts`, `adminService.ts`, `authStore.ts`, `App.tsx`) and static no-JS-token-storage checks.
- No test password, JWT, cookie value, CSRF token, JWT secret, AI key, DB path, stack trace, or `Exception`/`SQLite` text appeared in tested response bodies, non-`Set-Cookie` headers, or captured API host logs.

**Implemented (narrow concrete fixes found by real-host probes):**

1. Web-admin `authStore.login` cached a pre-login CSRF token and retained it after authentication; because antiforgery tokens are identity-bound, the next authenticated unsafe request received `403 Invalid or missing CSRF token.` Fixed by clearing the cached CSRF token after successful login.
2. Web-admin refresh retry and logout could send an authenticated CSRF token after the access cookie had expired, while the request was anonymous, producing `403`. Fixed by clearing the token before fetching a fresh anonymous token / refreshing, clearing after refresh rotation, and clearing before logout.
3. `/api/v1/auth/web*` responses lacked `Cache-Control: no-store`. Added a narrow middleware header for that path prefix only, covering success and handled error/throttle paths.
4. Production `GET /api/v1/auth/web/csrf` returned 500 during initial plain-HTTP probing. Root cause diagnosed with temporary diagnostic logging: Production forces `AntiforgeryOptions.Cookie.SecurePolicy = Always`, and ASP.NET antiforgery throws `InvalidOperationException: The antiforgery system has the configuration value AntiforgeryOptions.Cookie.SecurePolicy = Always, but the current request is not an SSL request.` over non-SSL HTTP. This is expected fail-closed behavior, not an over-HTTPS defect; Production verification runs over real TLS with an ephemeral loopback certificate. Temporary diagnostic logging was reverted; `ExceptionMiddleware.cs` is unchanged.

**Not changed / not claimed:**

- No authentication, authorization, CSRF, refresh-reuse, rate-limit, CORS, or mobile Bearer control was weakened or bypassed; no production auth backdoor added.
- No dependency installation, upgrade, version change, or lockfile change.
- No SCIN data/manifests/scripts/downloader/finalizer, models/weights/taxonomies/preprocessing/calibration/thresholds/inference files touched.
- No Git reset, clean, rebase, amend, history rewrite, or push.
- The 5 PostgreSQL integration tests remain skipped (no live PostgreSQL used) and are **not** claimed as passed.
- No global security-header expansion (CSP/HSTS/X-Frame/Referrer-Policy/X-Content-Type-Options middleware) was added; see Limitations.

---

## 2. Baseline and safety checks

- Verified repository root, branch, HEAD, existing commits, and full `git status --short` before work.
- Preserved all pre-existing user work untouched and uncommitted: modified `Untitled2.ipynb`, Phase B/C AI-server directories/scripts, historical `research_audit` reports, examples, etc.
- Protected repository `D:\MediScan\MediScan-AI` was never modified.
- App-8 changes were limited to:
  - `backend/MediScan.Tests/WebAuthFullHostIntegrationTests.cs` (new)
  - `backend/MediScan.API/Program.cs` (no-store header only)
  - `apps/web-admin/src/services/api.ts` (refresh retry CSRF clearing)
  - `apps/web-admin/src/store/authStore.ts` (login/logout CSRF clearing)
  - this report
- No real credentials, developer database, external AI/SMTP/Azure/OpenFDA services, or production certificates were used.

---

## 3. Web-auth routes, cookies, and CSRF contract verified

### 3.1 Routes

| Route | Auth | CSRF | Verified behavior |
|---|---|---|---|
| `GET /api/v1/auth/web/csrf` | Anonymous | Safe method, not blocked | Issues antiforgery cookie + request token in JSON; repeatable; rate-limited by `auth` policy; `Cache-Control: no-store`. |
| `POST /api/v1/auth/web/login` | Anonymous | Required | Admin-only: sets HttpOnly access/refresh cookies; JSON has `accessToken: ""`, `refreshToken: ""`, user, `expiresAt`; non-admin (Doctor/User) returns 403 `Admin access required.`, sets no cookies, and revokes its freshly issued refresh token; invalid email/password return identical generic 401 with no cookies. |
| `POST /api/v1/auth/web/refresh` | Refresh cookie (anonymous allowed) | Required | Rotates access+refresh cookies; redirects response tokens to empty strings; missing/invalid/expired/revoked/reused refresh returns controlled 401 and expires auth cookies; old refresh row stores `ReplacedByToken = SHA-256(new refresh)`; reuse revokes all active refresh tokens for that user. |
| `POST /api/v1/auth/web/logout` | Deliberately no `[Authorize]` | Required | Revokes refresh cookie when present (or clears malformed), always clears auth cookies, returns 200 `Signed out.`; works with expired access or missing refresh; repeated logout idempotent. |
| `GET /api/v1/auth/web/me` | `[Authorize]` (any role) | Safe method | Restores user profile from cookie-promoted JWT; 401 for anonymous/invalid/expired/wrong-key/stamp-invalidated access cookie; `no-store`. |
| `/api/v1/admin/*` | `[Authorize(Roles="Admin")]` in controller | Cookie-authenticated unsafe requests require CSRF; Bearer-only exempt | Cookie admin mutations require valid CSRF; unauthorized role denied; successful user status PATCH audited with acting admin id. |

Cookie→Bearer promotion occurs in JWT `OnMessageReceived` only when no `Authorization` header is present. A supplied `Authorization` header always wins, and an invalid explicit Bearer is not replaced by a valid cookie.

### 3.2 Cookie attributes

| Cookie | Default name | Default path | Flags / lifetime |
|---|---|---|---|
| Access | `MediScanWeb.AccessToken` | `/` | HttpOnly, host-only, SameSite configurable (default `Lax`), `Secure` always outside Development or when configured / SameSite=None in Development, `MaxAge = Jwt:ExpiryMinutes` (tests 5/7/11/15 min). |
| Refresh | `MediScanWeb.RefreshToken` | `/api/v1/auth/web` | HttpOnly, host-only, same SameSite/Secure rules, `MaxAge = Jwt:RefreshTokenExpiryDays` (tests 1/2/3 days), stored server-side only as SHA-256 hash. |
| CSRF | `MediScanWeb.Csrf` | `/` | HttpOnly, host-only, same SameSite, `SecurePolicy = Always` outside Development or SameSite=None, otherwise `SameAsRequest`; header name `X-CSRF-TOKEN`. |

Custom cookie names/paths (`App8.Access`, `App8.Refresh`, `/api/v1`, `/api/v1/auth/web`) were verified over HTTPS; logout/clear expires both configured paths and legacy default paths when they differ.

### 3.3 CSRF middleware ordering/policy

- `WebAuthCsrf.RequiresValidation`: unsafe methods (`not GET/HEAD/OPTIONS/TRACE`) on `/api/v1/auth/web*` always require validation; also any cookie-authenticated request.
- `CaptureRequirement` runs **before** authentication so cookie promotion cannot hide cookie origin.
- `ValidateAsync` runs **after** authentication to bind tokens to the authenticated identity, before authorization/rate limiter/controllers.
- Invalid/missing token returns 403 `{"success":false,"message":"Invalid or missing CSRF token."}` with no controller side effects.
- Mobile Bearer-only requests remain exempt unless the request path is `/api/v1/auth/web*`.

---

## 4. Full-host fixture and isolation design

New file: `backend/MediScan.Tests/WebAuthFullHostIntegrationTests.cs`.

- **Real host process:** each test launches the built `MediScan.API.dll` via `dotnet MediScan.API.dll --urls http(s)://127.0.0.1:<free port>` with output/error capture. Readiness polls `GET /api/v1/health`.
- **Dynamic loopback port:** port reserved then released via `TcpListener(IPAddress.Loopback, 0)`; bound to `127.0.0.1`.
- **Disposable temp root:** `%TEMP%/mediscan-app8-<label>-<guid>/` containing SQLite DB, Data Protection key directory, OTP DB, deletion ledger, local storage, and HTTPS PFX. Cleanup kills the child process tree and deletes the temp directory.
- **Runtime-random test secrets:** JWT secret (32 random bytes hex), JWT issuer/audience, AI server API key, certificate password, user passwords, cookie/CSRF values. Sensitive values are tracked in memory and never written to test output; failure diagnostics replace tracked values with `[redacted]`.
- **Random Identity provisioning:** Admin/Doctor/User created via `UserManager`/`RoleManager` against the same temp SQLite DB (`Pooling=False`) with runtime-random passwords and emails; no fixed demo credentials used.
- **Real TLS for Production:** ephemeral RSA-2048 self-signed PFX with SAN `localhost` + `127.0.0.1`; Kestrel configured through `Kestrel:Certificates:Default:Path/Password`; readiness and test `HttpClient` accept only loopback requests with the exact generated certificate thumbprint.
- **Environment isolation:** `ASPNETCORE_ENVIRONMENT`/`DOTNET_ENVIRONMENT` set to Development or Production; provider `sqlite`; external Azure/OpenAI/OpenFDA/SMTP/Google values blank; `Recommendation:Enabled=false`; AI URL `http://127.0.0.1:1`; `AllowedHosts=127.0.0.1`.
- **Production startup:** invokes the API's own `--initialize-database` maintenance step (migrations + roles) before starting Kestrel, matching Production not running the Development seeder.
- **Development startup:** runs existing migrations/seeder, but tests authenticate only the randomly provisioned test users.
- **Per-browser cookie jars:** `TestCookieJar` enforces path matching, Secure-only-over-HTTPS, host-only (no Domain), and expiry removal; `HttpClientHandler.UseCookies=false` so tests manually model browsers and can override/remove individual cookies. Explicit Origin/Referer/CSRF/Bearer/header controls allow cross-session and mismatch probes.
- **Cleanup verification:** after test runs, no `mediscan-app8-*` temp directories remained and no `MediScan.API` host processes remained.

---

## 5. APP-8 test coverage (13 tests, all passed)

Command: `dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-build --filter "FullyQualifiedName~WebAuthFullHostIntegrationTests" --logger "console;verbosity=minimal"`
Result: **Passed 13, Failed 0, Skipped 0, Total 13** (duration 3 m 57 s).

| Test | Real-host coverage verified |
|---|---|
| `CsrfBootstrap_RealHttp_IsRepeatableIssuesHttpOnlyCookieAndRejectsUnpairedTokens` | Development HTTP CSRF bootstrap 200 with HttpOnly/Lax/non-Secure/path-`/`/host-only cookie, `no-store`, no JWT in body, repeat bootstrap with existing cookie reuses or reissues valid cookie; token without cookie 403; cookie without token 403; tampered token 403; cross-session token 403; unknown anonymous token on logout 403; safe anonymous `/web/me` returns 401 not 403 and `no-store`; valid token+cookie logout returns 200 `Signed out.`; no secrets in body/headers/logs. |
| `WebLogin_RealHttp_AdminGetsHttpOnlyCookiesAndRestoresSessionWithoutTokenLeakage` | Admin login with 7 min access / 2 day refresh lifetime; cookie attributes, JSON tokens empty, user/`expiresAt` present, refresh token stored only as SHA-256 hash with security stamp; `/web/me` restores profile without Set-Cookie or JWT in body; `/admin/stats` works via cookie; pre-login CSRF token rejected 403 after authentication; session remains usable; logs clean. |
| `WebLogin_RealHttp_RejectsNonAdminAndInvalidCredentialsWithoutUsableSession` | Doctor and User web login return 403 `Admin access required.`, no access/refresh cookie emitted or stored, refresh row revoked, `/web/me` 401; wrong password and unknown email return identical 401 `Invalid email or password.` with no auth cookies and no refresh-token rows created for the targeted admin; logs clean. |
| `WebMe_RealHttp_RejectsMissingInvalidExpiredAndStampInvalidatedAccessCookies` | Anonymous `/web/me` 401; malformed cookie value 401; expired JWT (same key) 401 for cookie and Bearer; JWT signed by a different runtime key 401; rotating DB `SecurityStamp` invalidates existing access cookie 401; refresh then fails 401 `Session invalidated. Sign in again.` and clears auth cookies; `/web/me` 401 afterward; no leaks/log secrets. |
| `WebCookieConfig_RealHttps_AppliesCustomNamesPathsSameSiteStrictSecureAndLifetimes` | Development HTTPS with custom names `App8.Access`/`App8.Refresh`, paths `/api/v1` and `/api/v1/auth/web`, SameSite Strict, Secure true, 11 min / 3 day lifetimes; CSRF cookie Secure+Strict; `/web/me` and admin route work; logout expires custom paths and legacy default paths with correct Secure/HttpOnly/SameSite; session invalid afterward. |
| `ProductionHost_RealHttps_IssuesSecureCookiesEnforcesCsrfAndCorsExplicitOrigins` | Production HTTPS: Secure Lax cookies with configured lifetimes; allowed Origin gets exact `Access-Control-Allow-Origin` + `Access-Control-Allow-Credentials: true`; untrusted Origin gets no CORS headers on GET or preflight (no wildcard); allowed preflight allows POST and `x-csrf-token`; login works without Origin/Referer header (CSRF still token-based); cookie admin PATCH without CSRF 403 with no DB change even with allowed Origin or missing Origin/Referer; untrusted Origin + valid CSRF executes mutation but response has no CORS headers; allowed Origin + valid CSRF PATCH 200 and audit/session OK; `/web/me` `no-store` with exact CORS origin; no leaks/log secrets. |
| `WebCsrf_AfterAuthentication_RequiresValidTokenForMutationsAndNeverBypassesRefreshOrLogout` | Post-login stale pre-login token 403; missing token 403; invalid token 403; token from another admin's session 403; another jar's token/cookie pair mismatch 403; all leave target user active; valid token+cookie PATCH 200 deactivates target; invalid/missing CSRF on refresh/logout 403 with empty Set-Cookie and refresh-row snapshot unchanged (`Token`, `RevokedAt`, `ReplacedByToken`) and session still valid; bootstrap GET remains 200 `no-store`; logs clean. |
| `WebCsrf_ExplicitBearerRetainsPrecedenceAndInvalidBearerIsNotReplacedByCookie` | Invalid explicit Bearer with valid cookie on `/web/me` and admin PATCH returns 401 and no mutation; valid mobile Bearer for a second admin authenticates PATCH without CSRF, response 200, DB audit row `Admin.UpdateUserStatus` has acting user = Bearer admin; User Bearer on `/web/me` returns User profile not cookie Admin; User Bearer admin PATCH 403; mobile login emits no Set-Cookie. |
| `WebRefresh_RealHttp_RotatesCookiesRejectsReuseAndClearsOnMissingOrInvalidRefresh` | Rotation issues new access+refresh values, old refresh row revoked with `ReplacedByToken = SHA-256(new)`, new row active hashed; replay of old refresh 401 reuse, clears auth cookies, no active refresh tokens remain; session B's token then fails 401 `expired or revoked` clears cookies; missing refresh 401 `Missing refresh token.` clears; invalid and oversized refresh 401 `Invalid refresh token.` clears; expired access cookie path: stale authenticated CSRF refresh 403 no rotation/no cookie change, fresh anonymous CSRF refresh 200 rotates, token then stale after re-authentication on logout 403, fresh authenticated CSRF logout 200 clears; expired refresh row 401 `expired or revoked` clears without marking row revoked; logs clean. |
| `WebLogout_RealHttp_RevokesRefreshClearsCookiesHandlesExpiredAccessAndDocumentsStatelessAccess` | Logout 200 `Signed out.`, clears auth cookies, revokes refresh row; `/web/me` and `/admin/stats` 401; refresh missing 401; replaying revoked refresh cookie 401; replaying saved access JWT on `/web/me` returns 200 until expiry (stateless access documented); expired-access logout old authenticated CSRF 403 with refresh row still active, fresh anonymous CSRF logout 200 revokes refresh and clears; missing refresh logout 200 clears; repeated logout 200 idempotent; logs clean. |
| `MobileBearer_RealHttp_RemainsUnaffectedByWebCookiesAndCsrf` | Mobile login returns tokens in body and no Set-Cookie; Bearer profile GET + unsafe profile PUT succeed without CSRF; User Bearer `/admin/stats` 403, Admin Bearer 200; mobile refresh rotates body tokens no cookies, reuse 401; mobile revoke 200 no cookies, subsequent refresh 401; cookie-only promotion makes mobile profile GET 200 and unsafe GET/PUT CSRF-protected (PUT without CSRF 403 no DB change, with CSRF 200 and DB updated); cookie-only mobile refresh 403 CSRF, with CSRF + empty body 401; invalid explicit Bearer with cookie 401; logs clean. |
| `AuthRateLimit_RealHttp_StillRejectsExcessCsrfBootstrapRequests` | 30 `GET /auth/web/csrf` requests return 200; 31st returns 429; 429 response has `no-store` and no secret/exception/database leakage; logs clean. |
| `WebAdminFrontend_Contract_UsesCookieSessionAndClearsCsrfAroundIdentityChanges` | Static source contract on `api.ts`, `adminService.ts`, `authStore.ts`, `App.tsx`: `withCredentials: true`, `/auth/web/csrf`, `X-CSRF-TOKEN`, `/auth/web/login|me|logout`, `adminService.me()`, startup `checkAuth` via `useEffect`; refresh block order `clearCsrfToken` → `getCsrfToken` → POST `/auth/web/refresh` → `clearCsrfToken`; login clears CSRF after successful login; logout clears CSRF before logout call; no `localStorage.setItem`, `sessionStorage`, `document.cookie`, `Authorization`, or `Bearer` anywhere in web-admin `src`; only legacy-token reference is one-time `localStorage.removeItem(LEGACY_TOKEN_KEY)`; no `accessToken`/`refreshToken` references in `adminService.ts`. |

---

## 6. Defects found and narrow fixes applied

### 6.1 Frontend CSRF identity binding (two demonstrated defects)

Antiforgery request tokens are bound to the authenticated identity by ASP.NET Core antiforgery. Real Kestrel probes demonstrated:

1. **Login retained an anonymous token:** `authStore.login` called `getCsrfToken()` before login and cached that token; after login the identity changed, so the next authenticated admin mutation sent the pre-login token and received 403. The server contract test (`WebLogin_RealHttp_...`, `WebCsrf_AfterAuthentication_...`) confirms the stale pre-login token is rejected after login.
2. **Expired-access refresh/logout sent an authenticated token while anonymous:** after the access cookie expires/is absent, refresh and logout requests are anonymous (refresh is cookie-only in body; logout is not `[Authorize]`), so a cached authenticated CSRF token is rejected 403. The server contract test (`WebRefresh_RealHttp_...`, `WebLogout_RealHttp_...`) confirms the stale token 403/no side effects and fresh anonymous token success, and that the post-refresh session must then fetch a new authenticated token for unsafe writes.

**Narrow fixes implemented:**

- `apps/web-admin/src/store/authStore.ts`: `clearCsrfToken()` after successful `adminService.login`; `clearCsrfToken()` before `adminService.logout()`.
- `apps/web-admin/src/services/api.ts`: in the refresh retry block, `clearCsrfToken(); await getCsrfToken(); await api.post('/auth/web/refresh'); clearCsrfToken();`.

No backend auth/CSRF semantics were changed; the backend already enforced the correct identity binding.

### 6.2 Missing `Cache-Control: no-store` on web-auth responses

- **Defect:** `/api/v1/auth/web*` responses (profile/session/cookie-bearing JSON and errors) had no `Cache-Control: no-store`.
- **Fix (`backend/MediScan.API/Program.cs`):** in the existing middleware immediately after CORS and before CSRF capture, if `context.Request.Path.StartsWithSegments("/api/v1/auth/web")`, set `Cache-Control: no-store`.
- **Scope:** only `/api/v1/auth/web*`; this covers successful responses, 401/403, rate-limit 429, and handled exceptions because the middleware sits inside `ExceptionMiddleware` and headers are not cleared on handled errors. Admin mutation responses (`/api/v1/admin/*`) and other API routes are intentionally not given this header by APP-8.

### 6.3 Production plain-HTTP probe 500 (diagnosed, not a code defect)

- Initial Production probe of `GET /api/v1/auth/web/csrf` over plain HTTP returned 500.
- Temporary diagnostic logging in `ExceptionMiddleware` (subsequently fully reverted; file clean in diff) showed:
  `InvalidOperationException: The antiforgery system has the configuration value AntiforgeryOptions.Cookie.SecurePolicy = Always, but the current request is not an SSL request.`
  from `AuthController.WebCsrf` (`antiforgery.GetAndStoreTokens`).
- Cause: Production config forces `AntiforgeryOptions.Cookie.SecurePolicy = Always` (`WebAuthCookies.ConfigureAntiforgery`), and ASP.NET Core antiforgery fails closed if asked to issue a Secure=Always antiforgery cookie on a non-SSL request.
- **Resolution for verification:** Production fixture runs real HTTPS on loopback with an ephemeral certificate and exact-thumbprint validation; `/csrf`, login, CORS, CSRF, and cookie Secure flags all passed over TLS. This is expected fail-closed behavior over insecure transport, not a Production HTTPS functional bug.
- Deployment note: when TLS terminates upstream, the API must see HTTPS (directly or via correct forwarded-proto configuration) or antiforgery may fail closed; this existing production constraint is documented in APP-2 and was not changed.

---

## 7. Validation commands and exact results

### 7.1 Backend builds

| Command | Result |
|---|---|
| `dotnet build backend\MediScan.API\MediScan.API.csproj -c Release --no-restore --nologo -v q` | Build succeeded, 0 Warning(s), 0 Error(s) |
| `dotnet build backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-restore --nologo -v q` | Build succeeded, 0 Warning(s), 0 Error(s) |

### 7.2 APP-8 focused full-host tests

Command:
`dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-build --filter "FullyQualifiedName~WebAuthFullHostIntegrationTests" --logger "console;verbosity=minimal"`

Result: **Passed 13, Failed 0, Skipped 0, Total 13**; duration 3 m 57 s.

### 7.3 Full backend test suite

Command:
`dotnet test backend\MediScan.Tests\MediScan.Tests.csproj -c Release --no-build --logger "console;verbosity=minimal"`

Result: **Passed 252, Failed 0, Skipped 5, Total 257**; duration 3 m 50 s.

The 5 skipped tests are the pre-existing `PostgresIntegrationTests` requiring a live PostgreSQL instance:
- `ConcurrentSelfDemotionsCannotRemoveBothAdministrators`
- `CentralOtpSurvivesInstancesAndSharesFailureAndResendBudgets`
- `ConcurrentCentralOtpClientsCannotDoubleIssueOrConsume`
- `FreshProductionSchemaMigratesAndRoundTripsActualProviderTypes`
- `ConcurrentRefreshClientsCanConsumeBearerOnlyOnce`

They are **not** claimed as passed; APP-8 full-host tests use disposable SQLite only.

### 7.4 Web-admin frontend build

Command (from `apps/web-admin`): `npm run build` (`tsc && vite build`)
Result: **SUCCESS** — TypeScript check passed; Vite transformed 1081 modules; output `dist/index.html`, `dist/assets/index-DzwREbuo.css`, `dist/assets/index-DPsGc6Ul.js`; built in 43.14 s. Only existing Vite chunk-size warning (`>500 kB` chunk after minification); no errors. `apps/web-admin/src` changes are limited to the two CSRF-clearing edits; no dependency/lockfile changes.

### 7.5 Mobile verification scripts and type-check

All run from `apps/mobile` against existing installed dependencies; no installs/upgrades:

| Command | Result |
|---|---|
| `node scripts/test-session-security.cjs` | PASS: concurrent refresh, retry limit, expiry cleanup, login/logout races, latest-token revocation and private-store isolation |
| `node scripts/test-capture-stability.cjs` | PASS: motion, invalid signals, eligibility and person framing prevent unsafe auto-capture; malformed or contradictory server evidence cannot authorize capture |
| `node scripts/test-notification-privacy.cjs` | PASS: generic reminder payloads, logout/schedule races, cleanup, unsupported platforms and private-route coverage |
| `node scripts/test-doctor-metadata-only.cjs` | PASS: doctor screens are metadata-only, no owner-media fetches, and empty explicit scan-type selections are blocked |
| `node scripts/test-compare-policy.cjs` | PASS: compare screen preserves null confidence and does not fabricate a clinical trend |
| `npx tsc --noEmit` | Exit 0 (no TypeScript errors) |

---

## 8. Security/leakage checks and observations

- **No-store:** verified `Cache-Control: no-store` on web-auth responses: CSRF bootstrap (200), login success (200), login rejection/non-admin (401/403), refresh rotation (200), refresh failures (401/403), logout (200), `/web/me` (200/401), rate-limit 429, and Production HTTPS responses. Admin mutation routes are not asserted `no-store` in APP-8.
- **Response body/header leakage assertions:** across tests, responses were checked for absence of test passwords, access/refresh token values, CSRF tokens, JWT secret, AI API key, "JWT-looking" `eyJ` token bodies where expected, `Exception`, `StackTrace`, `SQLite`/`Sqlite`, `at MediScan`, `InnerException`, `Data Source=`, and secret substrings in non-`Set-Cookie` headers. `Set-Cookie` is the intended secret transport and is excluded from header secret checks.
- **Host log leakage:** captured child-process stdout/stderr checked for absence of tracked random passwords/cookies/CSRF/JWTs/secret values, literal `eyJ`, and `Data Source=`. Diagnostic failure output (not needed on passing runs) redacts tracked sensitive values.
- **Headers:** API responses did not leak exception/database details in headers. This repository does not have a global security-header middleware: `UseHsts` is not configured in `Program.cs`; `X-Content-Type-Options: nosniff` is set only by `MediaController`; no global `X-Frame-Options`/`Referrer-Policy`/`CSP` middleware exists. APP-8 did not add global header policy (out of scope / would affect all API routes); deployments should provide appropriate reverse-proxy headers/HSTS and CSP for the web-admin frontend. This is recorded as a limitation/owner decision rather than claimed as verified present.
- **Production behavior:** `UseHttpsRedirection` is enabled outside Development; antiforgery cookie `SecurePolicy = Always` outside Development; auth cookies forced Secure outside Development regardless of config. Plain HTTP to Production web CSRF fails closed with 500 (see §6.3).
- **CORS:** Production allows only configured explicit origins with credentials; no wildcard. Untrusted origins receive no `Access-Control-Allow-Origin`/`Access-Control-Allow-Credentials` on GET or preflight. Development allows `localhost` ports 8081/5173/3000/19006 plus configured origins. CSRF protection is token-based, not Origin/Referer-based: requests with missing/untrusted Origin still require valid CSRF for cookie unsafe requests, and a valid CSRF token + untrusted Origin can execute server-side but the browser cannot read the response due to absent CORS headers.

---

## 9. Limitations and owner decisions

1. **PostgreSQL not exercised:** 5 PostgreSQL integration tests skipped; no live PostgreSQL was available/used. APP-8 full-host fixture uses SQLite; Production configuration was validated with SQLite provider plus Production appsettings validation rules. PostgreSQL-specific concurrent refresh/reuse behavior is not re-proven here beyond existing skipped tests.
2. **Stateless access JWT after logout:** verified explicitly. Logout revokes the refresh token and clears cookies, but a saved access JWT continues to authenticate until its short expiry (5 minutes in the login/logout tests; configurable `Jwt:ExpiryMinutes`). This is the existing stateless JWT design; APP-8 only documented/verified it, did not add a deny-list.
3. **No-store scope:** only `/api/v1/auth/web*`. Other cookie/admin/media/AI endpoints rely on their existing caching/header policies; not expanded here.
4. **Production plain-HTTP fail-closed:** `/api/v1/auth/web/csrf` over non-TLS HTTP returns 500 due to antiforgery SecurePolicy Always. Production must terminate TLS before the API or configure forwarded headers correctly (existing deployment constraint). Not changed in APP-8.
5. **Global security headers:** no global CSP/HSTS/X-Content-Type-Options/X-Frame-Options/Referrer-Policy middleware was added; header hardening for all API/frontend responses remains an owner/deployment decision (reverse proxy or follow-up), and was not claimed as verified present.
6. **Frontend verification depth:** web-admin changes verified by production build (`tsc && vite build`) and static source contract test plus backend real-host server-contract tests; no browser E2E automation (e.g., Playwright/Cypress) was added or run, and no new frontend test framework was introduced.
7. **No push:** commit is local only.

---

## 10. Files changed in APP-8

| File | Change |
|---|---|
| `backend/MediScan.Tests/WebAuthFullHostIntegrationTests.cs` | New disposable Kestrel full-host fixture (HTTP Development + HTTPS Production) and 13 integration/contract tests. |
| `backend/MediScan.API/Program.cs` | Added `Cache-Control: no-store` for `/api/v1/auth/web` path prefix in existing middleware. |
| `apps/web-admin/src/services/api.ts` | Refresh retry clears cached CSRF before fetching anonymous token, posts refresh, and clears again after rotation. |
| `apps/web-admin/src/store/authStore.ts` | Clears cached CSRF after successful login and before logout. |
| `research_audit/skin_2026-12-22/APP8_WEB_AUTH_FULL_HOST_VERIFICATION.md` | This report. |

Unrelated pre-existing work (`Untitled2.ipynb`, Phase B/C AI files, historical reports/untracked docs, etc.) was not modified or staged by APP-8.

---

## 11. Commit record

- Branch: `research/skin-experiments`
- HEAD before commit: `fbfbe8d1df979386893c60e7a5287956b87e2de6`
- Planned commit message: `test(auth): verify web cookie and csrf lifecycle`
- Commit SHA: recorded in the final task handoff (created locally after this report; no push).

*End of report.*
