# Proposal: harden-prod-api-surface

## Why

The production monolith at `server.pagepocket.app` publicly serves FastAPI's interactive documentation (`/docs`, `/redoc`, `/openapi.json`) — handing attackers a complete, self-describing map of every endpoint — and its unauthenticated `GET /api/v1/health` discloses infrastructure details: MySQL up/down state, app version, and free/total disk space of the storage volume (25.9 GB free / 73.3 GB total observed). Both are free reconnaissance that narrows an attacker's search space; the health payload even advertises when MySQL is down. This closes the exposure now, before further adversarial scrutiny.

## What Changes

- **Disable interactive API docs by default**: introduce a `docs_enabled` setting (secure-by-default, `false`) in the monolith config; `app = FastAPI(...)` only mounts `/docs`, `/redoc`, and `/openapi.json` when it is explicitly enabled in local development. Production requires no config change — docs are simply gone (404).
- **Trim the public health payload**: `GET /api/v1/health` returns only `{"status": "ok"}` (or `{"status": "degraded"}`), dropping `version`, `mysql`, `storage_available_mb`, `storage_total_mb`, and `description` from the unauthenticated response. HTTP-200-in-band-degradation semantics are preserved so existing status-code-based probes keep working.
- **Preserve operator diagnostics behind auth**: add `GET /api/v1/health/details` guarded by the existing `X-API-Key` client authentication, returning the MySQL/storage detail that was removed from the public endpoint.
- **Update ops consumers**: `scripts/prod/rotate-credentials.sh` and the runbook's `grep '"mysql":"ok"'` probes switch to the authenticated details endpoint.
- **Update extension contract surface**: the extension's `HealthResponse` type and its test mocks are reduced to the trimmed shape (verified: no UI code reads the removed fields).
- **BREAKING**: the public `/api/v1/health` body loses the `version`, `mysql`, and `storage_*` fields. No in-repo consumer depends on them (deploy gate and UI check HTTP status only; only host-local operator scripts grep the body, and they are updated in this change).

## Capabilities

### New Capabilities

- `server-api-surface`: Controls exposure of the interactive API documentation surface (Swagger UI, ReDoc, OpenAPI schema) — disabled unless explicitly enabled via configuration, so production never serves a self-describing API map.

### Modified Capabilities

- `server-api`: The **Server Health Check** requirement changes — the unauthenticated response is trimmed to a bare `status` field with no infrastructure detail; detailed MySQL/storage diagnostics move to an API-key-authenticated details endpoint.

## Impact

- **Server code**: `server/app/main.py` (conditional docs/OpenAPI URLs), `server/app/config.py` (new `docs_enabled` field), `server/app/api/routes/health.py` (trimmed public model + new authenticated details route), `server/app/api/dependencies.py` (reuse `get_current_client`).
- **Ops scripts/docs**: `scripts/prod/rotate-credentials.sh`, `scripts/prod/roll-redis-password.sh` and `scripts/prod/rotate-db-users.sh` if they grep the monolith health body, `scripts/prod/README.md` (§7 probe, §1 verification notes).
- **Extension**: `src/background/server-client.ts` (`HealthResponse` interface), `tests/e2e/mock-server.mjs`, `tests/unit/server-client.test.ts` (mock payloads).
- **Tests**: new `server/tests/test_api_surface.py` (docs 404-by-default, health payload shape, details endpoint auth) following the existing `httpx.ASGITransport` pattern.
- **Deployment**: no production `.env` change required (secure default = docs off); `server/.env.example` documents `DOCS_ENABLED` for local development only.
