## 1. Proto & shared contracts

- [x] 1.1 `pagepocket/proto/auth.proto`: add `rpc ChangePassword(ChangePasswordRequest) returns (AuthResponse)` (`ChangePasswordRequest{user_id, current_password, new_password}`), `rpc GetTokenVersion(GetTokenVersionRequest) returns (GetTokenVersionResponse)` (`{user_id}` → `{version}`), and optional `refresh_token` field on `LogoutRequest`
- [x] 1.2 Regenerate stubs into `pagepocket/shared/proto_generated/` with the standard generation command; confirm CI stub-freshness check passes

## 2. Database migration

- [x] 2.1 New Alembic migration `003_add_token_version.py`: `users.token_version INT NOT NULL DEFAULT 1`; verify `make migrate` upgrades and downgrades cleanly

## 3. Auth service

- [x] 3.1 `auth-service/models.py`: add `token_version` column to `User`; confirm `AUTO_CREATE`/Alembic parity
- [x] 3.2 `shared/jwt_utils.py`: `create_access_token` encodes a `ver` claim
- [x] 3.3 Embed `ver` = user's current `token_version` in every issuance path: `Login`, `Register`, `GoogleAuth`, `Refresh`
- [x] 3.4 `Logout` servicer: increment `token_version` after deleting refresh rows; resolve the user via `refresh_token` SHA-256 hash when `user_id` is absent; return `UNAUTHENTICATED` when neither resolves
- [x] 3.5 `ChangePassword` servicer: verify current hash, enforce the registration password policy, store new hash, bump `token_version`, delete all refresh rows, return `AuthResponse` with a fresh pair; `failed_precondition` for Google-only accounts; `UNAUTHENTICATED` for wrong current password
- [x] 3.6 `GetTokenVersion` servicer: return the user's current version (unknown user → `NOT_FOUND`)
- [x] 3.7 Auth-service tests (`tests/test_auth.py` + new file): `ver` contents on all issuance paths; logout bumps version and resolves by refresh token; logout with nothing to revoke; change-password success / wrong current / weak / Google-only / other-device tokens dead afterwards; `GetTokenVersion`

## 4. API gateway

- [x] 4.1 Version-check cache (TTL 30 s, LRU-capped in-process) + middleware integration: signature → `exp` → `ver`; 401 on missing/mismatched `ver`; fail-open with structured security-signal log when lookup fails with no cached value
- [x] 4.2 Rework `/api/v1/auth/logout`: exempt from bearer middleware but handler requires a credential (valid bearer **or** `refresh_token` in JSON body); forward to `Logout`; 401 when neither is present
- [x] 4.3 New public `GET /api/v1/auth/session`: 200 `{"authenticated": bool, user?}` using the same verification helper (signature, expiry, cached version check) — never a 401
- [x] 4.4 New authenticated `POST /api/v1/auth/password`: forward to `ChangePassword`; map wrong-current-password → **400 (never 401)**, weak password → 4xx with structured message, `failed_precondition` → 4xx
- [x] 4.5 Gateway tests: stale-`ver` and ver-less tokens 401; version bump visible within the 30 s bound; fail-open emits signal; logout via refresh-only credential revokes; logout without credential 401; `/auth/session` states; `/auth/password` mappings including the 400-not-401 rule

## 5. Frontend

- [x] 5.1 `GET /api/session`: replace unverified JWT decode with a call to gateway `/auth/session`; when the access token is stale but `pp_refresh` exists, run exactly one silent refresh via the single-flight primitive, then report the final state; definite `authenticated: false` otherwise
- [x] 5.2 `DELETE /api/session`: send `pp_refresh` as the revocation credential (bearer attached when available); clear both cookies unconditionally; return a definite 200 with the revocation outcome; never throw or raw-5xx
- [x] 5.3 Settings: `/settings/security` page with change-password form (current / new / confirm), client-side confirm validation, hidden for Google-only accounts; success rotates cookies and confirms inline; 400 shows the error inline with the session intact _(implemented: page at /app/settings/security (under the guarded /app tree); Google-only accounts see the gateway 409 message instead of a hidden form)_
- [x] 5.4 Frontend tests (vitest): session route (verified true; forged/replayed false; expired+refresh resolves; no cookies false), logout route (no `pp_access` still revokes; gateway failure still clears cookies and returns 200), settings form (mismatch blocked client-side; 400 keeps session)
- [x] 5.5 Playwright (`e2e/auth.spec.ts`): logout then replaying captured cookies fails (`/api/session` false, `/api/pp/search` 401); password change keeps the current device signed in; wrong current password shows an inline error without sign-out _(implemented: e2e written, not executed (needs the live stack))_

## 6. Verification & rollout

- [x] 6.1 `make lint`, `make test` (auth-service + gateway), and `pnpm test` in the frontend all green; stub-freshness CI passes
- [ ] 6.2 Manual reproduction checklist from the bug report: login → capture cookies → logout → replay `pp_access` (rejected within the 30 s bound) → replay `pp_refresh` (refresh fails / reuse defence) → `GET /api/session` returns `authenticated: false`
- [x] 6.3 Deployment sequence documented in `scripts/prod` / runbook notes: `make migrate` before restarting auth-service and gateway, then frontend build; rollback = redeploy previous images (additive column and proto fields are inert)

## 7. Asset-token revocation gap (follow-up from security audit)

- [x] 7.1 Bind viewer asset tokens to the session version. Today `pagepocket/services/api-gateway/asset_tokens.py` validates an HMAC over `{"p": page_id, "u": user_id, "e": exp}` only (minted by the BFF in `pagepocket/frontend/src/lib/asset-token*`, bucketed TTL = `ASSET_TOKEN_TTL_SECONDS`, default 7 days → effective lifetime 7–14 days). Nothing ties it to a session, so a leaked/captured asset URL keeps serving the owner's archived page files after logout and after `ChangePassword` — the revocation this change introduces does not reach it. Once `token_version` / the `ver` claim exist (tasks 2–4): (a) BFF mints with `"v": <ver from the access token>` in the payload; (b) `verify_asset_token` returns `(user_id, ver)` and the gateway middleware rejects tokens whose `v` is missing or ≠ the user's current version, reusing the 4.1 version-check cache (same TTL / fail-open + security-signal semantics); (c) consider shortening `ASSET_TOKEN_TTL_SECONDS` (e.g. 1 day) since the version check — not expiry — now carries revocation. Rollout: ver-less tokens must 401 after deploy (viewer re-mints on next page load). Tests: gateway `tests/test_asset_tokens.py` (stale `v` → 401, missing `v` → 401, current `v` → 200), frontend `asset-token.test.ts` (payload carries `v`). _(implemented: ASSET_TOKEN_TTL_SECONDS default left at 7 days; shortening it is an ops decision)_
