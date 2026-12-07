## Why

Logout is cosmetic: it only clears browser cookies while every server-side credential survives. The gateway's logout RPC only runs when `pp_access` is still present and unexpired (`pagepocket/frontend/src/app/api/session/route.ts:63-93` + the route not being in the gateway's `PUBLIC_PATHS`), so a user who logs out after the 1-hour access token has expired leaves their 30-day `pp_refresh` fully live server-side. Access JWTs are stateless with no revocation list, so a stolen `pp_access` works until its `exp`, and `/api/session` GET answers `{"authenticated":true}` to any replayed — even forged — cookie because it decodes the payload without verifying signature or expiry (`session/route.ts:40-61`). There is no password-change flow at all, so nothing rotates on a credential change either. A stolen cookie keeps working for up to 30 days after logout; this change makes revocation real.

## What Changes

- **Per-user token versioning**: `users.token_version` column in `auth_db`; access JWTs carry a `ver` claim; the gateway middleware rejects access tokens whose `ver` does not match the user's current version. Bumping the version instantly invalidates every outstanding access token for that user.
- **Logout actually revokes**: logout uses `pp_refresh` as the revocation credential (works when `pp_access` is missing or expired); the auth-service deletes all the user's refresh-token rows **and** bumps `token_version`, so stolen copies of both cookies die at logout. Cookies are still cleared unconditionally, and logout succeeds even if the user is already half-logged-out.
- **Honest session status**: `GET /api/session` reports `authenticated:true` only for tokens verified server-side (signature, expiry, current version) — no more unverified payload decoding; forged or replayed cookies get `authenticated:false`.
- **Password change flow (new)**: `ChangePassword` gRPC RPC + gateway route — verifies the current password, rehashes and stores the new one, bumps `token_version`, revokes all refresh tokens, then issues a fresh token pair for the current device. Other devices are logged out. Includes a minimal settings UI form in the frontend.
- **Contract updates**: proto gains new RPCs — `ChangePassword` and `GetTokenVersion` (stubs regenerated in the same change); the gateway logout endpoint accepts a refresh-token credential; issued JWTs gain the `ver` claim.

## Capabilities

### New Capabilities

- `session-revocation`: Per-user token versioning and server-side revocation guarantees — version claim issuance/enforcement, revocation-on-logout for both token types using a refresh-only credential, and server-verified session status.
- `password-change`: The password change flow — RPC contract, gateway REST route, current-password verification, full token rotation on success, and the minimal frontend settings form.

### Modified Capabilities

- `pagepocket-frontend-auth`: The **Logout** requirement changes — the Route Handler must revoke server-side using the refresh cookie as the credential and must clear cookies regardless of revocation outcome; a new requirement specifies session status reflects verified server-side state (not an unverified JWT decode).
- `pagepocket-auth-service`: The **JWT Issuance** requirement changes — access tokens carry the current `token_version` as a `ver` claim. The **Logout** requirement changes — logout also bumps the user's token version, not just deleting refresh rows.
- `pagepocket-api-gateway`: The **JWT Authentication Middleware** requirement changes — tokens whose version does not match the user's current version are rejected. The **Logout Endpoint Contract** requirement changes — logout accepts a refresh-token credential so revocation does not depend on an unexpired access token.
- `pagepocket-proto-contracts`: The **Required service RPCs** scenario changes — the auth proto adds `ChangePassword`; stubs are regenerated in the same change.

## Impact

- **Code (backend)**: `pagepocket/services/auth-service/` — `models.py` (+`token_version`), new Alembic migration, `servicer.py` (Login/Register/GoogleAuth/Refresh issue `ver`; Logout bumps version; new `ChangePassword`), proto + regenerated stubs in `pagepocket/proto/` and `pagepocket/shared/proto_generated/`. `pagepocket/services/api-gateway/` — `middleware/__init__.py` (version check), `routers/auth.py` (refresh-credential logout, change-password route).
- **Code (frontend)**: `pagepocket/frontend/src/app/api/session/route.ts` (verified status, refresh-credential logout), minimal settings page + form, new `/api` proxy coverage for the change-password route.
- **API contract**: `/api/session` GET can now return `authenticated:false` for cookies that previously fooled it; logout succeeds without an access token; new change-password endpoint. Tokens issued before this change remain valid until their natural 1-hour expiry (refresh flow reissues with `ver`), so no hard cutover.
- **Data**: one additive Alembic migration on `auth_db` (`users.token_version`, defaults to current version for existing users); no backfill of existing tokens needed.
- **Performance**: the gateway's per-request version check must not add a synchronous DB round-trip per request — design will cover the lookup/caching strategy (short-TTL cache via auth-service).
- **Tests**: `auth-service/tests/`, `api-gateway/tests/`, frontend vitest suites for `session/route.ts` and the settings form; Playwright auth spec extended for logout-revocation and password-change paths.
