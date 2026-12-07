## Context

PagePocket auth spans three layers: the Next.js frontend (cookie BFF, `pagepocket/frontend/src/app/api/`), the FastAPI gateway (`pagepocket/services/api-gateway/`), and the auth gRPC service (`pagepocket/services/auth-service/`) with MySQL (`auth_db`) and Redis (rate limiting only).

Current token model (`pagepocket/shared/jwt_utils.py`, `auth-service/servicer.py`):

- `pp_access` = stateless HS256 JWT (`sub`, `email`, `plan`, `iat`, `exp`), 1 h TTL, verified locally by the gateway middleware (`middleware/__init__.py`). No `jti`, no version claim, no revocation list — nothing server-side can invalidate one before `exp`.
- `pp_refresh` = opaque `secrets.token_urlsafe(48)`, stored SHA-256-hashed in MySQL `refresh_tokens` (30 d), rotated on refresh with reuse detection.

Known gaps (the reported bug):

1. Logout revocation is gated on `pp_access`: `frontend/src/app/api/session/route.ts` only calls the gateway when `pp_access` exists, and gateway `/auth/logout` is not in `PUBLIC_PATHS`, so an expired access token → 401 → the 30-day `pp_refresh` stays fully live server-side.
2. Logout never touches access JWTs; a stolen `pp_access` works until `exp`.
3. `GET /api/session` base64-decodes the JWT payload without signature or `exp` verification — replayed or forged cookies report `{"authenticated":true}`.
4. No password change flow exists at all (`ChangePassword` absent from proto, gateway, service, UI); the forgot-password route is a stub.

Constraints: the gateway must not touch `auth_db` directly (one schema per service — existing boundary); `JWT_SECRET` is shared only between auth-service and gateway; frontend follows a "definite outcome, never throw" convention; deployment is a single docker-compose host with Alembic migrations run via `make migrate`.

## Goals / Non-Goals

**Goals:**

- A stolen cookie's usable lifetime after logout drops from ≤ 30 days to ≤ 30 seconds (version-cache staleness bound) for access tokens, and to zero for refresh tokens.
- Logout revokes server-side regardless of `pp_access` state, using the refresh cookie as the credential; cookies are always cleared and the browser always gets a definite outcome.
- `GET /api/session` reports `authenticated` only for gateway-verified tokens (signature, expiry, current version).
- Password change flow (RPC → gateway route → minimal settings form) that rotates every token: bump version, revoke all refresh rows, reissue for the current device only.
- Per-request cost stays bounded: no per-request DB/gRPC round-trip in steady state.

**Non-Goals:**

- Per-device session management (selective device logout). Logout remains "sign out everywhere", consistent with today's delete-all-refresh-rows semantics; the schema change still allows adding per-row revocation later.
- Changing the 30-day refresh-token lifetime ("remember me" duration).
- A real forgot-password / email-reset flow (the stub stays out of scope).
- 2FA, SSO, or Google-auth flow changes.
- Gateway direct database access.

## Decisions

### D1: Per-user token version column + `ver` claim (not a session store, not a denylist)

`users.token_version INT NOT NULL DEFAULT 1` (Alembic migration on `auth_db`); every issuance path (register, login, Google sign-in, refresh) embeds it as `ver`. Logout and password change increment it.

- _Why not a server-side session table per token_: same revocation semantics but a new table, a new per-request lookup on the hot path, and lifecycle plumbing for every issuance; an integer column achieves the identical guarantee with O(1) state per user.
- _Why not a JWT denylist (`jti` + blacklist)_: unbounded list growth, still a per-request store check, and revoking "all tokens of user X" becomes a scan instead of a counter increment.

### D2: Gateway resolves versions via a new `GetTokenVersion` RPC behind a 30 s in-process TTL cache

Middleware order stays: signature → `exp` → `ver` (cached lookup). Cache: `{user_id: (version, fetched_at)}`, TTL 30 s, LRU-capped (~10k entries). On cache miss the gateway calls `AuthService.GetTokenVersion`. If the RPC fails and no cached value exists, the gateway **fails open** (signature + expiry still enforced) and emits a structured security-signal log — matching the existing rate-limiter precedent ("Redis unavailable fails open with signal").

- _Alternatives rejected_: gateway reads `auth_db` (violates the service boundary); Redis as a shared version store (new cross-service coupling and availability semantics); no cache (a gRPC round-trip on every request).
- _Why fail-open_: the alternative turns any auth-service blip into a full API outage for every authenticated route. Exposure is bounded: the token's own `exp` (≤ 1 h) still applies, and its refresh token is already revoked at logout — the primary stolen-credential vector is closed regardless.

### D3: Logout accepts the refresh token as the revocation credential

`LogoutRequest` gains an optional `refresh_token` field; the service resolves the user by SHA-256 hash when `user_id` is absent. The gateway route moves into the middleware's public set but **its own handler requires a credential** (valid bearer or a resolvable refresh token in the JSON body) and 401s when neither is present. The frontend `DELETE /api/session` handler sends the `pp_refresh` value as the credential and attaches the bearer when available.

- _Alternatives rejected_: a second public route dedicated to refresh-only logout (two endpoints, two error contracts for one job); deriving logout from the `Refresh` RPC (overloads rotation/reuse-detection semantics and rotates instead of revoking).

### D4: Logout increments `token_version`

Previously issued access tokens stop validating within the 30 s staleness bound instead of living out their 1 h. This intentionally keeps today's "logout = sign out everywhere" semantics (all refresh rows were already deleted on logout); it just closes the access-token half.

### D5: `GET /api/session` verifies through a new public gateway route `GET /api/v1/auth/session`

The route runs the same verification helper as the middleware (signature, `exp`, cached version check) but returns `200 {"authenticated": bool, user?...}` instead of 401 — it reports state, it never rejects. The frontend handler forwards `pp_access`; if verification fails but `pp_refresh` exists, it runs exactly one silent refresh through the established single-flight primitive pattern and reports the final outcome.

- _Alternatives rejected_: verifying the JWT inside Next.js (would put `JWT_SECRET` in the frontend runtime — non-starter); keeping local decode and only adding an `exp` check (still forgeable and revocation-blind); calling auth-service `Verify` (frontend cannot speak gRPC, and the gateway is already the designated verifier).

### D6: ChangePassword contract and error mapping

Proto: `rpc ChangePassword(ChangePasswordRequest) returns (AuthResponse)` with `{user_id, current_password, new_password}`. The service verifies the current hash, applies the registration password policy, stores the new hash, bumps `token_version`, deletes all refresh rows, and returns a fresh pair carrying the new `ver` — current device stays signed in, all others die. Gateway route: authenticated `POST /api/v1/auth/password`.

**Wrong current password maps to HTTP 400, never 401**: the frontend's global 401 handler signs the user out and clears cookies; a form typo must not nuke the session. Frontend: a minimal `/settings/security` page (current / new / confirm) shown only for local-password accounts; Google-only accounts hide the form (RPC answers `failed_precondition` if reached anyway). Brute-force of the current-password field is throttled by the existing authenticated-bucket rate limiter.

### D7: Migration and ver-less token policy

Alembic `003_add_token_version`: additive `token_version INT NOT NULL DEFAULT 1`. Tokens issued before the deploy carry no `ver` and are treated as version-mismatched (401); every client recovers through the existing silent-refresh flow once (401 → refresh → `ver`-stamped token) — no user action, no mass logout. Deploy order on the single host: `make migrate` → auth-service → gateway → frontend build. Rollback: redeploy previous images; the column is additive and ignored by old code.

## Risks / Trade-offs

- [30 s staleness window: a stolen `pp_access` can pass the version check right after logout] → Accepted bound, documented in the spec; refresh tokens die instantly, so the window cannot be extended past 1 h total (token `exp`).
- [Fail-open during an auth-service outage lets a pre-bump token survive to its natural expiry] → Structured signal log makes this observable; window bounded by ≤ 1 h; fail-closed rejected because it converts an auth-service blip into a full API outage.
- [Gateway worker processes each hold a private cache] → Identical 30 s bound per worker regardless of worker count; LRU cap bounds memory.
- [Logout now shortens other devices' access tokens from ≤ 1 h to ≤ 30 s] → Consistent with existing delete-all-refresh-rows logout semantics; "sign out everywhere" is the documented product behavior.
- [Deploy causes a one-time 401 → refresh cycle for every active client (ver-less tokens)] → Refresh path is the already-hardened single-flight primitive; load is one extra refresh per active session, and rate limits are per-user on the authenticated bucket.
- [Regression in the 400-vs-401 mapping would sign users out on a password typo] → Dedicated gateway mapping test plus frontend test asserting the session survives the error.
- [`GetTokenVersion` adds load to auth-service] → One tiny RPC per user per 30 s per worker; LRU-capped cache; measured in integration tests.

## Migration Plan

1. Proto: add `ChangePassword` and `GetTokenVersion` (+ `LogoutRequest.refresh_token`), regenerate stubs (CI stub-freshness check enforces this).
2. `auth_db`: run Alembic `003_add_token_version` (`make migrate`).
3. Auth-service: `ver` in all issuance paths, version bump + refresh-token resolution in `Logout`, new `ChangePassword`/`GetTokenVersion` servicers, tests.
4. Gateway: middleware version check + cache, public `/auth/session` + `/auth/logout` (credential-enforcing) + `/auth/password` routes, tests.
5. Frontend: verified `GET /api/session`, refresh-credential logout, settings form; vitest + Playwright updates.
6. Deploy: `make migrate` → rolling restart of auth-service and gateway → frontend build; verify with the reproduction from the bug report (capture cookies → logout → replay → must fail).

Rollback: redeploy prior images; DB column and new proto fields are additive and inert for old code.

## Open Questions

- Selective (current-device-only) logout: deferred; `refresh_tokens` rows are already per-token, so a future `revoke_current_only` flag on `Logout` can be added without schema change.
- Final placement/link text of the settings page in the topbar menu — decided during implementation against the design system.
