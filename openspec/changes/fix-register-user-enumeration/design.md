## Context

PagePocket's email registration path: Next.js BFF (`pagepocket/frontend/src/app/api/session/register/route.ts`) → FastAPI gateway (`pagepocket/services/api-gateway/routers/auth.py`, `POST /api/v1/auth/register`) → gRPC auth-service (`pagepocket/services/auth-service/servicer.py`, `Register()`, lines ~322–375). Duplicate emails currently hit servicer lines ~342–347: `ALREADY_EXISTS` / "Email already registered", mapped to HTTP 409 by `pagepocket/services/api-gateway/routers/__init__.py` (lines ~57–63) and passed verbatim to the browser. The frontend register form (`pagepocket/frontend/src/app/(marketing)/register/register-form.tsx`, lines ~95–104) shows "An account with this email already exists" plus a conflict-email sign-in prefill.

Stack facts: MySQL via SQLAlchemy 2.0, `User.email` unique/indexed (`pagepocket/services/auth-service/models.py`); bcrypt via passlib CryptContext, 12 rounds; tokens = PyJWT access (1h) + hashed rotating refresh tokens (`pagepocket/shared/jwt_utils.py`); Redis fixed-window auth rate limit 20/min/IP (`pagepocket/services/api-gateway/middleware/rate_limit.py`), fails open; **no email infrastructure, no queue/background-job system exists anywhere in the platform**; `is_verified` flag exists but only Google sign-in sets it. Login (`servicer.py` lines ~377–395) is already generic at the message level but has a timing side-channel: when the user is not found, `pwd_context.verify` never runs, so unknown emails fail fast. Only the Next.js web app calls register (browser extension uses the separate monolith `server/`, untouched here). Tests: pytest + in-memory SQLite + `_FakeRpcContext` (`auth-service/tests/test_auth.py`, duplicate-email test at lines ~217–220); gateway `tests/test_error_mapping.py` (lines ~245–248) and `test_gateway_integration.py`; frontend vitest + Playwright (`e2e/auth.spec.ts`, `e2e/global-setup.ts` line ~14 tolerates 409).

## Goals / Non-Goals

**Goals:**

- Make registration non-enumerable: identical observable response (status, body, timing profile, token behavior) for new and existing emails.
- Notify the legitimate account holder (best-effort email) when someone attempts to register with their address.
- Close the login timing side-channel that would otherwise still allow enumeration.
- Prevent mail-bombing abuse of the new notification.
- Keep dev/test environments runnable without SMTP.

**Non-Goals:**

- Email verification pipeline (`is_verified` gating, verification links) — future work.
- Welcome emails or any other transactional email.
- Queue/background-job infrastructure (no celery/rq exists; a daemon thread suffices at this scale).
- Changes to `auth.proto`, the browser extension, or the extension monolith (`server/`).
- Changes to gateway error mapping generally (`ALREADY_EXISTS → 409` stays for other RPCs, e.g. collections).

## Decisions

**D1 — Register returns a uniform generic response and never issues tokens.**
New and duplicate submissions both produce gRPC `OK` with an `AuthResponse` whose token/user fields are unset; the gateway register route returns `202 {"message": <GENERIC_MESSAGE>}` for both. Users sign in after registering.
Rationale: any observable difference re-enables enumeration — including token _presence_ (issue-tokens-only-for-new re-opens the leak; attackers just check whether they got a session). Issuing real tokens for duplicates would be account takeover. Dummy/garbage tokens for duplicates are distinguishable by calling an authenticated endpoint. Removing tokens from register for _everyone_ is the only fully uniform option that doesn't require an email-verification pipeline.
Alternatives considered: (a) keep tokens for new users + 409 for dupes — rejected, this is the bug; (b) fake tokens for dupes — rejected, still distinguishable; (c) full email-verification flow — rejected for scope; noted as future hardening.
Accepted UX cost: registration gains one sign-in step. The confirmation screen says "If this email is new, we've created your account — sign in to continue" (uniform for both cases) with the submitted email prefilled into the login link (safe: the requester typed it).

**D2 — Timing normalization on both register paths and login's unknown-email path.**
The success path already pays one bcrypt hash (12 rounds) for the password. The duplicate path performs the same `pwd_context.hash(password)` before responding, so both paths do equivalent crypto work. Login gains a module-level `DUMMY_BCRYPT_HASH` (of a random constant); when `user` or `user.password_hash` is missing, run `pwd_context.verify(_bcrypt_truncate(password), DUMMY_BCRYPT_HASH)` before returning `UNAUTHENTICATED "invalid credentials"`.
Alternative: sleeping a fixed duration — rejected; crypto-work mirroring is less gameable and adds no latency beyond what success already costs.

**D3 — Minimal SMTP mailer inside auth-service, stdlib only.**
New module `pagepocket/services/auth-service/mailer.py` using `smtplib` + `email.message.EmailMessage` (no new dependencies). Config via `auth-service/config.py` env vars: `SMTP_HOST`, `SMTP_PORT` (default 587), `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM`, `MAIL_FROM_NAME`, `SMTP_TIMEOUT_SECS` (default 5). When `SMTP_HOST` is unset: log once and skip (feature flag by omission — keeps dev/test/prod-rollout safe). Sends never raise into the caller.
Alternative: provider SDK (SendGrid/SES) — rejected; adds a dependency and vendor lock-in for one email type; SMTP creds work with most providers and self-hosted relays.

**D4 — Notification sent off-thread, best-effort.**
On the duplicate path, the servicer hands `(recipient_email)` to a daemon `threading.Thread` running the throttle check + SMTP send, then returns the generic response immediately. Failures are logged, never propagated; the security property does not depend on delivery (the uniform response is the fix — the email is a compensating awareness control for the legitimate owner).
Alternative: inline send — rejected, adds up to `SMTP_TIMEOUT_SECS` latency to a public endpoint and couples registration availability to SMTP availability. Alternative: Redis-backed job queue — rejected, no such infra exists; overkill for one email type.

**D5 — Per-recipient throttle via Redis to prevent mail-bombing.**
Before sending, `SET mail:dupreg:{email_lowercased} 1 NX EX 3600`; if the key exists, skip the send (max 1 notification per email per hour). If Redis is unavailable, skip the send (fail-closed: consistent with "best-effort email", prevents an SMTP flood when Redis is down, and register behavior is unaffected either way).
Rationale: without throttling, an attacker who ignores the per-IP rate limit (distributed sources) could spam the victim's inbox — turning a privacy fix into a harassment vector. The existing auth rate limiter (20/min/IP) stays as the first line.

**D6 — Notification email content constraints.**
Subject: "PagePocket registration attempt for your email". Body states: someone attempted to register with this email; the existing account was not changed and remains safe; if this was you, sign in instead; if not, no action is needed (ignore the attempt). No links beyond the standard sign-in URL; no security codes. Sent only to the stored address — the attacker learns nothing.
Alternative: "secure your account" action link — rejected; action links in unsolicited emails train users for phishing and would need a verification pipeline to be meaningful.

**D7 — Gateway + BFF + frontend behavior.**
`routers/auth.py` register handler: on gRPC `OK`, always return `202 {"message": GENERIC_MESSAGE}` (constant string, no per-case variation), `api_version` header unchanged; validation errors still map as today; auth rate limit unchanged. BFF `api/session/register/route.ts`: stops setting cookies on register, passes the body/status through. `register-form.tsx`: delete the 409 branch, `conflictEmail` state, and the conflict-only "Sign in instead" link; on any 2xx show the uniform confirmation panel with a `/login?email=…` CTA; remove the onboarding redirect.

## Risks / Trade-offs

- [Extra sign-in step confuses legitimate new users] → Uniform confirmation copy explicitly says "sign in to continue" with prefilled email; login page is one click away; onboarding banner still greets them after first login.
- [Attacker infers account existence by completing "registration" then attempting sign-in with a chosen password] → Inherent to any no-verification design; sign-in itself reveals nothing (generic invalid-credentials + D2 timing fix); the notification email alerts the real owner. Documented as residual risk; email verification is the future closure.
- [SMTP outage or misconfiguration] → Mailer is best-effort by contract (D3/D4): registration availability and response uniformity are unaffected; failures are logged.
- [Redis outage] → Throttle fails closed (no email), register unaffected; consistent with the gateway limiter's documented fail-open stance for _rate limiting_ while we choose fail-closed for _mail sending_.
- [Old frontend deployed against new backend (or vice versa)] → Backend-only deploy: old form's non-409 success path redirects to onboarding, which bounces an unauthenticated visitor to login — degraded UX, no error shown, no security issue. Frontend-only deploy: 409 branch simply never fires. Both orders safe; ship together in one release anyway.
- [Notifications used as existence oracle by the attacker] → Email goes only to the stored address and its _sending_ is never reflected in the HTTP response (uniform 202 regardless); throttle prevents volume-based signals.

## Migration Plan

1. No database migration (no schema change).
2. Add `SMTP_*` / `MAIL_FROM` env vars to staging/prod compose env (values from ops SMTP relay); absence in dev/test is fine (feature skips).
3. Deploy auth-service + api-gateway + frontend in one release (single compose stack + Next.js build).
4. Rollback: redeploy previous images; no data cleanup needed. Emails already sent are harmless by design.

## Open Questions

- Which SMTP relay/provider will staging and production use (ops decision; only creds needed, code is provider-agnostic)?
- Final copy for the notification email and the frontend confirmation text (drafts in D6/D7).
- Follow-up change (not this one): email verification pipeline to also gate fresh registrations, closing the residual risk noted above.
