# Deployment Notes (Development / Research)

## Status

This repository includes Docker and CI configuration for development and validation. It is **not** a production-ready deployment.

## Docker Compose (local/dev)

```bash
docker compose up -d --build
```

Services defined in `docker-compose.yml`:
- `postgres` (PostgreSQL 16)
- `redis` (Redis 7)
- `api` (.NET 9 API, port `5000 -> 8080`)
- `ai-server` (FastAPI, bound to `127.0.0.1:8000`)
- `pgadmin` (optional, profile `tools`)

## Important deployment cautions

- Compose defaults are development-oriented.
- Secrets in examples/defaults must be replaced with strong secrets outside development.
- Do not expose the AI server publicly.
- Use HTTPS/TLS termination and secure cookie settings in real deployments.
- Configure persistent backups, monitoring, log retention, and incident response before any real deployment.
- Complete privacy/legal/clinical review before any non-research use.

## CI

GitHub Actions workflows exist for:
- Backend build/test and Docker build check (`ci-backend.yml`)
- AI server tests/lint/Docker check (`ci-ai-server.yml`)
- Mobile type/lint/tests (`ci-mobile.yml`)
- Web admin type/build (`ci-web-admin.yml`)
- Security/research-related checks (additional workflows)

## Production checklist (minimum)

- Secure secrets management (no `.env` secrets in repo)
- Strong JWT/AI keys and rotated credentials
- Managed PostgreSQL and object storage
- HTTPS + strict CORS/origin configuration
- Observability (logs/metrics/alerts)
- Backup/restore testing
- Vulnerability and dependency management
- Formal security/privacy review
