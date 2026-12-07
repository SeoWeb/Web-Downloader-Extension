## Why

The registration endpoint (`POST /api/v1/auth/register` → gRPC `AuthService.Register`) returns HTTP 409 "Email already registered" when the submitted email already has an account. This lets anyone probe the endpoint to enumerate which email addresses hold PagePocket accounts, enabling targeted phishing and credential-stuffing. A security review flagged this; the standard mitigation — a uniform generic response plus an owner-notification email — is well understood and low risk.

## What Changes

- Register no longer reveals whether an email exists: new and duplicate submissions get the identical generic success response (HTTP 202 + generic message). Register stops issuing session tokens entirely; users sign in after registering. **BREAKING** (HTTP response shape of `POST /api/v1/auth/register` and gRPC `AuthService.Register` semantics change; today only the Next.js BFF calls it).
- New best-effort email notification: when a registration is attempted for an existing email, the account holder receives a "someone tried to register with your email" notice via a new minimal SMTP mailer in auth-service. Sending never blocks or fails registration; it is skipped when SMTP is not configured.
- Login timing side-channel closed: the unknown-email path performs a dummy bcrypt verification so response timing no longer distinguishes existing from non-existing accounts (would otherwise undo the register fix).
- Per-email throttle (Redis) on notification emails so repeated duplicate-registration attempts cannot mail-bomb an account holder.
- Frontend register flow: remove the 409/conflict branch and conflict-email prefill; show a uniform "check your inbox / sign in to continue" confirmation with a link to `/login`.
- Tests updated across auth-service unit tests, gateway integration expectations, and frontend vitest + Playwright e2e.

## Capabilities

### New Capabilities

- `auth-email-notifications`: Minimal transactional email capability for auth-service: SMTP mailer utility, duplicate-registration notification, per-recipient throttling, and fail-open configuration behavior.

### Modified Capabilities

- `pagepocket-auth-service`: `Register` returns a generic, non-enumerable success response for both new and existing emails (no `ALREADY_EXISTS`, no tokens); `Login` must be timing-uniform for unknown emails via dummy hash verification.
- `pagepocket-api-gateway`: The `POST /api/v1/auth/register` route returns a generic 202 message body for all valid submissions (no 409 conflict path, no token payload).
- `pagepocket-frontend-auth`: The `/register` page shows a uniform confirmation and directs users to sign in instead of auto-logging-in and redirecting to onboarding.

## Impact

- **Code**: `pagepocket/services/auth-service/servicer.py` (Register, Login), new mailer module + config additions in auth-service; `pagepocket/services/api-gateway/routers/auth.py`; `pagepocket/frontend/src/app/(marketing)/register/register-form.tsx` and its page; BFF proxy `pagepocket/frontend/src/app/api/session/register/route.ts`; tests in auth-service, api-gateway, and frontend (vitest, Playwright e2e).
- **Contracts**: `auth.proto` stays unchanged (register response fields left unfilled); the HTTP register response shape changes as described above.
- **Ops**: new `SMTP_*` / `MAIL_FROM` env vars required in staging/production for notifications; the feature degrades gracefully (log + skip) when unset.
- **Non-goals**: email verification pipeline, welcome emails, queue/background-job infrastructure, changes to the browser extension or the extension monolith (`server/`).
