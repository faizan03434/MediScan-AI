# MediScan email OTP and Google sign-in setup

## Email OTP

The server sends registration, password-reset, and account-deletion codes from the configured **`Email:From`** address (falling back to **`Email:Smtp:Username`** when `Email:From` is omitted). Configure your private `backend/MediScan.API/.env` (ignored by Git) by copying `backend/MediScan.API/.env.example` to `.env` and setting `Email__From`, `Email__Smtp__Username`, and `Email__Smtp__Password=YOUR_16_CHARACTER_APP_PASSWORD` with spaces removed, then restart the API. The API reads `.env` from its content root; real environment variables override it. Values are literal, matching quotes are accepted, and inline comments/interpolation are unsupported. Never put this password in a mobile `EXPO_PUBLIC` variable.

Alternatively configure private `backend/MediScan.API/appsettings.Local.json`, also ignored by Git. The server `.env` overrides matching JSON settings:

```json
{
  "Email": {
    "From": "noreply@example.com",
    "Smtp": {
      "Host": "smtp.gmail.com",
      "Port": 587,
      "Username": "noreply@example.com",
      "Password": "YOUR_APP_PASSWORD_WITHOUT_SPACES"
    }
  },
  "Authentication": { "Google": { "ClientIds": [] } }
}
```

Enable two-step verification in that Google account, then generate an app password. Paste it only into this local server file, never chat, Git, or an EXPO_PUBLIC variable. Gmail app passwords may be unavailable for some managed accounts. Google guide: https://support.google.com/accounts/answer/185833

Restart the API, then open registration, request a code, and verify the received email. Check spam. Reset uses the same sender. Missing credentials display a configuration message; no account is created without successful verification. Codes expire in 10 minutes, are single-use, allow at most five failed attempts and have a 60-second resend cooldown. A persistent 15-minute budget allows three sends/five failures per email and purpose. Auth endpoints are rate limited.

As of 19 October, pending payloads and keyed code digests are encrypted with ASP.NET Data Protection in `.auth/verification.db`; account scopes are hashed. `.auth/keys` holds the persistent key ring. Windows protects keys with DPAPI for the API's OS user. Non-development Linux/macOS requires `Authentication__DataProtection__CertificatePath` (private PFX) and optional `Authentication__DataProtection__CertificatePassword`; keys and the certificate must be securely retained. Never commit either. Changing OS user/key ring invalidates pending challenges. `Authentication__Otp__DatabasePath` and `Authentication__DataProtection__KeyDirectory` override the defaults. Atomic SQLite transactions support workers sharing the same local file and key ring; separate hosts/network filesystems still require a supported central store. The old memory store is used only by unit-test fixtures.

## Google OAuth project

1. Open https://console.cloud.google.com/ and create/select a MediScan project.
2. Configure Google Auth Platform branding, audience and consent. During testing, add your test accounts. Request only basic identity (openid/email/profile).
3. Create an OAuth client of type **Web application**. Add `http://localhost:8081` as an authorized JavaScript origin for local browser testing. Production needs its real HTTPS origin. A plain HTTP LAN IP is not a supported Google web origin; use localhost on the computer for Google testing.
4. Create an OAuth client of type **iOS**, bundle ID `com.mediscan.ai`. Also create an **Android** OAuth client with package `com.mediscan.ai` and the SHA-1 fingerprint of the certificate signing your build. Debug/development and release certificates need their matching registrations.
5. Add both client IDs to the server's `Authentication:Google:ClientIds` array. IDs are public identifiers; no Google client secret is required by this ID-token flow.
6. Create ignored `apps/mobile/.env.local`:

```dotenv
EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID=YOUR_WEB_ID.apps.googleusercontent.com
EXPO_PUBLIC_GOOGLE_IOS_CLIENT_ID=YOUR_IOS_ID.apps.googleusercontent.com
```

7. Restart Metro with its cache cleared and restart the API. The browser uses Google's official Identity Services button; the server validates the signature, issuer, audience, expiry and verified email before issuing its own session. Existing email/password accounts must sign in first and use **Profile > Edit Profile > Link Google account** to link the matching Google email.

## Android and iPhone builds

Expo Go supports the current photo preview and email flows. Its binary does not contain the Google native module. Native Google sign-in needs a fresh development build after configuring IDs; `app.config.js` adds the reversed iOS URL scheme automatically.

Android Google sign-in requests a server ID token with the Web client ID; the Android OAuth client authorizes the package/signing certificate and is not passed as an `androidClientId` to this library. Devices need Google Play Services for this flow; email login remains available without them. See [official configuration](https://react-native-google-signin.github.io/docs/setting-up/get-config-file).

Use Expo's development build workflow: Android SDK and `npx expo run:android` for local Android; a Mac with Xcode for local iOS, or EAS Build with your Expo and signing accounts. Native Google sign-in requires a custom build on both platforms, per the [Expo integration guide](https://react-native-google-signin.github.io/docs/setting-up/expo). No physical-phone Google sign-in has been verified yet because OAuth IDs and signed builds have not been supplied.

Official references:
- Google web client setup: https://developers.google.com/identity/gsi/web/guides/get-google-api-clientid
- Google button API: https://developers.google.com/identity/gsi/web/reference/js-reference
- React Native Google Sign In Expo configuration: https://react-native-google-signin.github.io/docs/setting-up/expo

## Verification status

Account deletion now accepts a current password or a separate `account_deletion` email code and explicit `DELETE` confirmation. It disables sessions/consents immediately and queues live-data cleanup. A delivery failure leaves the account enabled. See [account deletion and readiness](ACCOUNT_DELETION_AND_READINESS.md) for receipts, recovery and backup limitations.

The 19 October real SMTP reset request still returned HTTP 503, `Email delivery failed`. A cancellation deadline now bounds asynchronous delivery to 15 seconds. Credentials being present does not prove successful transport or inbox receipt. Google client IDs/live exchange remain unconfigured. Automated tests separately exercise captured mail, Identity/SQLite password handling, persistent encrypted challenge recovery, retry budgets and cross-worker single use. This development auth setup is not a HIPAA certification.

---

## Operational Readiness Checklist

### 1. Live Email Sending (SMTP OTP)
- [ ] Copy `backend/MediScan.API/.env.example` to `backend/MediScan.API/.env` (gitignored) or set environment variables on the host.
- [ ] Configure `Email__Smtp__Host` (default `smtp.gmail.com`), `Email__Smtp__Port` (default `587` with STARTTLS/SSL enabled), `Email__Smtp__Username`, `Email__Smtp__Password` (16-character Gmail App Password or transactional SMTP credential), and `Email__From` (defaults to `Email__Smtp__Username` if omitted).
- [ ] Verify outbound TCP egress to port `587` is permitted by host firewall / cloud NSG (`SmtpEmailSender` enforces a 15-second hard timeout and returns HTTP 503 if delivery stalls).
- [ ] Persist ASP.NET Data Protection keys (`Authentication__DataProtection__KeyDirectory`, default `.auth/keys`) and OTP storage (`Authentication__Otp__DatabasePath` on single-host SQLite, or PostgreSQL central store when `Database__Provider=postgresql`). On non-Windows non-Development hosts, supply `Authentication__DataProtection__CertificatePath` (and optional `Authentication__DataProtection__CertificatePassword`).
- [ ] Smoke test end-to-end: request registration OTP (`POST /api/v1/auth/register/request-code`), confirm inbox receipt, verify code (`POST /api/v1/auth/register/verify`), and test password reset (`POST /api/v1/auth/password/forgot`).

### 2. Google Sign-In (Web, Android, iOS)
- [ ] Create OAuth 2.0 Client IDs in Google Cloud Console:
  - **Web application**: authorize `http://localhost:8081` (dev) and production `https://...` JavaScript origins.
  - **iOS**: bundle ID `com.mediscan.ai`.
  - **Android**: package name `com.mediscan.ai` + SHA-1 fingerprint of the debug/EAS/release signing keystore.
- [ ] Configure backend audiences so `GoogleIdentityVerifier` accepts tokens before network discovery:
  - `Authentication__Google__ClientIds__0=<WEB_CLIENT_ID>.apps.googleusercontent.com`
  - `Authentication__Google__ClientIds__1=<IOS_CLIENT_ID>.apps.googleusercontent.com`
- [ ] Configure mobile public client IDs in `apps/mobile/.env.local` (or EAS secrets):
  - `EXPO_PUBLIC_GOOGLE_WEB_CLIENT_ID=<WEB_CLIENT_ID>.apps.googleusercontent.com`
  - `EXPO_PUBLIC_GOOGLE_IOS_CLIENT_ID=<IOS_CLIENT_ID>.apps.googleusercontent.com`
- [ ] Build a custom Expo development/preview binary (`npx expo run:android`, `npx expo run:ios`, or `eas build --profile development`); Expo Go does not bundle `@react-native-google-signin/google-signin`.
- [ ] Verify both new Google sign-in and existing password-account linking (**Profile > Edit Profile > Link Google account** — automatic takeover of unlinked password accounts is blocked by design).

### 3. Live PostgreSQL Integration Tests (5 `[PostgresFact]` Tests)
The 5 concurrency, migration, and central-OTP tests in `backend/MediScan.Tests/PostgresIntegrationTests.cs` are skipped automatically unless `MEDISCAN_TEST_POSTGRES` is set:
1. `ConcurrentRefreshClientsCanConsumeBearerOnlyOnce`
2. `ConcurrentSelfDemotionsCannotRemoveBothAdministrators`
3. `FreshProductionSchemaMigratesAndRoundTripsActualProviderTypes`
4. `CentralOtpSurvivesInstancesAndSharesFailureAndResendBudgets`
5. `ConcurrentCentralOtpClientsCannotDoubleIssueOrConsume`

Checklist to execute them against a live PostgreSQL 16 instance:
- [ ] Start an isolated non-production PostgreSQL instance, e.g. via Docker:
  ```powershell
  docker-compose -f docker-compose.dev.yml up -d postgres
  ```
- [ ] Ensure the role in `MEDISCAN_TEST_POSTGRES` connects to an existing maintenance database (such as `postgres` or `mediscan_db`) and has **`CREATEDB`** privileges (each test creates an ephemeral `mediscan_test_<guid>` database, runs EF Core migrations, and drops it with `DROP DATABASE IF EXISTS ... WITH (FORCE)` on disposal). Never point `MEDISCAN_TEST_POSTGRES` at a production database server.
- [ ] Run the PostgreSQL integration suite (add `DOTNET_ROLL_FORWARD=Major` if only the .NET 10 runtime is installed locally):
  ```powershell
  $env:MEDISCAN_TEST_POSTGRES = "Host=127.0.0.1;Port=5432;Database=mediscan_db;Username=mediscan_user;Password=mediscan_pass"
  $env:DOTNET_ROLL_FORWARD = "Major"
  dotnet test backend/MediScan.Tests/MediScan.Tests.csproj --filter "FullyQualifiedName~PostgresIntegrationTests"
  ```
