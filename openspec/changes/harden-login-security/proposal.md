# Proposal: harden-login-security

## Why

A login security review found two exploitable gaps on the PagePocket cloud login and one unverified production setting:

1. **No effective brute-force protection on login** — 8 rapid failed logins produced zero 429s. The only login-path limit is the generic 20/min per-IP bucket on `/api/v1/auth/*`, and there is no per-account (email) keying, failure counting, or backoff anywhere.
2. **Email enumeration via timing side-channel** — unknown-email responses (~0.24s) are consistently faster than wrong-password responses (~0.5–0.77s), because `AuthService.Login` short-circuits and never runs the bcrypt verify when the user does not exist. Error _messages_ are already identical; only _timing_ leaks account existence.
3. **Monolith `TRUST_PROXY` is true-by-convention, not by configuration** — the code default is `False`, `server/docker-compose.yml` does not set it in its `environment:` block, and the production value lives only in the untracked host file `server/.env`. If it regresses, every monolith client shares one rate-limit bucket, silently defeating the 5/min registration limiter.

## What Changes

- **Gateway: login-specific rate limits with failure backoff** (`pagepocket/services/api-gateway/middleware/rate_limit.py`)
  - Tighter per-IP limit for `POST /api/v1/auth/login` (below the shared 20/min auth bucket).
  - Per-account (normalized email) failed-login counter in Redis with progressive backoff; blocked attempts get `429` + `Retry-After`; a successful login resets the counter.
  - Kept consistent with the existing fail-open-on-Redis-outage rule (documented trade-off).
- **Auth service: constant-time failure path** (`pagepocket/services/auth-service/servicer.py`)
  - Unknown email (or NULL `password_hash`, e.g. Google-only accounts) now runs a dummy bcrypt verify against a precomputed module-level hash, so all failure paths take comparable time.
- **Monolith: make proxy trust explicit and verifiable**
  - `TRUST_PROXY=true` set explicitly in `server/docker-compose.yml` `environment:` (no longer dependent on the untracked `.env`).
  - Production fail-fast: refuse boot when running with production settings and `trust_proxy` is off (mirrors the gateway's `JWT_SECRET` fail-fast).
  - Runbook checklist gains a mechanical verification command (`docker exec server-app-1 printenv TRUST_PROXY`).
  - Optional: CI deploy workflow probe so a regression cannot ship invisibly.

## Capabilities

### New Capabilities

- `monolith-proxy-trust`: Startup/configuration guarantees that the monolith always runs with proxy trust explicitly enabled behind the production nginx (compose-explicit `TRUST_PROXY`, production fail-fast, mechanical runbook verification). Mirror of the existing `gateway-proxy-trust` capability, but fail-fast instead of fail-open.

### Modified Capabilities

- `pagepocket-api-gateway`: **Rate Limiting** requirement extended with a login-specific class: tighter per-IP login limit plus per-account failed-login backoff (429 + `Retry-After`, reset on success, fail-open on Redis outage unchanged).
- `pagepocket-auth-service`: **Login** requirement tightened: every failed login — including unknown email and NULL `password_hash` — must perform a bcrypt-comparable operation so response timing does not reveal account existence.

## Impact

- **Code**: `pagepocket/services/api-gateway/middleware/rate_limit.py` (login dispatch + backoff), `pagepocket/services/api-gateway/routers/auth.py` (only if 429 mapping needs plumbing), `pagepocket/services/auth-service/servicer.py` (dummy-hash failure path), `server/docker-compose.yml`, `server/app/config.py` or `server/app/main.py` (fail-fast), `scripts/prod/README.md`, `.env.example` files (docs only).
- **APIs**: `POST /api/v1/auth/login` can now return `429` with `Retry-After` for a valid request (previously only the generic 20/min bucket did this on the whole `/api/v1/auth/*` surface). Response contract for success/401 unchanged.
- **Data/state**: new Redis keys for login-failure backoff (fixed-window counters with bounded TTL, same pattern as existing limiter keys); no database schema changes.
- **Systems/ops**: production monolith container now receives `TRUST_PROXY` via compose; existing host `.env` value remains authoritative if present (compose `environment:` wins — must match documented `true`); no nginx changes (config lives on host only).
- **Users**: attackers guessing passwords hit escalating lockouts; a legitimate user whose email is targeted may face bounded (capped) login delays — trade-off documented in design.
- **Tests**: gateway rate-limit tests (`test_rate_limit.py`), auth-service login tests (`test_auth.py`), monolith config/startup tests.
