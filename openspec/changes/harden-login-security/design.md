# Design: harden-login-security

## Context

Login flows through **extension → api-gateway (FastAPI, :8090) → gRPC auth-service (:50051)**:

- Gateway `RateLimitMiddleware` (`pagepocket/services/api-gateway/middleware/rate_limit.py`) is a Starlette `BaseHTTPMiddleware`; middleware order (outermost→inner) is CORS → AuthMiddleware → RateLimitMiddleware. It enforces a single **20/min per-IP** bucket on all `/api/v1/auth/*` (kind `ip`) and 600/min per-user on authenticated routes, via `RedisRateLimiter` — a fixed-window Redis `INCR` + bounded `EXPIRE` that **fails open** when Redis is down or `REDIS_URL` is unset, with a 5s failure cooldown and a `rate_limiter: ok|degraded` health signal.
- Auth-service `Login` (`pagepocket/services/auth-service/servicer.py:377-418`) looks up the user, then `if not user or not user.password_hash or not pwd_context.verify(...)` → `UNAUTHENTICATED` / `"invalid credentials"` (mapped to HTTP 401 by `handle_grpc_error`). For an unknown email the short-circuit **skips bcrypt entirely** (cost 12), producing the observed ~0.24s vs ~0.5–0.77s timing gap.
- The monolith (`server/`, extension registration only) gates its 5/min registration limiter on `trust_proxy: bool = False` (`server/app/config.py:83`). `TRUST_PROXY` is **absent from `server/docker-compose.yml`'s `environment:` block**, so production depends on the untracked host file `server/.env` via `env_file:`. The 2026-10-24 runbook probe recorded `TRUST_PROXY=true` on the host, but nothing in the repo enforces or verifies it.
- Tests: per-service pytest via `make test` (gateway limiter tests inject fakeredis through `RedisRateLimiter(client=...)`; auth-service uses in-memory SQLite); live gateway tests via `make test-integration`.

## Goals / Non-Goals

**Goals:**

- Make credential stuffing on `/api/v1/auth/login` expensive: a tighter per-IP login limit **plus** a per-account (email) failed-login counter with bounded backoff (`429` + `Retry-After`).
- Make every failed login take bcrypt-comparable time so response timing no longer reveals whether an email is registered (including Google-only accounts with `password_hash IS NULL`).
- Make the monolith's proxy trust **explicit and mechanically verifiable**: `TRUST_PROXY` set in `server/docker-compose.yml`, production fail-fast if it is off, runbook verification command.

**Non-Goals:**

- No CAPTCHA, no permanent account lockout, no email notifications.
- No change to JWT issuance, refresh rotation, or session semantics.
- No nginx config changes (host-only, not in repo) and no new infrastructure (no Redis in auth-service, no new services).
- No change to the monolith registration limiter's rates or to the generic 20/min auth bucket's behavior for non-login auth routes.
- No health-endpoint schema change (backoff state intentionally not exposed; `rate_limiter: ok|degraded` semantics unchanged).
- No restructuring of the CI deploy workflow (an optional post-deploy probe is listed as a stretch task only).

## Decisions

### D1: Per-account backoff is enforced in the gateway, not the auth-service

The gateway already owns per-identity rate limiting: Redis-backed limiter, spoof-proof client IP (`client_ip_for_request`), `429`+`Retry-After` builder (`_rate_limited()`), fakeredis test injection. The auth-service has no Redis dependency; adding server-side lockout there would mean either a new Redis client in auth-service or a DB-backed failure counter (a DB write per failed attempt — a DoS amplification).
_Alternative rejected:_ lockout columns on the `User` table.

### D2: Keying and namespaces

- **Per-IP login limit**: new limiter kind `login_ip` → key `ratelimit:login_ip:{client_ip}`, exact-path match on `/api/v1/auth/login` (path equality, not `startswith`), limit **10/min**. This is a _separate_ key from the existing `ratelimit:ip:{ip}` auth bucket — both counters still increment, the login one is simply tighter.
- **Per-account failures**: key `ratelimit:loginacct:{sha256(normalized_email)[:24]}`. Email is normalized exactly like the auth-service does (`strip().lower()`), then hashed — keeps PII out of Redis keys and bounds key length.
- Constants join the existing block: `LOGIN_LIMIT_PER_WINDOW = 10`, `LOGIN_FAIL_THRESHOLD = 5`, `LOGIN_FAIL_WINDOW_SECONDS = 900`, `LOGIN_RETRY_AFTER_CAP_SECONDS = 300` (cap mirrors the monolith's `registration_retry_after_max_seconds=300` precedent).

### D3: Reading the login email in the middleware, safely

`dispatch()` currently never touches the body. For `/api/v1/auth/login` it will `await request.body()`, JSON-parse, and extract `email` **only if** the body is ≤ 4 KB and parses; otherwise the per-account check is skipped (per-IP still applies — no availability regression). Body replay downstream is safe on the pinned stack (`fastapi>=0.109` / modern Starlette `BaseHTTPMiddleware` caches the request body), and a dedicated regression test must prove the login handler still receives the body through the middleware. `dispatch()` then binds `response = await call_next(request)` — `status_code`/`headers` are already populated; **the body stream must not be consumed**.

### D4: Backoff policy — bounded lockout, not escalation

- **Before forwarding**: if the failure counter for the (parsed) email is ≥ `LOGIN_FAIL_THRESHOLD`, return `429` with `Retry-After: min(remaining TTL, 300)` via `_rate_limited()`-shaped response. Blocked attempts do **not** increment counters.
- **After forwarding**: on response `401` → `INCR` the failure key and (re)arm the 900 s window TTL (same bounded-expiry pattern as `check()`); on `200` → `DEL` the key (successful login resets backoff); on any other status (`400`, `429`, `5xx`) → no-op.
- Chosen over escalating multi-strike windows for V1: it reuses the existing fixed-window primitive unchanged, is trivially testable, and bounds victim lockout to ≤ 15 min. Escalating backoff can be layered later without spec-shaped changes to the failure-counting contract.
  _Alternatives rejected:_ unbounded lockout (permanent DoS of a victim's email), escalating windows (more state shapes for marginal gain at this traffic scale).

### D5: Fail-open semantics are preserved

The backoff state rides the same `RedisRateLimiter`, so a Redis outage (or unset `REDIS_URL`) fails open exactly like today — login stays available, the `degraded` health signal still fires. The dummy-bcrypt fix (D6) is the always-on defense; rate limiting is defense-in-depth. _Alternative rejected:_ fail-closed lockouts (availability risk, contradicts the documented limiter rule).

### D6: Dummy bcrypt verify in auth-service

Module-level `_DUMMY_HASH = pwd_context.hash(_bcrypt_truncate(...))` computed once at import (~one cost-12 hash at startup, negligible). `Login` is restructured so the `not user` / `not user.password_hash` paths perform **exactly one** `pwd_context.verify(_bcrypt_truncate(password), _DUMMY_HASH)` whose result is discarded; wrong-password keeps verifying against the real hash. Both failure paths then execute the identical passlib/bcrypt call (same pin: `passlib[bcrypt]>=1.7.4`, `bcrypt>=4.0.0,<4.1.0`). Verification is **structural, not wall-clock**: a test asserts `verify` is called exactly once on the unknown-email path (monkeypatched counter) — timing assertions are flaky in CI. The existing "identical error message" tests stay green.

### D7: Monolith — compose-explicit `TRUST_PROXY` + production fail-fast

- `server/docker-compose.yml` `environment:` gains `- TRUST_PROXY=${TRUST_PROXY:-true}`. Compose interpolation reads the project-dir `server/.env` first, so an explicit host override still wins, and the default flips from _implicitly off_ to _explicitly on_.
- Add `ENVIRONMENT` awareness to the monolith Settings (default `development`; compose does **not** set it, matching local dev), and a fail-fast at the top of the existing `lifespan` (`server/app/main.py`), consistent with its `validate_config()` precedents: when `ENVIRONMENT == "production"` and `trust_proxy` is false → `RuntimeError` at boot. This deliberately mirrors the gateway's `JWT_SECRET` fail-fast (`enforce_startup_config()`) while staying independent of it. Note the intentional contrast with `gateway-proxy-trust`, which fails **open** by design (gateway drift is detected, not blocked) — here a misconfig silently breaks rate-limit keying, so blocking is correct.
- Runbook (`scripts/prod/README.md`) gains the mechanical check `docker exec server-app-1 printenv TRUST_PROXY` next to the existing REQUIRED row; `rotate-credentials.sh` already preserves the key.

## Risks / Trade-offs

- **[Victim lockout: an attacker who knows a victim's email can keep password-login blocked for ≤ 15 min]** → accepted and bounded: window caps at 900 s, successful login resets immediately, Google sign-in is unaffected. Pair-keying (email+IP) was rejected: it neutralizes the control against distributed attacks, which is the threat that matters.
- **[Middleware body read could starve the login handler]** → mitigated by Starlette's cached-request replay on the pinned FastAPI version, a 4 KB read cap with skip-fallback, and a dedicated regression test (`login succeeds through full middleware stack` + `make test-integration` live login).
- **[Redis outage disables backoff]** → consistent with the existing fail-open rule; dummy-bcrypt keeps every attempt at bcrypt cost; health endpoint still reports `degraded`.
- **[Compose `environment:` overrides `env_file:`]** → deliberate: interpolation default keeps the host `.env` authoritative when explicitly set (`${TRUST_PROXY:-true}`), while eliminating the silent-default-off failure mode.
- **[Residual timing signal]** → one bcrypt call dominates both failure paths; microsecond-level jitter remains but the observed 2–3× gap (no bcrypt vs bcrypt) is eliminated. Documented as "comparable", not "constant".
- **[Monolith deploys are manual (server/** excluded from CI path filter)]\*\* → the runbook rebuild step is the enforcement point; the fail-fast converts silent misconfiguration into a loud boot failure. Optional CI probe deferred (stretch task).

## Migration Plan

1. **Auth-service + gateway** (both under the `pagepocket/**` CI path filter): merge → CI builds/recreates services → `make test` + `make test-integration` → live probe: 6 failed logins for one email → 6th returns `429` + `Retry-After`; wrong-email vs wrong-password latency gap disappears.
2. **Monolith** (manual, per runbook §rebuild): `docker compose -f docker-compose.yml build app && up -d` after pulling; verify `docker exec server-app-1 printenv TRUST_PROXY` → `true`; boot with `ENVIRONMENT=production` + `TRUST_PROXY=false` must fail (validated in CI tests, not on the host).
3. **Rollback**: revert the commit and redeploy previous images (gateway/auth-service via CI, monolith via the same manual rebuild). Redis backoff keys carry a bounded TTL and expire harmlessly; no schema or persistent-state migration exists in either direction.

## Open Questions

- Whether to add an optional CI post-deploy probe for the monolith (`TRUST_PROXY` + limiter bucketing) — stretch task, not required for apply.
- Exact numeric limits (10/min IP, 5 failures/15 min) are pinned in the spec for testability; tuning them later is a deliberate spec change, not a config edit.
