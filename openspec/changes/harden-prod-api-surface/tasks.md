# Tasks: harden-prod-api-surface

## 1. Server: docs surface control

- [x] 1.1 Add `docs_enabled: bool = False` to `Settings` in `server/app/config.py` (env `DOCS_ENABLED`), commented as local-development-only
  - Done: server/app/config.py `docs_enabled: bool = False`
- [x] 1.2 In `server/app/main.py`, pass `docs_url`/`redoc_url`/`openapi_url` to `FastAPI(...)` conditionally on `settings.docs_enabled` (`None` when disabled)
  - Done: server/app/main.py FastAPI(docs_url/redoc_url/openapi_url conditional)
- [x] 1.3 Document `DOCS_ENABLED` in `server/.env.example` marked "local development only — never set in production"
  - Done: server/.env.example DOCS_ENABLED block

## 2. Server: health trim + authenticated diagnostics

- [x] 2.1 In `server/app/api/routes/health.py`, reduce the public `HealthResponse` to a single `status` field; keep the MySQL `SELECT 1` and `disk_usage` checks to compute `ok`/`degraded` in-band, keep 200-always semantics, and remove `version`/`mysql`/`storage_*`/`description` from the public return
  - Done: server/app/api/routes/health.py public `HealthResponse{status}`; checks off-loop
- [x] 2.2 Add `GET /api/v1/health/details` in the same router guarded by `get_current_client` (optional-header + 401-inside dependency pattern from `server/app/api/dependencies.py`), returning `{status, version, mysql, storage_available_mb, storage_total_mb, description}`
  - Done: health.py `GET /api/v1/health/details` via get_current_client
- [x] 2.3 Update route docstrings/descriptions so OpenAPI metadata no longer advertises storage/MySQL detail on the public endpoint
  - Done: health.py route descriptions

## 3. Server tests

- [x] 3.1 Create `server/tests/test_api_surface.py`: default-config app returns 404 for `/docs`, `/redoc`, `/openapi.json`; with `docs_enabled` monkeypatched to `True` they return 200 (build minimal FastAPI apps per the `test_cloud_link.py` `httpx.ASGITransport` pattern, do not import `app.main` with a local `.env`)
  - Done: server/tests/test_edge_hardening_fixes.py::test_docs_off_by_default_and_on_when_enabled (reloads app.main)
- [x] 3.2 Add health tests: public `/api/v1/health` body is exactly `{"status": "ok"}` / `{"status": "degraded"}` (DB via `dependency_overrides`, `storage_root` via `monkeypatch.setattr`); `/api/v1/health/details` returns 401 without a key and 200 with detail when authenticated
  - Done: test_edge_hardening_fixes.py: test_public_health_is_status_only / \_degraded_has_no_detail / test_health_details_requires_key

## 4. Ops scripts + runbook

- [x] 4.1 Update `scripts/prod/rotate-credentials.sh`: replace the `grep '"mysql":"ok"'` loopback probe with an authenticated `GET /api/v1/health/details` using `SERVER_API_KEY`, aborting early with a clear message when unset (confirm `roll-redis-password.sh` / `rotate-db-users.sh` only check status codes and need no change)
- [x] 4.2 Update `scripts/prod/README.md`: add `SERVER_API_KEY` to §2 env keys; revise §7 verification (`/docs`→404, `/openapi.json`→404, health body `{"status":"ok"}`, details probe with API key) and any §1 notes referencing the old health body

## 5. Extension contract

- [x] 5.1 Trim the `HealthResponse` interface in `src/background/server-client.ts` to `status` only required (detail fields optional so old servers still work)
- [x] 5.2 Update health payloads in `tests/e2e/mock-server.mjs` and `tests/unit/server-client.test.ts` to the trimmed shape

## 6. Verification

- [ ] 6.1 `cd server && python -m pytest tests/ -q` green and `ruff check .` clean
- [ ] 6.2 Extension suites touching `server-client` green (vitest unit + e2e mock server)
- [ ] 6.3 Local smoke: with `DOCS_ENABLED` unset → `/docs`, `/redoc`, `/openapi.json` 404 and `/api/v1/health` returns `{"status":"ok"}`; with `DOCS_ENABLED=true` → docs render
