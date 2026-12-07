# Proposal: host-only-session-cookies

## Why

Web session cookies (`pp_access`, `pp_refresh`) are issued with `Domain=pagepocket.app`, and with wildcard DNS (`*.pagepocket.app`) every subdomain — including `server.pagepocket.app` — receives valid session tokens on every request. Any compromised or hostile subdomain (or XSS anywhere on any subdomain) can therefore capture usable session credentials; the hardening must be enforced by the browser, not by code convention.

## What Changes

- Rename session cookies to `__Host-`-prefixed, host-only cookies: `__Host-pp_access` and `__Host-pp_refresh`. The `__Host-` prefix makes browsers enforce: no `Domain` attribute, `Path=/`, and unconditional `Secure` — cookies are never sent to any subdomain.
- **BREAKING** — Remove the `COOKIE_DOMAIN` env mechanism entirely: env schema (frontend `src/lib/env.ts`), `.env.example`, cookie options, and the hand-rolled Set-Cookie serializer's `Domain=` branch in the `/api/pp` proxy route.
- Make the `Secure` attribute unconditional on session cookies (it is currently conditional on `NODE_ENV`; all other existing attributes already satisfy `__Host-` requirements).
- Update all cookie readers/writers to the new names: session routes, the `/api/pp` proxy route, `src/proxy.ts` middleware, `server-session.ts`, `http.ts`, and their tests.
- **BREAKING** — Users: existing logged-in web users hold old non-prefixed cookies and will be treated as logged out after deploy; a one-time re-login is required. Legacy cookies are cleared where cookies are cleared today.
- Unaffected / out of scope: the Google OAuth state cookie `pp_g_oauth` is already host-only and path-scoped (the model for the target pattern); backend services never touch cookies (the gateway is Bearer-only), so no backend changes; DNS and nginx are unchanged — wildcard DNS can stay, browsers simply stop sending the cookies to subdomains; the browser extension is unaffected (tokens live in `chrome.storage`, not cookies).

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `pagepocket-frontend-auth` — auth cookie requirements change from "scoped to `COOKIE_DOMAIN`" to "`__Host-`-prefixed host-only cookies; `Domain` attribute prohibited; `COOKIE_DOMAIN` removed".

## Impact

- `pagepocket/frontend/`:
  - `src/lib/auth/cookies.ts` — cookie names and options
  - `src/app/api/pp/[...path]/route.ts` — Set-Cookie serializer and cookie reads/sets
  - `src/app/api/session/route.ts`, `src/app/api/session/register/route.ts`, `src/app/api/auth/google/callback/route.ts` — cookie set/clear
  - `src/proxy.ts` — middleware cookie reads
  - `src/lib/auth/server-session.ts`, `src/lib/api/http.ts` — cookie reads
  - `src/lib/env.ts`, `.env.example` — `COOKIE_DOMAIN` removal
  - Tests: `cookies.test.ts`, `route.test.ts`, `start/route.test.ts`
  - Spec delta: `openspec/specs/pagepocket-frontend-auth/spec.md`
- Ops: the production env var `COOKIE_DOMAIN` becomes unused (remove from `.env.production.local` at deploy); no DNS/nginx/proxy changes.
- Users: **BREAKING** — one-time logout and re-login for existing web sessions after deploy.
