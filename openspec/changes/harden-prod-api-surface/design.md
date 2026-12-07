# Design: harden-prod-api-surface

## Context

The monolith (`server/`) is the only backend behind `server.pagepocket.app`: Cloudflare → nginx :443 → blanket `proxy_pass` to `127.0.0.1:8000` (no path filtering anywhere in the chain — the archived 2026-10-16 hardening spike verified byte-identical passthrough). Two leaks result:

1. **Docs surface**: `server/app/main.py` creates the app without `docs_url`/`redoc_url`/`openapi_url`, so FastAPI defaults apply and `/docs`, `/redoc`, `/openapi.json` are publicly served.
2. **Health payload**: `server/app/api/routes/health.py` returns an unauthenticated `GET /api/v1/health` that always answers HTTP 200 with `{status, version, mysql, storage_available_mb, storage_total_mb, description, api_version}` — disclosing MySQL state and disk capacity of `settings.storage_root`.

Verified consumer facts (constraint the design must respect):

- **Extension** (`src/background/server-client.ts` `checkHealth()`): checks `res.ok` only; no code reads `mysql` or `storage_*` — only the TS interface declares them.
- **CI/CD deploy gate** (`.github/workflows/deploy.yml`): polls the **gateway's** separate `/api/v1/health` (different service, not proxied to the monolith), status-code only.
- **Operator scripts**: `scripts/prod/rotate-credentials.sh` and the runbook §7 probe grep `"mysql":"ok"` against loopback `127.0.0.1:8000` — the only body-parsing consumers.
- **Config**: `server/app/config.py` `Settings` has no environment/production flag at all (`trust_proxy` is the only env-shaped boolean).
- **Status semantics**: health is 200-always with in-band `ok`/`degraded` (runbook notes GET-only, 405 on HEAD).

## Goals / Non-Goals

**Goals:**

- Production serves no self-describing API surface (docs, ReDoc, OpenAPI schema).
- Public health response carries zero infrastructure detail.
- Secure by default: **no production `.env` change required** to be safe.
- Operator diagnostics (MySQL state, disk capacity) remain reachable in an authenticated way; credential-rotation verification keeps working.
- Existing status-code-based probes (extension, runbook, scripts) keep working.

**Non-Goals:**

- Key-gated docs in production (docs are off entirely; no operator need identified for browsing prod Swagger).
- Changing the gateway's or other pagepocket services' health endpoints (already minimal / separately managed).
- Changing the health endpoint's HTTP status semantics (no move to 503-on-degraded).
- Adding monitoring, alerting, or rate-limiting changes.

## Decisions

### D1: Disable docs at the app factory via a `docs_enabled` setting (secure-by-default `false`)

Add `docs_enabled: bool = False` to `Settings` (`server/app/config.py`); in `main.py` pass `docs_url="/docs" if settings.docs_enabled else None` (likewise `redoc_url`, `openapi_url`). Local dev opts in with `DOCS_ENABLED=true` in `server/.env`.

_Alternatives considered:_

- _Middleware returning 404 for docs paths_ (mirroring `RequestFilterMiddleware`): works, but leaves the OpenAPI schema machinery mounted and adds a moving part to protect what one constructor argument already protects.
- _Key-gated docs_: complexity with no documented consumer; rejected per Non-Goals.
- _nginx-level block_: the live nginx config is host-only (not in repo) — it would drift from code and wouldn't protect other deployments of the same image. Code-level is authoritative and testable in-process.

### D2: Trim the public health body to `{"status": "ok"}` (or `{"status": "degraded"}`), keeping 200-always semantics

`HealthResponse` becomes a single `status` field. The in-band `ok`/`degraded` signal is kept (rather than always `ok`) because the extension's "degraded = available" contract and ops probes key off it, and silently reporting `ok` during a MySQL outage would be dishonest telemetry. The _reason_ (component detail) is dropped from the public body.

_Alternatives considered:_

- _Always `{"status":"ok"}`_: rejected — hides incidents and breaks the documented degraded contract.
- _503 on degraded_: rejected — existing consumers treat any non-200 as hard-down; the current in-band design is intentional and documented.

### D3: Move detail to `GET /api/v1/health/details` behind `get_current_client` (X-API-Key)

New route in `health.py` reusing the same checks (`SELECT 1`, `shutil.disk_usage(settings.storage_root)`) and the existing `X-API-Key` dependency pattern (header declared optional, 401 raised inside the dependency — the repo convention pinned by tests so the framework never answers 422 first). Response: `{status, version, mysql, storage_available_mb, storage_total_mb, description}` — the old public shape, now authenticated.

_Alternatives considered:_

- _Loopback-only detail on the public endpoint_: socket-level source checks behind nginx/containers are fragile; header auth is the established pattern.
- _Drop diagnostics entirely_: rejected — `rotate-credentials.sh` verifies MySQL via the body, and disk capacity is exactly what the degraded mode exists to surface.

### D4: Migrate the two body-grepping ops consumers to the details endpoint

`scripts/prod/rotate-credentials.sh` and the runbook §7 probe call `GET /api/v1/health/details` with `X-API-Key: $SERVER_API_KEY` (documented in runbook §2 env keys; script fails fast with a clear message when unset). Runbook is updated **in this change** so no operator instruction references the removed body.

### D5: Trim the extension's `HealthResponse` interface and mocks

`src/background/server-client.ts` interface → `{ status: "ok" | "degraded" }`; update `tests/e2e/mock-server.mjs` and `tests/unit/server-client.test.ts` payloads. No behavior change (only `res.ok` is read today); this keeps the type honest instead of advertising fields that never arrive.

## Risks / Trade-offs

- [Operator copy-pastes `DOCS_ENABLED=true` into prod `.env`] → Mitigation: default is `false` (fail closed); `.env.example` marks it "local development only"; a test asserts the default-config app 404s all three doc URLs.
- [Undiscovered external consumer of the removed health fields] → Mitigation: all in-repo consumers audited (extension status-code only; deploy gate uses the gateway); removal flagged **BREAKING** in the proposal; runbook updated in the same merge so no documented consumer breaks.
- [`rotate-credentials.sh` run without `SERVER_API_KEY`] → Mitigation: script aborts early with an explicit "set SERVER_API_KEY" message instead of silently passing/failing the MySQL check.
- [Trade-off: public `degraded` no longer says *why*] → Accepted; authenticated `/api/v1/health/details` from the host gives operators the reason.
- [Tests importing `app.main` could pick up a developer's local `.env` and flip `docs_enabled`] → Mitigation: follow existing `server/tests` conventions — build minimal FastAPI apps over the router with `httpx.ASGITransport` and `monkeypatch.setattr` on settings, as `test_cloud_link.py` / `test_external_base_url.py` do.

## Migration Plan

1. Land code + tests + script/runbook updates in one change (no DB migration, no dependency changes).
2. Deploy the monolith per runbook §3 (manual `git reset --hard` + `docker compose build app` + `up -d`). No production `.env` edit needed.
3. Post-deploy verification (runbook §7):
   - `curl -s -o /dev/null -w '%{http_code}' https://server.pagepocket.app/docs` → `404` (same for `/redoc`, `/openapi.json`)
   - `curl -s https://server.pagepocket.app/api/v1/health` → `{"status":"ok"}`
   - `curl -s -H "X-API-Key: $SERVER_API_KEY" http://127.0.0.1:8000/api/v1/health/details` → detail JSON
4. Rollback: revert the commit and redeploy — docs reappear, old body returns; no data or state effects.

## Open Questions

- None blocking. If key-gated prod docs are ever wanted, `docs_enabled` can later become a tri-state without breaking the spec's "disabled unless enabled" requirement.
