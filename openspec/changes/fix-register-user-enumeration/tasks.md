# Tasks: fix-register-user-enumeration

## 1. Auth-service: non-enumerable Register & timing-safe Login

- [x] 1.1 In `pagepocket/services/auth-service/servicer.py` `Register()`: remove the `ALREADY_EXISTS` branch — on duplicate email, perform `pwd_context.hash(_bcrypt_truncate(password))` (timing parity with the success path, D2) and return a generic `auth_pb2.AuthResponse()` with unset token/user fields, identical to the success response shape (D1)
- [x] 1.2 Remove token issuance from the register success path so `Register` never returns `access_token`/`refresh_token`/`expires_at` (D1); keep user creation (bcrypt hash, `plan='free'`, `is_verified=False`) unchanged
- [x] 1.3 In `Login()`: add module-level `DUMMY_BCRYPT_HASH`; when user is missing or `password_hash` is NULL, run `pwd_context.verify(_bcrypt_truncate(password), DUMMY_BCRYPT_HASH)` before returning `UNAUTHENTICATED` "invalid credentials" (D2)

## 2. Auth-service: notification email (auth-email-notifications)

- [x] 2.1 Add SMTP env config to `pagepocket/services/auth-service/config.py`: `SMTP_HOST`, `SMTP_PORT` (default 587), `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM`, `MAIL_FROM_NAME`, `SMTP_TIMEOUT_SECS` (default 5) (D3) _(implemented: mailer reads SMTP_\* from the environment in shared/mailer.py; PUBLIC*APP_URL added in auth-service/config.py)*
- [x] 2.2 Create `pagepocket/services/auth-service/mailer.py` using stdlib `smtplib` + `email.message.EmailMessage`: best-effort send (log failures, never raise), skip + log once when `SMTP_HOST` unset (D3); include unit tests for unconfigured-skip and send-failure paths _(implemented: lives in pagepocket/shared/mailer.py with a log-only fallback; tests in auth-service/tests/test_mailer.py)_
- [x] 2.3 Wire the duplicate-registration notification in `servicer.py`: on duplicate email, dispatch the send on a daemon `threading.Thread` with the fixed content from D6 ("registration attempt, account unchanged and safe, sign in or ignore") (D4); test that send failures/skips leave the register response byte-identical
- [x] 2.4 Add Redis throttle before sending: `SET mail:dupreg:{email_lowercased} 1 NX EX 3600` — skip send when key exists or Redis is unavailable (D5); unit tests for repeat-attempt (≤1 email/hour) and Redis-down fail-closed behavior _(implemented: throttle key uses a SHA-256 fingerprint of the email, not the raw address)_

## 3. Auth-service tests

- [x] 3.1 Update `pagepocket/services/auth-service/tests/test_auth.py` `test_register_duplicate_email` (~line 217): assert generic success (no `ALREADY_EXISTS`), no duplicate row, response identical in shape to `test_register_success`
- [x] 3.2 Update `test_register_success`: assert no tokens in the `AuthResponse`
- [x] 3.3 Add login timing-uniformity test: with no user, assert the dummy-hash `verify` path executes (e.g., patched `pwd_context.verify` records the dummy hash) and code/details match the wrong-password case

## 4. API gateway

- [x] 4.1 In `pagepocket/services/api-gateway/routers/auth.py`: register route returns `202 {"message": <constant generic string>}` for every gRPC `OK`, no token fields, no 409 path; validation and rate-limit behavior unchanged (D7)
- [x] 4.2 Update `pagepocket/services/api-gateway/tests/test_gateway_integration.py` (~line 49): duplicate registration expects 202 generic body instead of tolerated 409; keep `tests/test_error_mapping.py` unchanged (`ALREADY_EXISTS → 409` mapping remains for other RPCs)
- [x] 4.3 Add/adjust a gateway unit test asserting the register response shape is constant regardless of upstream duplicate vs new

## 5. Frontend (Next.js)

- [x] 5.1 In `pagepocket/frontend/src/app/api/session/register/route.ts`: stop setting session cookies on register; pass through the 202 status and generic message body (D7)
- [x] 5.2 In `pagepocket/frontend/src/app/(marketing)/register/register-form.tsx` (~lines 95–104): delete the 409 branch, `conflictEmail` state, and conflict-only sign-in link; on any 2xx render the uniform confirmation panel ("If this email is new, we've created your account — sign in to continue") with a `/login?email=<submitted>` CTA; remove the `/app/onboarding` redirect (D7). Note: per `pagepocket/frontend/AGENTS.md`, consult `node_modules/next/dist/docs/` for current Next.js APIs before coding
- [x] 5.3 Update frontend vitest tests covering the register form (remove conflict-branch tests; add identical-outcome test for new vs existing email)
- [x] 5.4 Update Playwright e2e: `e2e/auth.spec.ts` register happy path ends at confirmation then signs in; `e2e/global-setup.ts` (~line 14) no longer treats 409 as acceptable _(implemented: e2e written, not executed (needs the live stack))_

## 6. Verification & ops

- [x] 6.1 Run auth-service pytest suite (in-memory SQLite) — all green
- [x] 6.2 Run api-gateway pytest suite — all green
- [x] 6.3 Run frontend checks: vitest, eslint, prettier, `pnpm build`
- [ ] 6.4 Manual smoke with docker-compose: register a new email and re-register the same email — both return identical 202 responses; with `SMTP_HOST` unset confirm skip-and-log; if a local SMTP catcher (e.g. MailHog) is available, confirm exactly one notification email per duplicate per hour
- [x] 6.5 Document the new `SMTP_*` / `MAIL_FROM` env vars in the deployment env files/runbook (`pagepocket` compose env, `scripts/prod` runbook notes); staging/prod values supplied by ops
