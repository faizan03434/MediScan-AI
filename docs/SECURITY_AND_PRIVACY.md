# Security and Privacy

## Scope

This document describes the security and privacy controls implemented in the repository and the limitations that remain. MediScan AI is a research/development prototype, not a certified clinical or production system.

## Authentication and authorization

- **Mobile/API:** JWT bearer authentication for protected endpoints.
- **Web admin:** cookie-based web session endpoints (`/api/v1/auth/web/*`) with CSRF token protection for unsafe requests.
- **Roles:** role-based access control (including User/Doctor/Admin flows).
- **Doctor access:** doctor-patient scan access is consent-scoped.
- **Admin access:** admin endpoints are separated from doctor/patient workflows.

## Data protection controls (implemented)

- Password/token-based auth flows with refresh/revocation support in backend.
- Request validation and rate limiting on selected endpoints.
- Owner-scoped media access (`/api/v1/media/{blobName}`).
- Image normalization/sanitization path before storage/processing.
- Audit logging for selected actions (admin/account/scan-related events).
- Local development secrets are placeholders/examples; production startup validation rejects weak default secrets.

## Privacy practices

- Do not log or commit secrets, tokens, or patient identifiers.
- Use synthetic/test data for demos and automated tests.
- Keep datasets and private artifacts out of Git.
- Use environment variables / local secret files for credentials.

## Configuration and secrets

- Root `.env.example` is for Docker Compose local development.
- AI server uses `ai-server/.env.example`.
- Backend supports environment-variable configuration (and local dev config files where applicable).
- Google/SMTP/OpenAI/Azure settings are optional depending on feature and must be supplied securely when used.

## Limitations / not yet complete

- No formal HIPAA/GDPR compliance certification or clinical regulatory approval.
- Production key management, monitoring, backup/restore validation, and deployment hardening require further work.
- Some integrations (real SMTP/Google OAuth/device-specific flows) require manual environment verification.
- AI outputs are research-only and must not be used for diagnosis.

## Responsible use

- Use only for development, testing, and research demonstration.
- Obtain appropriate consent and approvals before any real-user study.
- Do not expose internal AI endpoints publicly.
