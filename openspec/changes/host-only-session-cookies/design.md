## Context

Web session cookies (`pp_access`, `pp_refresh`) are the only transport for the web session. They are issued in one module — `pagepocket/frontend/src/lib/auth/cookies.ts` — with `COOKIE_OPTS`: `httpOnly: true`, `secure: process.env.NODE_ENV === "production"` (conditional), `sameSite: "lax"`, `path: "/"`, and `...(env.COOKIE_DOMAIN && { domain: env.COOKIE_DOMAIN })`. `setAuthCookies()` sets both names with a 30-day `Expires` (lifetime is transport only; the gateway enforces token TTLs); `clearAuthCookies()` blanks them with `maxAge: 0`.

With `COOKIE_DOMAIN=pagepocket.app` in production, the `Domain=` attribute makes the browser deliver usable session tokens to **every** subdomain — and wildcard DNS (`*.pagepocket.app`) means any subdomain (including `server.pagepocket.app`) is a cookie-receiving origin. Code convention cannot stop a future misconfiguration; only the browser can.

Every Set-Cookie header is produced by a hand-rolled serializer in `src/app/api/pp/[...path]/route.ts` (`responseCookieSetter`, ~L194–224), including a `if (opts.domain) parts.push(\`Domain=${opts.domain}\`)`branch. It is the single choke point for cookie writes: silent-refresh re-sets (~L457, ~L469) and the definitive-401 clear (~L479) all go through`setAuthCookies`/`clearAuthCookies`. Cookie names are read (as literals today) in `api/session/route.ts`(GET probe, DELETE logout), the`/api/pp` proxy route (`pp_refresh`→ gateway`/auth/refresh`, `pp_access`→ Bearer),`src/proxy.ts`(middleware guards`/app/\*`), `src/lib/auth/server-session.ts`(decode-only), and`src/lib/api/http.ts` (Bearer attach).

Topology: the frontend is served on both `pagepocket.app` and `app.pagepocket.app` (Cloudflare → nginx → :3000; canonicalization is a pending decision tracked elsewhere). `server.pagepocket.app` is the FastAPI monolith (extension contract, X-API-Key) and never sees cookies; the gateway is Bearer-only with CORS allow_origins limited to the two frontend hosts. The browser extension stores tokens in `chrome.storage` (no pagepocket cookies); `src/utils/RequestQueue.ts` uses `credentials:"include"` only for scraped-site cookies, unrelated to pagepocket auth.

The in-repo model for the target pattern already exists: the Google OAuth state cookie `pp_g_oauth` (`src/lib/auth/google-oauth.ts`) is host-only and path-scoped, with a test asserting the header does **not** contain `Domain=`. No `__Host-`/`__Secure-` cookies are used anywhere yet. Governing spec: `openspec/specs/pagepocket-frontend-auth/spec.md` (a sibling change carries the spec delta replacing the COOKIE_DOMAIN-scoped requirement). Related active changes `harden-login-security` and `server-side-session-revocation` do not overlap.

## Goals / Non-Goals

**Goals:**

- Make the browser itself enforce host-only session cookies via the `__Host-` prefix: `__Host-pp_access`, `__Host-pp_refresh` — no `Domain` attribute, `Path=/`, unconditional `Secure`, never sent to subdomains.
- Centralize cookie names as exported constants in `cookies.ts` so a rename touches one file.
- Delete the `COOKIE_DOMAIN` mechanism entirely: env schema (`src/lib/env.ts`), `.env.example`, `.env.local`, README row, the `domain` field in `CookieOptions`, and the serializer's `Domain=` branch (dead code invites regression).
- Clear legacy `pp_access`/`pp_refresh` cookies at logout so old Domain-scoped cookies do not linger up to 30 days.
- Keep the change frontend-BFF-only: no gateway/monolith, CORS, DNS, or nginx changes.

**Non-Goals:**

- No transparent session migration (legacy-token fallback read, migrate-on-rotation) — see Decision 5.
- No host canonicalization decision (`pagepocket.app` vs `app.pagepocket.app`) — pending elsewhere (2026-10-20 marketing-site handoff); this change only accepts its consequence.
- No backend changes — the gateway never sees cookies (Bearer-only), the monolith uses X-API-Key.
- No changes to `pp_g_oauth` (already host-only), the extension, or wildcard DNS.
- No new server-side session state (revocation is the separate `server-side-session-revocation` change).

## Decisions

1. **`__Host-` prefix over plain host-only rename.** Names become `__Host-pp_access` / `__Host-pp_refresh`. Dropping only the `Domain` attribute achieves host-only delivery today, but relies on code convention; a future `Domain=` reintroduction or omitted `Secure` would silently restore subdomain leakage. The prefix makes the browser reject the cookie outright in those cases — regression becomes a visible login failure instead of a silent security hole. _Alternative considered:_ keep names, drop `Domain` — rejected: unenforced convention, the exact failure mode this change exists to remove.

2. **Centralized name constants in `cookies.ts`.** Export e.g. `PP_ACCESS_COOKIE = "__Host-pp_access"`, `PP_REFRESH_COOKIE = "__Host-pp_refresh"` and import them in every reader/writer (`api/session/route.ts`, proxy route, `src/proxy.ts`, `server-session.ts`, `http.ts`) and their tests. _Alternative considered:_ literal rename at each call site — rejected: five files of string literals is fragile and easy to miss one.

3. **Unconditional `Secure` in `COOKIE_OPTS`.** Required by the `__Host-` prefix. The current `NODE_ENV === "production"` conditional is dropped. Modern Chrome and Firefox treat `http://localhost` as a trustworthy origin and accept `Secure` cookies there, so local dev (the documented flow) keeps working. LAN-IP-over-http dev would break for auth flows — acceptable and documented. All other existing attributes (`httpOnly`, `SameSite=Lax`, `Path=/`) already satisfy the prefix contract.

4. **Full removal of the `domain` mechanism.** Delete `domain` from `CookieOptions`, the serializer's `Domain=` branch, `COOKIE_DOMAIN` from the zod schema in `env.ts`, `.env.example`, `.env.local`, and the README env table. Leaving any of it as "unused" code is an invitation for someone to re-add `Domain=` and break every session silently.

5. **Migration = one-time forced re-login; explicit legacy clear with hardcoded attributes.** After deploy, old `pp_access`/`pp_refresh` are simply not read; users are logged out and re-login once. To actually delete legacy cookies, the clearing Set-Cookie must repeat the **old** attributes: a host-only `Max-Age=0` cookie does NOT remove a Domain-scoped one. Since `COOKIE_DOMAIN` is being deleted from env, `clearAuthCookies()` additionally emits hardcoded legacy clears: `pp_access=; Domain=pagepocket.app; Path=/; Max-Age=0` (same for `pp_refresh`) alongside the new `__Host-` clears. The proxy route's definitive-401 path already uses `clearAuthCookies()`, so it inherits the legacy clear. _Alternative considered and rejected:_ transparent fallback read of legacy names + migrate-on-rotation — no user disruption, but it keeps a legacy read path alive up to 30 days and adds a second code path to test forever.

6. **Accept independent sessions per host.** With host-only cookies, `pagepocket.app` and `app.pagepocket.app` hold separate sessions. Both continue to work (stateless JWTs); logging in on one no longer logs you into the other. Accepted; host canonicalization is explicitly out of scope (Decision/Non-Goal above).

7. **Backend untouched.** Gateway (Bearer-only) and monolith (X-API-Key) never observe cookies; CORS allow_origins is unchanged (cookies are same-origin via the BFF proxy, not cross-sent). The change surface is the frontend BFF only.

## Risks / Trade-offs

- [Any code path emits `Domain=` or omits `Secure` on a `__Host-` cookie → the browser silently rejects it; login appears broken with no server error] → Tests (`cookies.test.ts`, `route.test.ts`, `start/route.test.ts`) assert the exact Set-Cookie header: prefixed name, `Secure` present, no `Domain=`, `Path=/`, `HttpOnly`, `SameSite=Lax`. The hand-rolled serializer in the `/api/pp` proxy route is the single choke point to audit for cookie writes.
- [Dev via non-localhost http origin (LAN IP) can't hold `Secure` cookies → auth broken in that setup] → Document localhost as the dev entrypoint in the README; LAN-https dev testing of auth flows is not supported. `pp_g_oauth` already behaves this way in practice.
- [Existing users silently logged out on deploy] → Announce a one-time re-login. Logout and 401-clear paths also delete legacy Domain-scoped cookies (hardcoded `Domain=pagepocket.app; Path=/; Max-Age=0`), so stale credentials do not linger for the full 30-day `Expires`.
- [Both apex and `app.` hosts now require separate login] → Accepted trade-off tied to host-only enforcement; document in the ops runbook until host canonicalization is decided.
- [Rollback re-deploy invalidates sessions a second time] → Acceptable: users re-login; no server-side session state exists to migrate (`server-side-session-revocation` is a separate change and unaffected by the rollback).

## Migration Plan

1. Land the code change (names, opts, serializer, readers, tests) as one commit; CI green including the Set-Cookie assertion tests.
2. Deploy. On the host, remove the now-unused `COOKIE_DOMAIN` line from `pagepocket/frontend/.env.production.local` before/at service restart (the zod schema no longer declares it; an extra var is harmless but stale config invites confusion).
3. Verify: `curl -i` the login endpoint and confirm Set-Cookie shows `__Host-pp_access=…; Path=/; HttpOnly; Secure; SameSite=Lax` with **no** `Domain=`; repeat for `__Host-pp_refresh`. In browser devtools, confirm the cookies appear host-only on the login host, are absent on a sibling subdomain, and that old `pp_access`/`pp_refresh` disappear after logout.
4. Confirm a logged-in flow end to end (session probe, `/api/pp` proxied request, silent refresh re-setting the `__Host-` cookies).
5. Rollback = revert the commit and redeploy; restore `COOKIE_DOMAIN=pagepocket.app` in `.env.production.local` if staying on the old build. Users re-login either way; no data migration exists or is needed.

## Open Questions

- None blocking.
- Host canonicalization (`pagepocket.app` vs `app.pagepocket.app` as the single login host) is pending in the 2026-10-20 marketing-site handoff and intentionally out of scope here; this change is correct under either outcome.
