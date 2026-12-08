# Tasks: host-only-session-cookies

## 1. Core cookie module (`pagepocket/frontend/src/lib/auth/cookies.ts`)

- [x] 1.1 Export name constants `PP_ACCESS_COOKIE = "__Host-pp_access"` and `PP_REFRESH_COOKIE = "__Host-pp_refresh"` and use them in `setAuthCookies()`/`clearAuthCookies()` instead of the `"pp_access"`/`"pp_refresh"` literals (design.md Decision 2).
- [x] 1.2 In `COOKIE_OPTS` make `secure: true` unconditional (drop the `NODE_ENV === "production"` conditional), delete the `domain?: string` field from `CookieOptions`, and delete the `...(env.COOKIE_DOMAIN && { domain: env.COOKIE_DOMAIN })` spread; remove the now-unused `env` import if nothing else in the file uses it (design.md Decision 3/4).
- [x] 1.3 Extend `clearAuthCookies()` to also emit legacy-name clears with hardcoded attributes — `pp_access=; Domain=pagepocket.app; Path=/; Max-Age=0` and the same for `pp_refresh` — alongside the new `__Host-` clears, since a host-only delete does not remove Domain-scoped cookies (design.md Decision 5; spec delta "Legacy cookies are cleared on logout").

## 2. Env and serializer cleanup

- [x] 2.1 Remove `COOKIE_DOMAIN` from `pagepocket/frontend/src/lib/env.ts` (zod schema line 7 and the `process.env` mapping line 43).
- [x] 2.2 Remove the `COOKIE_DOMAIN` line from `pagepocket/frontend/.env.example` and from `pagepocket/frontend/.env.local` (design.md Goal: full mechanism removal).
- [x] 2.3 In `pagepocket/frontend/src/app/api/pp/[...path]/route.ts` delete the serializer's Domain branch (`if (opts.domain) parts.push(\`Domain=${opts.domain}\`)`, ~line 218 in `responseCookieSetter`) and drop any now-dead `domain` handling; keep the serializer the single cookie-write choke point (design.md Context/Decision 4). _(implemented: serializer emits Domain ONLY for maxAge=0 legacy clears so the 401 path still removes old Domain-scoped cookies)_

## 3. Update cookie readers/writers to the shared constants

- [x] 3.1 `src/app/api/session/route.ts`: replace the `"pp_access"` literals (GET probe ~line 43, DELETE logout ~line 64) with the imported `PP_ACCESS_COOKIE`; `src/app/api/session/register/route.ts` only uses `setAuthCookies()` and inherits the rename — verify no literals remain.
- [x] 3.2 `src/proxy.ts`: replace `"pp_access"` / `"pp_refresh"` literals (~lines 17–18) with the imported constants.
- [x] 3.3 `src/lib/auth/server-session.ts` (`cookieStore.get("pp_access")`, ~line 28) and `src/lib/api/http.ts` (`store.get("pp_access")`, ~line 33): switch to the imported constants.
- [x] 3.4 In the proxy route's remaining read sites, use the constants: `pp_refresh` → gateway `/auth/refresh` read (~line 239) and the `pp_access` Bearer-attach read (~line 375).
- [x] 3.5 `pagepocket/frontend/scripts/marketing-captures.mjs`: update the `cookieHeader()` literal `` `pp_access=${access}` `` (~line 148) to `__Host-pp_access` (script cannot import the TS consts; keep the literal in sync via a comment pointing at cookies.ts).

## 4. Tests

- [x] 4.1 `src/lib/auth/cookies.test.ts`: update to the prefixed names and assert the exact attributes — `Secure` present even with `NODE_ENV=development`, `Path=/`, `HttpOnly`, `SameSite=Lax`, no `Domain=`; keep the 30-day-lifetime and empty-refresh-cookie cases (spec "Set-Cookie satisfies \_\_Host- requirements", "Secure attribute is unconditional").
- [x] 4.2 Extend `cookies.test.ts` (or add cases) asserting `clearAuthCookies()` emits the legacy clears with exactly `pp_access=; Domain=pagepocket.app; Path=/; Max-Age=0` and the `pp_refresh` equivalent, in addition to the `__Host-` clears (spec "Legacy cookies are cleared on logout").
- [x] 4.3 `src/app/api/pp/[...path]/route.test.ts`: update request fixtures (`Cookie: pp_access=…; pp_refresh=…` ~line 499, `cookieFor()` ~line 663) and all Set-Cookie assertions (~lines 548–549, 584–585, 604–606) to the prefixed names, asserting `Secure` and no `Domain=` on silent-refresh re-sets and the 401 clear.
- [x] 4.4 `src/app/api/auth/google/callback/route.test.ts`: update name assertions (~lines 120–121, 163–164); note `not.toContain("pp_access=")` is still true for `__Host-pp_access=` (substring match) — assert the exact prefixed names / absence explicitly.
- [x] 4.5 Run `src/app/api/auth/google/start/route.test.ts` and confirm it passes unchanged — `pp_g_oauth` is already host-only and must not be touched (proposal "Unaffected / out of scope").

## 5. Docs

- [x] 5.1 `pagepocket/frontend/README.md`: remove the `COOKIE_DOMAIN` row from the env table (~line 22) and note that dev auth requires a localhost/http-trustworthy origin because `Secure` is now unconditional (design.md Decision 3 risk).
- [ ] 5.2 `scripts/prod/README.md`: update the `pp_access`/`pp_refresh` references found by grep (~lines 656–670, incident notes) to the new names or annotate them as historical pre-migration names; docs only.

## 6. Verification (local only — no deployment in this change)

- [x] 6.1 Run the frontend unit test suite (`pnpm test` in `pagepocket/frontend`) — all cookie/auth tests green, including `start/route.test.ts`.
- [x] 6.2 Run a production build (`pnpm build` in `pagepocket/frontend`) — passes with `COOKIE_DOMAIN` fully removed from env schema and `.env` files.
- [x] 6.3 Grep sweep: no `COOKIE_DOMAIN` and no bare `"pp_access"`/`"pp_refresh"` literals remain under `pagepocket/frontend/src` (archive/openspec history excluded).
- [ ] 6.4 Local manual check per design.md Migration step 3, phrased as local verification: start the dev server, `curl -i` the login endpoint (`POST /api/session`) and confirm `Set-Cookie: __Host-pp_access=…; Path=/; HttpOnly; Secure; SameSite=Lax` with no `Domain=` (same for `__Host-pp_refresh`), then logout and confirm the response also carries the legacy `pp_access=; Domain=pagepocket.app; Path=/; Max-Age=0` clears.
