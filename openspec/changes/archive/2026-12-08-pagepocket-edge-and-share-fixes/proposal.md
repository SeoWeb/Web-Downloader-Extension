## Why

The PagePocket edge assumes "browser → Cloudflare → nginx → Next → gateway", and both the frontend and the gateway key their per-IP rate limits on `CF-Connecting-IP` on that assumption — but nothing enforces it: the production check on 2026-12-07 confirmed that a direct request to the origin IP reaches nginx, which listens on `0.0.0.0:443` with no Cloudflare allow-list, no `set_real_ip_from`, and no authenticated origin pulls. Separately, the public share asset proxy collapses every anonymous viewer into one 20/min bucket, and several smaller session/auth/build issues were found in the same review.

Verified findings (branch `security-audit-fixes`):

1. **HIGH (origin reachable — confirmed on prod)** — `pagepocket/frontend/src/lib/api/client-ip.ts:36-38` returns `CF-Connecting-IP` first, documented as "Trustworthy ONLY because nginx is reachable exclusively from Cloudflare" (`:14-16`). Nothing enforces that: no nginx allow/deny for Cloudflare ranges, no `set_real_ip_from`/`real_ip_header`, no authenticated origin pulls, no firewall rule documented in `scripts/prod/README.md` (host table `:9-15` only says "Cloudflare → nginx"); the origin IP is published in `README.md:120` and `scripts/prod/README.md:3`. A direct-to-origin client sets any `CF-Connecting-IP` per request → fresh gateway bucket each time (`services/api-gateway/middleware/rate_limit.py:85-106` honors it when the peer — the Next server — is trusted), defeating the 20/min auth limit and the per-IP layer of `harden-login-security`. The monolith (`server.pagepocket.app`, `TRUST_PROXY=true`) keys on the rightmost `X-Forwarded-For` (`server/app/api/routes/auth.py:48-66`): via Cloudflare without real-IP restoration that is a Cloudflare edge address (users sharing a PoP share a bucket); direct-to-origin traffic bypasses Cloudflare's WAF/DDoS layer entirely, and any forwarded header nginx passes through unmodified (e.g. `X-Forwarded-Host`, used to build `download_url`, `server/app/api/routes/sessions.py:49-53`) is attacker-controlled.
2. **MEDIUM** — the share asset proxy `pagepocket/frontend/src/app/api/sc/[token]/[...path]/route.ts:75` (file branch) and `:42` (images listing) call the gateway **without** `forwardedClientIpHeadersFrom`. The gateway sees the Next server as a trusted peer with no XFF/CF header and falls back to the peer address (`rate_limit.py:106`), so all anonymous share viewers worldwide share one `ip:<next-server>` bucket at 20/min (`rate_limit.py:39-40,279-282`). That bucket key (`ratelimit:ip:<ip>`, same `kind` as auth at `:272-275`) is also shared with the `/api/v1/auth/*` class. And 20/min per real viewer is too low for an archived page with dozens of assets.
3. **LOW** — `ecosystem.config.cjs:13-14` runs the frontend in pm2 cluster mode (`instances: "max"`), but the refresh single-flight in `src/app/api/pp/[...path]/route.ts:25,435-447` is a per-process `Map`. Two processes refreshing the same `pp_refresh` concurrently present an already-rotated token → auth-service reuse detection (`services/auth-service/servicer.py:514-520,544-547`) revokes **all** the user's refresh tokens → spurious logout. (Prod currently runs a single `nohup` process; `deploy-pipeline-hardening` moves it to systemd and removes pm2, which makes this latent rather than live.)
4. **LOW** — Google sign-in on an unverified password account (`services/auth-service/servicer.py:308-331`) sets `password_hash = None`, revokes refresh tokens and links Google. Correct against a squatter, but: the legitimate-but-unverified owner silently loses password login with no notice, and a squatter's outstanding access JWT stays valid up to its 1-hour expiry (code comment `:317-318` defers to `server-side-session-revocation`).
5. **LOW** — `src/app/(app)/app/page.tsx:13-29` `loadInitialPages()` catches _every_ error, including Next's dynamic-rendering control-flow signal thrown by `cookies()`/`headers()` (used in `src/lib/api/http.ts:51`), so `next build` logs a misleading `console.error` and Next cannot see the dynamic usage through the catch.

## What Changes

- **Origin access control (new capability)**: production nginx accepts HTTP(S) only from Cloudflare (allow-list of published Cloudflare ranges + `deny all`, kept current by a script) **and/or** Cloudflare Authenticated Origin Pulls (mTLS client cert verification); host firewall restricts :80/:443 to Cloudflare ranges; `set_real_ip_from <CF ranges>` + `real_ip_header CF-Connecting-IP` so `$remote_addr` is the real client; nginx overwrites (never passes through) `X-Forwarded-For`, `X-Real-IP`, `X-Forwarded-Host`, `X-Forwarded-Proto` and `CF-Connecting-IP` toward upstreams. Applies to `pagepocket.app`, `app.pagepocket.app` and `server.pagepocket.app` (monolith). A probe verifies direct-origin requests fail.
- **Defense in depth in code**: the frontend trusts `CF-Connecting-IP` only when the request demonstrably came through the enforced edge (nginx-set marker header or nginx-restored `X-Real-IP`), otherwise falls back to nginx's observed address.
- **Share asset limiting**: `/api/sc/*` forwards the viewer IP like every other BFF fetch site; the gateway gets a separate, higher per-IP class for share _asset/listing_ reads under its own Redis key namespace (independent of the auth bucket), while the share _viewer/validate_ route keeps the stricter class; immutable asset responses are cacheable at the edge.
- **Refresh single-flight across processes**: production runs exactly one Next server process (systemd, per `deploy-pipeline-hardening`) and `ecosystem.config.cjs` no longer configures cluster mode; if horizontal scaling is ever reintroduced, single-flight moves to a shared lock (Redis `SET NX` keyed by the refresh-token hash).
- **Google takeover of unverified accounts**: the owner is notified by email when Google sign-in clears a password, and the user's outstanding access tokens are invalidated (via `server-side-session-revocation`'s `token_version` bump once it lands).
- **Dashboard SSR**: `loadInitialPages()` rethrows Next control-flow errors (`unstable_rethrow`) before falling back.

Referenced, not duplicated: per-account login backoff and tighter login per-IP limit → `harden-login-security` (it depends on the client IP this change makes trustworthy); monolith `TRUST_PROXY` explicitness → `harden-login-security`; prod `/docs`, `/redoc`, `/openapi.json` exposure → `harden-prod-api-surface`; `token_version` → `server-side-session-revocation`; supervised frontend process → `deploy-pipeline-hardening`.

## Capabilities

### New Capabilities

- `origin-access-control`: The production origin (nginx on the host) is reachable only through Cloudflare; forwarded identity headers are set by nginx from verified sources; enforcement is verifiable by a direct-origin probe.

### Modified Capabilities

- `client-identity-propagation`: **Frontend Forwards the Real Client IP** covers the share asset proxy fetch sites and only trusts `CF-Connecting-IP` from the enforced edge; **Public Share Routes Are Rate Limited** splits share traffic into a viewer class and a higher asset class with key namespaces independent of the auth bucket.
- `pagepocket-frontend-auth`: new requirement that refresh single-flight holds across every server process serving the BFF (single process or shared lock).
- `pagepocket-auth-service`: **Google sign-in** — linking to an unverified password account notifies the owner and invalidates outstanding access tokens.
- `pagepocket-frontend-dashboard`: new requirement that SSR fallbacks never swallow framework control-flow errors.

## Impact

- **Host (user/sudo)**: `/etc/nginx/sites-enabled/*` (CF allow-list include, `set_real_ip_from`, header overwrites, optional `ssl_verify_client` for AOP), Cloudflare dashboard (Authenticated Origin Pulls, SSL mode Full (strict)), host firewall (ufw/nftables). Repo: `scripts/prod/nginx/` snippets + `scripts/prod/update-cloudflare-ips.sh` + runbook.
- **Frontend**: `src/lib/api/client-ip.ts`, `src/app/api/sc/[token]/[...path]/route.ts`, `src/app/(app)/app/page.tsx`, `ecosystem.config.cjs`, tests.
- **Gateway**: `services/api-gateway/middleware/rate_limit.py` (share asset class + distinct key kinds), tests. Coordinate with `harden-login-security`, which edits the same file's auth/login dispatch.
- **Auth service**: `services/auth-service/servicer.py` Google link path (email notification hook; `token_version` bump when available).
- **Users**: direct-origin access stops working (only affects attackers/scanners); share viewers stop getting 429s on asset-heavy pages.
