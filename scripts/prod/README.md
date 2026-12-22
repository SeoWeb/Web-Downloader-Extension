# Production Operations Runbook — PagePocket + extension monolith

Host: `185.213.25.5` (Contabo), checkout: `/var/www/Web-Downloader-Extension`
(branch `pagepocket` = production trunk). Everything below is runnable from
this repo — **prod is only ever mutated by running these scripts / the deploy
workflow, never ad-hoc.**

## 1. Routing contract (spike, 2026-10-15 — authoritative topology)

| Public name             | Path                                                                                                                                                          | Backend                                                                                      |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| `server.pagepocket.app` | Cloudflare (proxied) → nginx :443 (`/etc/nginx/sites-enabled/server.pagepocket.app`) → `127.0.0.1:8000`                                                       | monolith (`server-app-1`)                                                                    |
| `pagepocket.app`        | Cloudflare → nginx :443 → `127.0.0.1:3000`                                                                                                                    | Next.js frontend — systemd unit `pagepocket-frontend` (`Restart=always`, journald logs; §4a) |
| `app.pagepocket.app`    | falls through to the same frontend via nginx's implicit default-server block (works by accident — one explicit `server_name` block would make it intentional) | Next.js frontend                                                                             |
| `admin.pagepocket.app`  | Cloudflare → nginx :443 → static UI `/var/www/admin.pagepocket.app/`; `/api/` → `127.0.0.1:8091`                                                              | admin dashboard (read-only; basic auth + nginx-injected `X-Admin-Token`, §18)                |
| (none)                  | gateway `127.0.0.1:8090` — **no public hostname**; nginx does not front it today                                                                              | pagepocket api-gateway                                                                       |

nginx provenance: the `:443` listener itself is reachable **only via
Cloudflare** once the §1b lockdown is rolled out (generated Cloudflare geo gate +
`set_real_ip_from` snippets, ufw, optional Authenticated Origin Pulls) —
every path in the table above then exists exclusively behind the CF proxy.

### Header provenance (origin-access-control)

- `X-Forwarded-Proto` / `Host` are set by **nginx**; `CF-Connecting-IP` is
  set by the **Cloudflare edge** (real client IP).
- **Real-IP restoration** (design D2): nginx restores the real client address
  from `CF-Connecting-IP` for **Cloudflare-range peers only** —
  `set_real_ip_from` for each published range + `real_ip_header
CF-Connecting-IP` + `real_ip_recursive on`
  (`/etc/nginx/snippets/cloudflare-realip.conf`, regenerated weekly by
  `update-cloudflare-ips.sh`, §1b). `$remote_addr` then IS the verified
  client everywhere in nginx.
- **Overwrite, never pass through**: nginx OVERWRITES — on every proxied
  request toward the frontend and the monolith — `X-Real-IP`,
  `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host` and
  `CF-Connecting-IP` (`X-Real-IP` / `X-Forwarded-For` / `CF-Connecting-IP`
  ← the restored `$remote_addr`; `X-Forwarded-Proto` ← `https`;
  `X-Forwarded-Host` ← `$host`). `$proxy_add_x_forwarded_for` is deliberately
  NOT used (appending would preserve attacker-controlled hops; the monolith
  keys on the rightmost XFF). Reference: `scripts/prod/nginx/header-overwrites.conf`.
  A client-supplied forwarding header can never reach an upstream — once the
  §1b rollout lands, the gateway/monolith rate-limit keys are trustworthy.
- Reaching :8000/:8090 directly (not through the proxy) means **every
  forwarding header is client-supplied and spoofable** — that is the rationale
  for 5.11's loopback-only port bindings (below).

Ports that USED to be open to the internet (external probe, spike finding c):
`33060` (monolith MySQL, root credential committed!), `8000`, `8090`. After
the 5.11 compose changes all three are loopback-only/unpublished; the
first deploy that lands them closes the exposure.

Health endpoints (both **GET only** — the monolith returns 405 for HEAD):

- monolith `GET http://127.0.0.1:8000/api/v1/health` → `{"status":"ok"}` (public body is status-only; `ok`/`degraded`). Details
  (`mysql`, `storage_*`, `version`) live at `GET /api/v1/health/details` with an
  `X-API-Key` header (any registered client key; export it as `SERVER_API_KEY`
  for `rotate-credentials.sh`, which falls back to `status == "ok"` when unset)
- gateway `GET http://127.0.0.1:8090/api/v1/health` → `{"status":"ok","api_version":"v1","rate_limiter":"ok"}`

## 1b. Origin lockdown — Cloudflare-only origin (origin-access-control)

Status: **repo artifacts landed; HOST ROLLOUT PENDING (user/sudo)**. The prod
check 2026-12-07 (§Context above) proved :443 served a direct request from
any peer. Enforcement is three layers driven from ONE generated range list:

1. **nginx geo gate** — an http{}-level `geo $realip_remote_addr
$from_cloudflare` map (conf.d) + `if ($from_cloudflare = 0) { return 444; }`
   in every public `server{}` block (`pagepocket.app`, `app.pagepocket.app`,
   `server.pagepocket.app`, default server). NOT `allow`/`deny`: realip
   rewrites `$remote_addr` before the access phase, so allow/deny together
   with realip would test the visitor and block everyone
2. **Authenticated Origin Pulls** (optional, recommended) — mTLS client-cert
   verification of Cloudflare's origin pulls; also stops other CF customers
   pointing their zones at our IP (the geo gate alone permits any CF-proxied
   traffic)
3. **ufw** — :80/:443/tcp only from CF ranges; :22 untouched (key-only)

Repo artifacts (never executed against prod by CI — the host rollout is an
operator act):

- `scripts/prod/update-cloudflare-ips.sh` — fetches
  `cloudflare.com/ips-v4` + `ips-v6` (`curl -fsS --max-time`; ANY fetch
  failure aborts non-zero), validates EVERY line as a strict CIDR
  (python3 `ipaddress`; empty/garbage/foreign-version lines abort; range-count
  floors guard against a truncated body locking everything out),
  generates `cloudflare-geo.conf`, `cloudflare-gate.conf`,
  `cloudflare-realip.conf` and `cloudflare-ufw.sh` into a staging dir, then
  runs `nginx -t` against a SYNTHETIC config that includes the nginx files (live config untouched).
  - **DRY-RUN (default)**: prints diffs vs the installed copies; changes
    nothing.
  - **`--apply` (root)**: `.bak-<ts>` backups → atomic installs
    (`/etc/nginx/conf.d/cloudflare-geo.conf`,
    `/etc/nginx/snippets/cloudflare-{gate,realip}.conf` +
    `/usr/local/sbin/cloudflare-ufw.sh`; all prepared first, then renamed
    back-to-back) → `nginx -t` on the FULL live
    config → `systemctl reload nginx` ONLY on success. On ANY failure the
    backups are restored, nginx is never reloaded, exit is non-zero — the
    live config stays unchanged (spec scenario "Range list update is safe").
    The ufw script is installed but NEVER executed by the script or any
    automation.
- `scripts/prod/nginx/` — copy-in reference snippets (`README.md` inside
  explains each + the include pattern): `header-overwrites.conf`,
  `default-server.conf` (444 + `ssl_reject_handshake`),
  `authenticated-origin-pulls.conf`, `site-example.conf`
- `scripts/prod/systemd/cloudflare-ips-update.{service,timer}` — weekly
  refresh (Sunday 04:20 + `Persistent=true` catch-up; install steps in the
  service-unit header). Results log via `logger -t cloudflare-ips-update` —
  hook alerting to that tag.

### Rollout order (user/sudo — do NOT reorder; each step gates the next)

1. Backup: `sudo tar -czf ~/nginx-backup-$(date +%F).tgz /etc/nginx/sites-enabled/ /etc/nginx/nginx.conf`
2. `sudo scripts/prod/update-cloudflare-ips.sh` (dry-run; review) →
   `sudo scripts/prod/update-cloudflare-ips.sh --apply` (installs snippets +
   reloads nginx — still harmless until sites include them)
3. FIRST make `app.pagepocket.app` explicit (add it to the `pagepocket.app` block's `server_name` or a dedicated block; see "Host apply steps" 4a), then on the `pagepocket.app` block add the includes per
   `scripts/prod/nginx/site-example.conf` (realip + gate +
   header-overwrites) → `sudo nginx -t` → `sudo systemctl reload nginx`
4. Verify BOTH probes (below): site still works VIA Cloudflare; direct-IP
   probe now refused
5. Roll to `server.pagepocket.app` (and any dedicated `app.` block), then the default
   server (`scripts/prod/nginx/default-server.conf`, 444) — `nginx -t` +
   reload + probes after EACH
   - **GOTCHA:** before the 444 default server lands,
     `app.pagepocket.app` "works by accident" via default-server
     fall-through (§1 table). Once it lands, that fall-through returns 444 —
     app.pagepocket.app MUST have its own explicit block by then (step 3
     does this).
6. Firewall: review then `sudo bash /usr/local/sbin/cloudflare-ufw.sh`
   (pins SSH :22 open first, enables ufw, CF-only 80/443; idempotent).
   Confirm the SSH session survives BEFORE disconnecting; re-run the probes.
7. (Optional/recommended) AOP: download the origin-pull CA, stage
   `ssl_verify_client optional` on ONE site + log `$ssl_client_verify` for a
   day, then flip to `on` (`scripts/prod/nginx/authenticated-origin-pulls.conf`)
8. Install the weekly timer (`sudo scripts/prod/install-root-scripts.sh --enable`; the units run
   ROOT-OWNED copies in `/usr/local/sbin`, see the unit header)
9. Record both probes in the log table below

Rollback: restore a `.bak-<ts>` snippet (or remove the includes) →
`nginx -t` → reload; firewall: delete the `cloudflare-web` rules
(`sudo ufw status numbered` → `sudo ufw delete <n>`) or `sudo ufw disable`.
Code stays backward compatible (D3's client-ip fallback ordering).

### Probes (run after EVERY nginx or firewall change — spec: recorded evidence)

Direct-origin (from a NON-Cloudflare network — phone hotspot, home line):

```bash
curl -sk --resolve pagepocket.app:443:185.213.25.5 https://pagepocket.app/ -o /dev/null -w '%{http_code}\n'
# EXPECT: connection refused/reset, TLS failure, or 403/444 — NEVER page content
# repeat with --resolve server.pagepocket.app:443:185.213.25.5 https://server.pagepocket.app/
```

Header-spoof (through Cloudflare — proves restoration, not just blocking):

```bash
curl -sS -H 'CF-Connecting-IP: 203.0.113.9' -o /dev/null -w '%{http_code}\n' https://app.pagepocket.app/api/session
# then on the host: sudo tail -n 5 /var/log/nginx/access.log
# EXPECT: YOUR real public IP as $remote_addr (restored via CF-Connecting-IP);
# 203.0.113.9 must appear NOWHERE (nginx overwrites, never passes through — §1)
```

### Probe log (spec: both probes recorded after every nginx/firewall change)

| Date | Change | Direct-origin result | Spoof result | Operator |
| ---- | ------ | -------------------- | ------------ | -------- |
|      |        |                      |              |          |
|      |        |                      |              |          |

### Cloudflare cache rule — share assets (task 4.6; decision recorded)

Create ONE edge cache rule in the Cloudflare dashboard (zone
`pagepocket.app`): match path **`/api/sc/*/assets/*`** (the share-proxy
asset subpath) → _Eligible for cache_ + **Respect origin cache-control**
(origin sends `Cache-Control: public, max-age=3600`). Nothing else becomes
cacheable.

**Decision (Open Question "cache max-age vs revocation latency" — resolved):
the origin keeps `Cache-Control: public, max-age=3600` UNCHANGED** — the
share-proxy `route.ts` is NOT modified by this change (out of scope). The
documented trade-off: after a share link is revoked, its assets can still be
served from the Cloudflare edge only until the CDN TTL configured in the
gateway's share-asset `Cache-Control` expires (**max 1 h**; the share-caching
change shortens the TTL for revoked shares, so revoked shares stop being served
within that configured TTL). The rule respects origin headers, so TTL changes
need no edge-side change.

### Share traffic notes (rate classes + share-service load, D4/task 4.5)

- **Rate classes:** share ASSET reads (`/api/v1/share/public/{token}/f/**`
  - `/images`) run in their own gateway class — env
    `SHARE_ASSET_LIMIT_PER_WINDOW` (default **300**/min per IP, Redis
    namespace `ip_share_asset:*`), independent of the 20/min share viewer
    class (`ip_share_view:*`) and the auth class (`ip_auth:*`). Env-var
    documentation: §2 table (`pagepocket/.env`). The var is passed through
    `pagepocket/docker-compose.yml`; the in-container default is 300.
- **Share-service load (task 4.5 finding):** every asset hit (`/f/**`,
  `/images`) calls share-service `ValidateToken`, which runs view recording.
  With Redis UP the `view_count` DB write is deduped (max 1 UPDATE per token
  per 5-min window). With Redis DOWN every asset hit falls back to a
  SYNCHRONOUS DB UPDATE — an asset-heavy shared page (~100 assets) then
  causes ~100 DB writes per view. **Keep Redis healthy** (roll procedure:
  §3 step 5 / `roll-redis-password.sh` is a brief fail-open window by
  design). Documented in `share-service/servicer.py::_record_view`; the edge
  cache rule above absorbs repeat loads while Redis is up.

## 2. Environment files the host must have BEFORE the first hardened deploy

`pagepocket/.env` (0600):

| Variable                                                                                                                                              | Required?                                                       | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| ----------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `REDIS_PASSWORD`                                                                                                                                      | **REQUIRED** — prod compose refuses to render without it (5.10) | generate: `openssl rand -hex 24`; or run `scripts/prod/roll-redis-password.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `JWT_SECRET`                                                                                                                                          | REQUIRED in practice                                            | gateway refuses to boot in prod with unset/dev-default (4.6); already differs from the default per the spike                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `MYSQL_ROOT_PASSWORD`                                                                                                                                 | REQUIRED by 5.12                                                | rotated off the committed default by `scripts/prod/rotate-credentials.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `CORS_ALLOW_ORIGINS`                                                                                                                                  | optional                                                        | default `https://pagepocket.app,https://app.pagepocket.app`; append published `chrome-extension://` origins                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `TRUSTED_PROXIES`                                                                                                                                     | optional (NARROWED default in compose)                          | default `172.18.0.1,172.17.0.1` — only the docker bridge gateway IPs a host→`127.0.0.1:8090` connection can be source-NATed to (nginx AND the host-side Next.js server both traverse docker-proxy). Verify the actual value on the host (see §TRUSTED_PROXIES rollout) and set it here                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `BASE_URL`                                                                                                                                            | **REQUIRED** (share arming, 4.8)                                | prod overlay refuses to render without it; the share-service fail-fast now actually runs (`ENVIRONMENT=production` is armed). Expected: `https://pagepocket.app` — confirm the public short-link host before the deploy                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `DB_PASSWORD_AUTH` / `DB_PASSWORD_ARCHIVE` / `DB_PASSWORD_LIBRARY` / `DB_PASSWORD_SEARCH` / `DB_PASSWORD_SHARE`                                       | **REQUIRED** (D12/2.16)                                         | prod overlay refuses to render without them; the scoped users `pagepocket_<svc>` are created/rotated by `scripts/prod/rotate-db-users.sh`, which generates + writes these. Run it BEFORE the first deploy carrying the overlay (the render fails fast otherwise)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `MAX_UPLOAD_BYTES`                                                                                                                                    | optional                                                        | default `268435456` (256 MB, matching the gRPC limit)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `MAX_INGEST_ASSETS`                                                                                                                                   | optional                                                        | default `200` — per-ingest asset-count cap (D2)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `GATEWAY_WORKERS`                                                                                                                                     | optional                                                        | default `2` — uvicorn workers for the gateway (D1); Redis-backed limiter makes multi-worker safe                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `SHARE_ASSET_LIMIT_PER_WINDOW`                                                                                                                        | optional                                                        | default `300` — per-IP share ASSET class limit (`pagepocket-edge-and-share-fixes` D4): `/api/v1/share/public/{token}/f/**` + `/images` rate-limit into their own Redis namespace `ip_share_asset:*`, independent of the 20/min viewer class (`ip_share_view:*`) and the auth class (`ip_auth:*`). Passed through by `pagepocket/docker-compose.yml`. See §1b "Share traffic notes"                                                                                                                                                                                                                                                                                                                                                                                                   |
| `R2_*`                                                                                                                                                | as before                                                       | unchanged                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` / `MAIL_FROM` / `MAIL_FROM_NAME` / `SMTP_TIMEOUT_SECS` / `SMTP_STARTTLS` / `PUBLIC_APP_URL` | optional (fix-register-user-enumeration 6.5)                    | passthrough to auth-service only (`docker-compose.yml`, merged into prod). Unset `SMTP_HOST` = log-only mailer (mail skipped, recipient masked, registration unaffected). Real sending needs `SMTP_HOST` + `MAIL_FROM` (or `SMTP_USER` as an address); defaults: port 587, STARTTLS on, timeout 5 s, from-name `PagePocket`, `PUBLIC_APP_URL` `https://pagepocket.app`. **Cloudflare Email Service (reference setup)**: `SMTP_HOST=smtp.mx.cloudflare.net`, `SMTP_PORT=465` — implicit TLS, the mailer uses `SMTP_SSL` on 465 and `SMTP_STARTTLS` is ignored there; `SMTP_USER` is the literal string `api_token` (NOT an email address) and `SMTP_PASSWORD` is a Cloudflare API token with the "Email Sending: Edit" permission. Values are supplied by ops; no secrets in the repo |

`server/.env` (0600) — new interpolated keys (5.12):

| Variable                        | Required?                                    | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------- | -------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `MYSQL_ROOT_PASSWORD`           | REQUIRED by 5.12                             | legacy default `root_password` remains only as a dev fallback                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `MYSQL_USER` / `MYSQL_PASSWORD` | REQUIRED by 5.12                             | feed `MYSQL_CONNECTION_STRING` + the db container                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `TRUST_PROXY`                   | REQUIRED in prod                             | `true` — REQUIRED for TWO reasons behind nginx: (1) without it `download_url` is built from uvicorn's http scheme behind the proxy → the extension rejects the download; (2) without it the per-IP **registration** limiter keys every client by the nginx peer address, so all registrants share the proxy's single 5/min bucket (shared-bucket collapse → mass registration 429s). The monolith logs a rate-limited WARNING when requests carry `X-Forwarded-For` while `TRUST_PROXY` is off — treat it as a prod-config alarm                                                                                        |
| `COMPOSE_FILE`                  | **REQUIRED** (server-runtime-reliability D4) | `docker-compose.yml:docker-compose.pagepocket.yml` — pins the base + cloud overlay so plain `docker compose …` commands in server/ always render the overlay-applied config. WITHOUT it the monolith boots STANDALONE: cloud binding/push silently disabled (the app still starts healthy — nothing crashes, `ARCHIVE_*`/`AUTH_*` just interpolate empty), so the loss is easy to miss. Compose reads this from the project `.env`, which is why runbook/script commands stay overlay-safe even where they spell out no `-f` flags. Rollback note: remove this line when reverting to the old single compose file (§10) |

`SERVER_API_KEY` (operator shell env, NOT a `.env` key): an API key of any
registered client, exported when running `rotate-credentials.sh` (and by hand
for the §7 details probe) so verification can call the authenticated
`GET /api/v1/health/details` (`mysql`, `storage_*`, `version`). Optional for the
script: unset falls back to the public `status == "ok"` check.

`COMPOSE_FILE` mechanics: `server/docker-compose.yml` is now the STANDALONE
base (app + db, `./storage` mount, credentials, loopback port — no
`../pagepocket` mounts, no external network, no hard-coded gRPC env); the
cloud integration lives in `server/docker-compose.pagepocket.yml` (service
addresses, cert paths, `PROTO_DIR`, the two `../pagepocket` mounts, the
`pagepocket-monolith` network, and the cert `group_add`/narrowed cert mount
owned by `deploy-pipeline-hardening`). See `server/README.md` for the full
standalone-vs-pagepocket matrix.

`TRUST_PROXY` and the registration limiter: the per-IP registration
throttle (5/min) is keyed by `get_client_ip` — the peer address unless
`TRUST_PROXY=true`. Production binds `127.0.0.1:8000` behind nginx, so
with `TRUST_PROXY` unset every registrant's key is the nginx hop address:
all clients collapse into ONE bucket and a handful of registrations 429
everyone. Verify `TRUST_PROXY=true` in `server/.env` on the host as part
of the pre-deploy env checklist (both for `download_url` and for
registration limiting). harden-login-security 3: `server/docker-compose.yml`
now sets `TRUST_PROXY=${TRUST_PROXY:-true}` explicitly and the pagepocket
overlay sets `ENVIRONMENT=production`, so the app REFUSES TO BOOT in prod with
`TRUST_PROXY=false`. Prod's `server/.env` already has `TRUST_PROXY=true`.
Verify after a monolith rebuild: `docker exec server-app-1 printenv TRUST_PROXY`
prints `true`.

The monolith's MySQL credential is no longer only a committed literal:
`server/docker-compose.yml` interpolates `${MYSQL_*}` from `server/.env`.

## 3. First hardening deploy — ordered sequence

Each step is run/reviewed by the operator in order. Do NOT skip ahead: 5.13
and the compose changes interlock (prod compose requires `REDIS_PASSWORD`).

1. **Ship this change to `origin/pagepocket` and let CI go green.**
   `ci.yml` now runs on both branches (5.7), executes the 17 gateway
   integration tests against a real compose stack (5.1) and the monolith
   pytest suite (5.2). `deploy.yml` blocks on a green CI run for the exact
   SHA (5.8) — a red CI run now blocks deploys by construction.
2. **Pre-seed secrets** (one-time, on the host):
   `REDIS_PASSWORD` in `pagepocket/.env` — e.g.
   `printf 'REDIS_PASSWORD=%s\n' "$(openssl rand -hex 24)" >> pagepocket/.env && chmod 600 pagepocket/.env`.
   (Or skip this and let step 4 do it — but then the FIRST deploy's
   `up -d` recreates redis+services in one go; the coordinated script is the
   gentler path, so pre-seed first.)
3. **Deploy backend** (lands 5.11 loopback ports + :33060 removal + 5.10
   Redis auth + gateway healthcheck + AUTO_CREATE=false + the archive
   maintenance sidecar): `git push origin pagepocket` → `deploy.yml`
   `deploy-backend`. Order inside the job: build → infra up → **per-service
   `alembic upgrade head`** → recreate services → gateway recreate+restart →
   `GET /api/v1/health` poll (30×2s; the job FAILS on timeout).
   Spike finding (e): all five prod DBs are already at alembic head, so the
   first migration pass is a no-op — nothing to stamp.
   Verify the exposure closure: external probe of 33060/8000/8090 must now
   REFUSE connections.
   3b. **Rebuild the monolith** (user-ordered 2026-10-16 — IN scope for deploy
   day; the only consumer of the monolith today is the operator's own
   extension build, so no legacy-behavior contract applies): from
   `/var/www/Web-Downloader-Extension/server` with the pagepocket stack
   already up (step 3 created the `pagepocket-monolith` network):
   ```
   docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml build app
   docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml run --rm app alembic upgrade head
   docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml up -d
   ```
   The commands name the overlay explicitly (belt and suspenders): with the
   REQUIRED `COMPOSE_FILE=docker-compose.yml:docker-compose.pagepocket.yml`
   line in `server/.env` (§2), plain `docker compose …` resolves to exactly
   the same config, but the explicit flags keep the intent visible and work
   even in a shell where the env file was replaced. The compose attaches the
   confinement network (`pagepocket-monolith`) and the mTLS env is
   compose-provided by the overlay — no new server/.env keys needed.
   **Ownership/key preflight:** the app FAILS AT BOOT (not on first request)
   when `server/storage` is not writable by uid 10001 or a configured cert
   is unreadable — the error message names the path, uid and remedy and
   points at the `deploy-pipeline-hardening` **monolith release checklist**
   (chown `server/storage`, `fix-cert-perms.sh`, cert group). Complete that
   checklist BEFORE the rebuild (§Monolith release step 3).
   **Alembic on the legacy DB:** if `upgrade head` fails because tables
   predate alembic_version, inspect first (`alembic current`, table list),
   `alembic stamp head` ONLY if the schema matches current models, then
   re-run upgrade (no-op). Verify: `GET http://127.0.0.1:8000/api/v1/health`,
   `POST /api/v1/cloud/link` without a key → 401, and one binding round-trip
   from the operator's extension. This step SUBSUMES step 11's switch —
   step 11's reachability verification is still required.
4. **Rotate MySQL credentials**: `scripts/prod/rotate-credentials.sh --yes`
   (5.12 — monolith root + app user, pagepocket root; rewrites both env
   files 0600, recreates affected containers `--no-deps`, verifies both
   health endpoints). Run `--dry-run` first.
5. **Roll the Redis password** (if not pre-seeded in step 2, or to rotate):
   `scripts/prod/roll-redis-password.sh --yes` (5.13 — coordinated
   redis-first rolling restart; the limiter fails open during the seconds of
   the window, by design).
6. **Install the nightly backup cron** (5.4 — line below is NOT installed
   automatically; install it as the operator):
   ```
   15 3 * * * BACKUP_DIR=/home/siim/backups/mysql /var/www/Web-Downloader-Extension/scripts/prod/backup-mysql.sh >> /home/siim/backups/mysql/cron.log 2>&1
   ```
   **BACKUP_DIR decision (user, 2026-10-16):** `/home/siim/backups/mysql`
   — this is now ALSO the built-in default (`$HOME/backups/mysql` in
   backup-mysql.sh, rollback-backend.sh, restore-drill.sh; deploy.yml passes it
   explicitly). The old `/var/backups/mysql` default needed sudo. Run the drill with the same env:
   `BACKUP_DIR=/home/siim/backups/mysql scripts/prod/restore-drill.sh …`.
   Migrating to the FHS-standard path later is one sudo line
   (`sudo mkdir -p /var/backups/mysql && sudo chown siim:siim /var/backups/mysql`)
   plus moving the files.
   Freshness probe for alerting: `BACKUP_DIR=/home/siim/backups/mysql scripts/prod/backup-mysql.sh --check-fresh`
   (exit non-zero when the last successful backup is > 26 h old).
7. **Configure the off-host copy** (5.4/D7 — REQUIRED for the backup spec):
   `rclone config` a remote (R2 `s3:` type, B2, or `ssh:` to a second
   machine) and — recommended — a **`crypt` remote wrapping it**, so objects
   are encrypted client-side and the crypt keys live in the rclone config of
   wherever you run restores from (not in the DB). Then:
   `printf 'BACKUP_RCLONE_REMOTE=<crypt-remote:bucket/path>\n' >> /etc/environment`
   or export it in the cron line. Without it, backup-mysql.sh logs a loud
   WARNING and keeps local-only copies (which the spec does not accept
   long-term).
8. **Rotate the per-service DB users + cut services over** (D12/2.16 — run
   BEFORE the first deploy carrying the prod overlay, whose render FAILS
   without `DB_PASSWORD_*` in pagepocket/.env):
   `scripts/prod/rotate-db-users.sh --dry-run` → `--yes`. It generates the
   `DB_PASSWORD_*` values into pagepocket/.env, creates the
   `pagepocket_<svc>` users scoped to their own schemas, recreates the
   services (scoped DB_URLs) and verifies gateway health. See
   §DB-user rotation. (Never executed by the repo — deploy-gated.)
9. **Arm the share-service prod config** (4.8): set `BASE_URL` in
   `pagepocket/.env` (e.g. `https://pagepocket.app`) — the prod overlay
   hard-requires it. After the deploy that carries the overlay, verify a
   created short link points at the public host (NOT `http://localhost:8090`):
   `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec share-service printenv BASE_URL` + create a share link via the UI and open it.
10. **Restore drill** (5.5, fixed by D13/4.1): `scripts/prod/restore-drill.sh --db auth_db --yes`
    (default is a dry-run plan; `--yes` explicitly CREATEs the scratch DB —
    dumps carry no CREATE DATABASE/USE anymore — restores into it, compares
    exact row counts per table + alembic_version against the source, then
    runs the **canary**: a marker row inserted into
    `<scratch>.__restore_drill_canary` that is asserted to be ABSENT from
    the source DB (proof the restore targeted scratch only), and drops the
    scratch DB). Record the run INCLUDING the canary line below.
11. **Monolith network confinement — verification** (D12/2.17): if step 3b
    rebuilt the monolith on the new compose, the switch already happened —
    run §Monolith network confinement's reachability checks (archive/auth
    connect, search/library/share FAIL, monolith + frontend healthy) and
    record the output.
12. **CI-gated deploys from here on.** Nothing deploys the monolith
    automatically — after step 3b it runs current code; subsequent monolith
    rebuilds stay deliberate, operator-driven acts (see §Monolith release).

### Restore-drill log (spec: recorded evidence)

- **2026-10-16 17:35 UTC** — first drill after D13/4.1 fix. `--db auth_db --yes`.
  Backup: auth_db_20261016_173523.sql.gz (post-rotation, post-hardening deploy).
  Result: DRILL VERIFIED — all tables + row counts match; alembic_version row
  matches; **canary: marker row present in scratch, ABSENT from source** (restore
  targeted scratch only). Scratch dropped. Operator: coordinator agent.

| Date                                                 | Backup used                                     | DB      | Result                                     | Canary evidence                                                                                                            |
| ---------------------------------------------------- | ----------------------------------------------- | ------- | ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------- |
| 2026-12-08 06:17 UTC (deploy-pipeline-hardening 5.6) | auth_db_pre-deploy-drill_20261208_071741.sql.gz | auth_db | DRILL VERIFIED — tables + row counts match | marker row present in scratch `auth_db_drill_1796710661`, ABSENT from source; scratch dropped. Operator: coordinator agent |

## 4. Regular deploy flow (backend)

> **Atomicity rule (learned 2026-10-16):** a commit that touches ONLY backend
> paths deploys ONLY the backend — the frontend keeps its last build. The new
> frontend assumes the new gateway and vice-versa (share-validate schema,
> by-id viewer route), so **pair backend+frontend changes in one push, or
> hand-deploy the frontend immediately after** (build a fresh release dir
> `pagepocket/frontend-releases/<sha>` and `ln -sfn`-swap
> `pagepocket/frontend-current`, then restart the unit — mirror of
> `deploy-frontend`, see §4a. The old staged-build/`.next`-swap recipe is
> gone).

`git push origin pagepocket` → CI (same SHA) must be green → `deploy.yml`:

1. `git fetch origin` on the host, then **SHA pinning (D13/4.2)**: the job
   aborts unless `git rev-parse origin/pagepocket` equals the gated
   `DEPLOY_SHA` (a newer commit landing mid-queue is NOT shipped — re-run
   the deploy for the newer SHA). Before resetting it records
   `PREV_SHA=$(git rev-parse HEAD)` — the currently-deployed SHA, the
   rollback target if this release fails — then
   `git reset --hard "$DEPLOY_SHA"`. The host tree is therefore always
   EXACTLY the commit CI gated.
2. `docker compose -f docker-compose.yml -f docker-compose.prod.yml build <services>`
3. `up -d --no-deps mysql redis` (idempotent) + wait for mysql `healthy`
4. **pre-migration backups (5.2/D3, fail-closed):** per service compare
   `alembic current` vs `heads`; every DB with pending revisions is dumped
   BEFORE any migration runs:
   `scripts/prod/backup-mysql.sh --tag pre-deploy-${DEPLOY_SHA:0:12} --db <db>`
   → `$BACKUP_DIR/pre-deploy/<db>_pre-deploy-<sha12>_<ts>.sql.gz`. A failed
   backup ABORTS the deploy (no schema change has happened yet). DBs already
   at head are skipped — no backup, no delay.
5. per service: `docker compose run --rm --no-deps <svc> python -m alembic -c /app/alembic.ini upgrade head`
   — **Alembic is the single authoritative schema mechanism** (5.6);
   `AUTO_CREATE=false` in prod means implicit `create_all` can never shape
   prod. Migrations MUST keep release N-1 working (expand/contract — see
   §Expand/contract migration rules); non-compliant ones carry an
   `IRREVERSIBLE:` docstring marker.
6. recreate services + `archive-maintenance`
7. `up -d --no-deps api-gateway` + `restart api-gateway`
   (**gotcha:** stale gRPC channels to recreated services — the restart
   re-dials; do not skip it)
8. poll `GET http://127.0.0.1:8090/api/v1/health` 30×2s — non-200 fails the
   job. Only AFTER the gate passes is the rollback pointer recorded:
   `DEPLOY_SHA` → `/var/www/Web-Downloader-Extension/.deploy/last-good-sha`,
   so that file always holds the last deploy that PASSED its health gate;
   the previous value is first copied to `.deploy/previous-good-sha`
   (`scripts/prod/rollback-backend.sh` reads both — §10). Backend and
   frontend deploy scripts, `rollback-backend.sh` and `monolith-release.sh`
   all take the shared lock `$HOME/.deploy/lock` (flock) so they never overlap.
   The pre-migration backups use `BACKUP_DIR=$HOME/backups/mysql`.
   Path filters (`changes` job) diff against the last SUCCESSFUL deploy run's
   commit (falls back to deploying everything when unknown), not
   `github.event.before`.

**Post-deploy admin check (harden-admin-grants; operator, on the host, no
sudo — after EVERY backend deploy, once the health gate above passed):**

```bash
cd /var/www/Web-Downloader-Extension
bash scripts/prod/verify-admin-grants.sh   # EXPECT: "VERDICT: OK — zero drift", exit 0
bash scripts/prod/smoke-admin.sh           # EXPECT: every check PASS, "VERDICT: PASS", exit 0
```

Record both verdicts in the deploy log / the `docs/RELEASE_CHECKLIST.md`
release log. The gateway health gate does NOT cover the admin surface: on
2026-12-21 every admin mail endpoint returned 500 while
`/api/admin/users` answered 200. Drift → converge per "Admin DB grant
convergence" (§19a); smoke exit 2 (`INCOMPLETE`, e.g. zero users) is not a
pass — record the WARNING.

Frontend deploys are CI-gated too (D13/4.3 + 1.1/D1): `deploy-frontend`
asserts `needs.ci-gate.result == 'success'` BY VALUE (plus backend
success/skipped), so a frontend-only push can no longer ship with red or
missing CI — not even when deploy-backend was merely SKIPPED by that same
red run. The job itself is now the release-layout flow of §4a: build into
`frontend-releases/<sha>`, swap the `frontend-current` symlink, three-probe
health gate, automatic re-point rollback on failure.

## 4a. Frontend: release layout, supervision and rollback (D2/D9)

The frontend is no longer a bare `nohup next start`. Two pieces, both
required:

**Release layout (D2).** Each deploy builds a FULL tree (source +
`node_modules` + `.next`) at `pagepocket/frontend-releases/<sha>`, then
flips ONE symlink — `pagepocket/frontend-current ->
frontend-releases/<sha>` — which the systemd unit's `WorkingDirectory`
resolves at exec time. Release-independent files live in
`pagepocket/frontend-shared/` (`.env.production.local`, `logs/`,
`next.log`) and are symlinked into every release (`next start`
auto-loads `.env.production.local` from the app dir; stdout/stderr go to
journald, so `next.log`/`logs/` are shared append-only leftovers, not the
primary log).

One-time host prep (user, before the FIRST deploy under this layout — the
deploy job fails fast with a `::error::` naming the missing dir):

```bash
cd /var/www/Web-Downloader-Extension/pagepocket
mkdir -p frontend-releases frontend-shared/logs
mv frontend/.env.production.local frontend-shared/.env.production.local
ln -sfn ../frontend-shared/.env.production.local frontend/.env.production.local  # keep the seed build functional
touch frontend-shared/next.log
ln -sfn frontend frontend-current   # seed at the EXISTING build; also the first deploy's rollback target
```

Keep the old `pagepocket/frontend` dir until the first deploy under the new
layout has passed its health gate (it is the seed source and fallback; the
deploy prunes `frontend-releases/` to the newest 3 releases).

**Supervision (D9) — systemd, not nohup/pm2.** Units live in
`scripts/prod/systemd/`:

- `pagepocket-frontend.service` — `User=siim`,
  `WorkingDirectory=/var/www/Web-Downloader-Extension/pagepocket/frontend-current`,
  `Environment=NODE_ENV=production HOSTNAME=127.0.0.1 PORT=3000` (loopback
  only — nginx is the sole public entry), `Restart=always`/`RestartSec=5`,
  logs to journald, `WantedBy=multi-user.target` (auto-starts at boot).
  `ExecStart` needs an ABSOLUTE node path
  (`/home/siim/.nvm/versions/node/v22.PATCH/bin/node node_modules/next/dist/bin/next start`)
  because systemd does not load nvm — **edit the patch version to the real
  one before installing** (`ls /home/siim/.nvm/versions/node/`), and update
  that line again on every node upgrade. CI pins node ≥22 for the frontend
  (undici v8 crashes on Node 20 — do not go lower).
- `pagepocket-frontend-health.timer` → `pagepocket-frontend-health.service`
  — every 2 min (`OnBootSec=2min` is the boot-time check;
  `OnUnitActiveSec=2min`), runs the root-owned copy `/usr/local/sbin/pagepocket-frontend-health` as `User=siim` (restart via the narrow sudoers rule below).
  Three probes against `127.0.0.1:3000`: (a) `GET /` → 2xx/3xx;
  (b) `GET /login` → 200 AND body contains `>Sign in</a>` — the
  server-rendered nav anchor (the login form itself is a `use client`
  component inside `<Suspense>`, so its strings never reach SSR HTML;
  verified byte-for-byte against the prerendered
  `frontend/.next/server/app/login.html`; the deploy job's inline health
  gate greps the SAME marker);
  (c) `GET /api/session` → 200 JSON with an
  `authenticated` key. On ANY failure: one `err`-priority log line
  (`logger -t pagepocket-frontend-health` — hook external alerting to that
  tag) and ONE `systemctl restart pagepocket-frontend`, then exit 1.

Installer steps (user, sudo — once; the unit headers repeat them):

```bash
# 0. stop the stray nohup/pm2 process first (port 3000 must be free):
pgrep -af "next-server|next start"; pkill -f "next start"; pkill -f next-server
ss -ltnp | grep :3000 || echo "port 3000 free"
# 1. EDIT ExecStart's node path in pagepocket-frontend.service (see above)
sudo cp scripts/prod/systemd/pagepocket-frontend.service /etc/systemd/system/
sudo scripts/prod/install-root-scripts.sh      # root-owned script copies + health/cloudflare units
sudo systemctl daemon-reload
sudo systemctl enable --now pagepocket-frontend pagepocket-frontend-health.timer
systemctl is-active pagepocket-frontend                      # expect: active
systemctl list-timers pagepocket-frontend-health.timer       # expect: ~2min schedule
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/   # expect 2xx/3xx
```

Deploy-side sudo (one narrowly scoped rule): create
`/etc/sudoers.d/pagepocket-frontend` (0440) allowing siim EXACTLY
`systemctl restart pagepocket-frontend` and `systemctl is-active
pagepocket-frontend` — the unit header carries both the `/bin/systemctl`
and `/usr/bin/systemctl` variants; keep the line(s) matching
`which systemctl` on the host and validate with
`visudo -cf /etc/sudoers.d/pagepocket-frontend`. Without the rule the
deploy fails closed at the restart step with a clear message.

Reboot behavior: the unit auto-starts via `multi-user.target` (no `@reboot`
cron line anymore); ~2 min after boot the health timer runs the three-probe
check, so a running-but-broken frontend is caught and restarted once, with
a journal `err` line as the alert hook. After any reboot verify:
`systemctl is-active pagepocket-frontend` and
`sudo journalctl -t pagepocket-frontend-health -n 5`.

Logs: `journalctl -u pagepocket-frontend` (app output), `journalctl -t
pagepocket-frontend-health` (probe results).

pm2 is dev-only now: `ecosystem.config.cjs` carries a DEV-ONLY header and
must never run in prod (its cluster mode is a correctness hazard besides).

## 4b. Monolith health timer — 2-min detection-only probe of `server-app-1`

`pagepocket-monolith-health.timer` → `pagepocket-monolith-health.service` —
every 2 min (`OnBootSec=2min` is the boot-time check;
`OnUnitActiveSec=2min`), runs the root-owned copy
`/usr/local/sbin/pagepocket-monolith-health` as `User=siim`
(`NoNewPrivileges=yes`). Why it exists: the 2026-12-09 reboot outage ran
~14 h unnoticed because nothing probed the monolith.

Probe semantics (container guard first, then ONE probe — GET never HEAD —
against `127.0.0.1:8000`, curl 5 s max-time):

- guard: `docker inspect server-app-1` must be `running` — siim is in the
  `docker` group, so NO sudo and NO sudoers rule (unlike the frontend
  unit, whose restart needs one). Catches a stray process squatting on
  :8000 while the container is dead (the 2026-12-08 frontend failure
  mode);
- `GET /api/v1/health` → 200 `{"status":"ok"}`: healthy — one info line,
  exit 0;
- 200 `{"status":"degraded"}`: serving but MySQL/storage impaired
  (`server/app/api/routes/health.py` — the only two public statuses, both
  HTTP 200) → **warn-only**: one warning line, exit 0 (the oneshot unit
  stays green — a permanently failed unit would drown the real failures);
- anything else (non-200 / refused / timeout) → one `err` line, exit 1.

**No restart, by design** (deviation from `frontend-health.sh`): the
monolith is a compose container with `RestartPolicy=always` (made
reboot-surviving in `341c2de`) — compose owns recovery, this unit owns
DETECTION + ALERTING; a probe-issued restart would add nothing and mask
half-up states.

Failure signal (hook external alerting to it): `journalctl -t
pagepocket-monolith-health -p err` (down; degraded is `-p warning`).
Detection lands in the journal ONLY — pair it with an external monitor on
the public `https://…/api/v1/health` (exposes only `{"status": …}`) as the
"someone finds out" step.

Install (sudo) / rollback:

```bash
sudo scripts/prod/install-root-scripts.sh           # root-owned copies + units, daemon-reload
sudo scripts/prod/install-root-scripts.sh --enable  # ... and enable --now (incl. this timer)
# manual equivalent:
sudo install -o root -g root -m 0755 scripts/prod/monolith-health-check.sh /usr/local/sbin/pagepocket-monolith-health
sudo install -o root -g root -m 0644 scripts/prod/systemd/pagepocket-monolith-health.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pagepocket-monolith-health.timer
systemctl list-timers pagepocket-monolith-health.timer   # expect: ~2min schedule
```

```bash
# rollback:
sudo systemctl disable --now pagepocket-monolith-health.timer
sudo rm /etc/systemd/system/pagepocket-monolith-health.{service,timer} /usr/local/sbin/pagepocket-monolith-health
sudo systemctl daemon-reload
```

Test plan (safe — no prod impact; env overrides `MONOLITH_HEALTH_BASE_URL`,
`MONOLITH_HEALTH_CONTAINER`):

```bash
sudo systemctl start pagepocket-monolith-health.service         # immediate run, no 2-min wait
sudo journalctl -t pagepocket-monolith-health -n 3 --no-pager
#   expect: OK: container server-app-1 running, GET http://127.0.0.1:8000/api/v1/health -> 200 {"status":"ok"}
MONOLITH_HEALTH_BASE_URL=http://127.0.0.1:59999 /usr/local/sbin/pagepocket-monolith-health; echo "exit=$?"
#   expect exit=1 + UNHEALTHY err line ('000', closed port — prod untouched)
MONOLITH_HEALTH_CONTAINER=bogus-name /usr/local/sbin/pagepocket-monolith-health; echo "exit=$?"
#   expect exit=1 + "container bogus-name is NOT running" — the reboot scenario,
#   as it would appear at boot+2 min
```

Degraded cannot be simulated without actually impairing prod MySQL/storage —
skip it; when real it is exit 0 + the `-p warning` line. Reboot:
`OnBootSec=2min` fires at boot+2 min, so a monolith that did not come back
is flagged from t+2 min instead of t+14h.

## 5. TRUSTED_PROXIES rollout (DONE 2026-10-16 — verified)

**APPLIED + VERIFIED**: the real bridge-gateway IP on this host is **172.19.0.1**
(NOT the 172.18.0.1/172.17.0.1 default). Host `.env` now carries
`TRUSTED_PROXIES=172.19.0.1,172.18.0.1,172.17.0.1`; gateway recreated. Verified
behavior: 25 same-XFF login burst → 20×401 + 5×429 (bucket trips at the limit);
6 distinct-XFF attempts → all 401 (fresh buckets); real host-origin login → 200.
Without the correct value EVERY web user shares one 20/min auth bucket — if the
docker network subnet ever changes (compose recreate re-picks it), re-derive the
gateway IP: `docker network inspect pagepocket_default --format '{{(index .IPAM.Config 0).Gateway}}'`.

## 5-legacy. TRUSTED_PROXIES rollout (D3/1.9 — original planning notes)

The compose default (both files) narrowed from the whole RFC1918 bridge
(`172.16.0.0/12`) to the two usual docker bridge **gateway** addresses:
`172.18.0.1,172.17.0.1`. Rationale: nginx (host) and the Next.js server
(host, plain `next start`) both reach the gateway via `127.0.0.1:8090`, so
the gateway's immediate peer is always the docker-proxy's source-NAT
address — the bridge gateway IP — never the proxy itself and never any
container.

Apply + verify:

```bash
# 1. What is the REAL gateway address of the prod network?
docker network inspect pagepocket_default --format '{{(index .IPAM.Config 0).Gateway}}'
# 2. If it differs from the default, set it in pagepocket/.env (comma-sep):
#      TRUSTED_PROXIES=<gateway-ip>
#    then recreate the gateway:
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --no-deps --force-recreate api-gateway
# 3. Verify limiter bucketing: two requests with the SAME
#    X-Forwarded-For behind a trusted proxy must share a bucket; requests
#    arriving directly on :8090 (peer = bridge gateway, now untrusted-
#    -header-wise) must key on the peer, not a spoofable header.
```

**Rollout caution:** if the configured value does NOT include the real
bridge gateway, every request appears to come from an untrusted peer and
the client identity degenerates to the gateway IP — all clients share one
rate-limit bucket (over-throttling, fail-closed direction). If it is too
broad, in-network peers can spoof `X-Forwarded-For` again. Verify with a
couple of authenticated 401/429 probes immediately after the change, and
coordinate the change with the nginx operator.

## 6. DB-user rotation (D12/2.16 — deploy-gated)

`scripts/prod/rotate-db-users.sh [--dry-run|--yes]`:

1. reads `DB_PASSWORD_*` from `pagepocket/.env`, generating any missing
   value (`openssl rand -hex 24`) and writing it back (0600, `.bak-<ts>`)
2. inside the pagepocket mysql container (credentials via short-lived 0600
   defaults file — never argv):
   `CREATE USER IF NOT EXISTS 'pagepocket_<svc>'@'%'` → `ALTER USER` (rotate)
   → `GRANT ALL PRIVILEGES ON <schema>.*` → `FLUSH PRIVILEGES`
3. prints `SHOW GRANTS` per user as evidence (each user must show usage +
   ALL on its own schema ONLY)
4. recreates the 5 services (`--no-deps --force-recreate`) + gateway
   restart so the overlay's scoped `DB_URL`s go live
5. verifies gateway `GET /api/v1/health` + no unhealthy containers

It also converges the admin dashboard user `pagepocket_admin` (REVOKE-first)
onto the canonical set in `lib-admin-grants.sh` — a privilege-destructuring
operation: follow it with `verify-admin-grants.sh` + `smoke-admin.sh`
(§19a rule 1; the script prints this as its `NEXT:` line).

Cross-schema access then FAILS at the database level (grants are the
boundary, not convention). Fresh datadirs are seeded by the mysql
container's `init-users.sh` from the same env values — no drift.

## 7. Monolith network confinement (D12/2.17 — deploy-gated)

The monolith attaches to `pagepocket-monolith` — the network that carries
ONLY archive-service and auth-service — instead of `pagepocket_default`
(`server/docker-compose.yml`). Docker's embedded DNS does not resolve
search-/library-/share-service on that network, so they are unreachable
from the monolith; no iptables involved. Applying the switch to the
RUNNING monolith is an operator action:

```bash
# 0. precondition: the pagepocket stack is up (creates pagepocket-monolith)
docker network inspect pagepocket-monolith >/dev/null && echo "network exists"

# 1. switch the monolith (recreate with the new networks config)
cd /var/www/Web-Downloader-Extension/server
docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml up -d --no-deps --force-recreate app

# 2. verify ALLOWED services resolve and connect
docker exec server-app-1 python -c "import socket;socket.create_connection(('archive-service',50052),timeout=3);print('archive OK')"
docker exec server-app-1 python -c "import socket;socket.create_connection(('auth-service',50051),timeout=3);print('auth OK')"

# 3. verify FOREIGN services are unreachable (all three must FAIL)
docker exec server-app-1 python -c "import socket;socket.getaddrinfo('search-service',50054)" && echo "LEAK: search resolvable" || echo "search blocked OK"
docker exec server-app-1 python -c "import socket;socket.getaddrinfo('library-service',50053)" && echo "LEAK: library resolvable" || echo "library blocked OK"
docker exec server-app-1 python -c "import socket;socket.getaddrinfo('share-service',50055)" && echo "LEAK: share resolvable" || echo "share blocked OK"

# 4. regression check: monolith + its own db + frontend still healthy
curl -s http://127.0.0.1:8000/api/v1/health | grep '"status":"ok"'
```

Rollback: `cd server && git checkout <previous-commit> -- docker-compose.yml
docker-compose.pagepocket.yml && docker compose -f docker-compose.yml -f
docker-compose.pagepocket.yml up -d --no-deps --force-recreate app` (or
revert the commit and recreate) — the monolith rejoins `pagepocket_default`.
If you roll back to a commit predating the compose split, also remove the
`COMPOSE_FILE` line from `server/.env` (§10) — the old single compose file
must not be rendered through a `COMPOSE_FILE` pointing at an overlay that
no longer exists.

## 8. Archive maintenance sidecar (5.9)

Implemented as a compose service (`archive-maintenance`, reusing the
archive-service image) rather than host cron — it deploys with the stack,
survives reboots (`restart: always` in prod), and the host offers no
crontab automation path (spike: root crontab blocked behind sudo password,
no user crontab). It calls, over mTLS, on the internal network only:

- `RetryPendingIndexing(limit=100)` every 5 min — pages whose search index
  failed at ingest (durable pending rows from wave-1 3.8)
- `SweepOrphanR2Objects(grace=7d)` daily — R2 prefixes with no `pages` row
  older than 7 days (reconciliation net for wave-1 2.9)

Script: `scripts/prod/archive-maintenance/loop.py` (bind-mounted read-only).
Logs: `docker logs pagepocket-archive-maintenance-1`. Env knobs (compose):
`RETRY_INTERVAL_SECONDS`, `RETRY_LIMIT`, `SWEEP_INTERVAL_SECONDS`,
`SWEEP_GRACE_SECONDS`, `SWEEP_MAX_PREFIXES`.
mTLS identity: the **api-gateway client cert** (the only CA-signed client
identity on the host; archive-service verifies CA signatures, not CNs). A
dedicated maintenance cert can replace it at the next coordinated cert
rotation.

## 8b. Quota drift repair (fix-quota-meter-drift)

One-off repair of the quota meter drift that the ledger change (D3) stopped
from growing: `scripts/prod/repair-quota-drift.py` recomputes every user's
`total_bytes` / `pages_this_month` from `pages` + `quota_reservations` and
repairs the counters. **Applying anything to production requires explicit
user approval — run the dry run, show the report to the user, apply only on
approval.** Dry run is the default and writes nothing.

### Preconditions (all required — the script also self-checks 1 and refuses otherwise)

1. Sections 1–3 of the change deployed: archive-service with the reservation
   ledger + refund envelope, `alembic upgrade head` at `004` so
   `archive_db.quota_reservations` EXISTS. Without the ledger the script
   exits non-zero (in-flight reservations would be invisible and leaks
   would resume immediately, re-dirtying the counters).
2. A fresh backup of `archive_db` (the script's `--apply` refuses a backup
   older than 1 hour):

   ```bash
   cd /var/www/Web-Downloader-Extension
   BACKUP_DIR=/home/siim/backups/mysql \
     scripts/prod/backup-mysql.sh --tag pre-repair --db archive_db
   # → note the printed dump path: $BACKUP_DIR/pre-deploy/archive_db_pre-repair_<ts>.sql.gz
   ```

### Dry run (default — report only, no writes)

```bash
cd /var/www/Web-Downloader-Extension/pagepocket
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T \
  archive-service python - < ../scripts/prod/repair-quota-drift.py
```

(`python - < script` pipes the script into the container's python — its
WORKDIR `/app` is where the service modules live. `--db-url` can override
the container's `DB_URL`, e.g. a `sqlite:///` file in tests.)

Prints every user whose counters differ from the expected values —
`expected_bytes = SUM(pages.size_bytes) + SUM(quota_reservations.bytes)`,
`expected_pages = pages archived in the current window
(`quota_reset_at` − 30 days) + pending reservations in that window` — with
meter vs expected and the delta for BOTH counters, plus drift totals.
Documented in the report itself: pages DELETED earlier in the current window
are not counted (the recount errs in the user's favour), and pending
`quota_reservations` rows (in-flight ingests) are part of the expected
values, not drift.

### Apply (guarded; explicit user approval required)

The literal invocation does NOT work: `archive-service` has no bind mount for
`/home/siim/backups/mysql` (its only mount is `/certs:ro`), so a HOST path as
`--backup-file` fails the < 1 h freshness gate, and `--snapshot` would land on
the container's ephemeral FS. The dump must be copied INTO the container first
(`docker cp` preserves mtime, so the freshness gate passes) and the snapshot
copied back OUT. Working procedure, as used for the 2026-12-21 repair (run
from `/var/www/Web-Downloader-Extension/pagepocket`):

```bash
# 1. backup on the host (runbook backup-mysql.sh section) → e.g.
#    /home/siim/backups/mysql/pre-deploy/archive_db_pre-repair_<ts>.sql.gz
# 2. copy the dump INTO the container (mtime is preserved → freshness gate passes):
docker cp /home/siim/backups/mysql/pre-deploy/archive_db_pre-repair_<ts>.sql.gz \
  pagepocket-archive-service-1:/tmp/
# 3. apply (snapshot inside the container):
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T \
  archive-service python - --apply \
  --backup-file /tmp/archive_db_pre-repair_<ts>.sql.gz \
  --snapshot /tmp/user_quotas_snapshot_<ts>.json \
  < ../scripts/prod/repair-quota-drift.py
# 4. copy the snapshot OUT (same chain, immediately after):
docker cp pagepocket-archive-service-1:/tmp/user_quotas_snapshot_<ts>.json \
  /home/siim/backups/mysql/quota-snapshot-<ts>.json
```

**The container-side copies are ephemeral** (they vanish when the container is
recreated) — the host copies under `/home/siim/backups/mysql/` are the
authoritative dump + snapshot; keep both.

- `--backup-file` must exist and be < 1 h old, else the script exits
  non-zero WITHOUT writing. Operator override: `--skip-backup-check` needs
  the SECOND flag `--yes` as explicit confirmation (no interactive prompt —
  the documented invocation pipes this very script into python's stdin, so
  there is no TTY to prompt on). Discouraged.
- BEFORE the first UPDATE the script writes a JSON snapshot of EVERY
  `user_quotas` row it is about to change (all columns) to `--snapshot`
  (stdout when the flag is omitted — the human summary then goes to stderr;
  prefer `--snapshot`).
- Per user, in its OWN transaction: `user_quotas … FOR UPDATE` → recompute
  the expected values under the lock → set both counters. Only LOWERS
  counters by default; under-counted rows are reported and left unchanged
  unless `--allow-increase` is given.
- Idempotent: a second `--apply` with no ingest activity in between reports
  zero drifting users and writes nothing.

### Verify

1. Re-run the dry run — expect `0 with drift` in the summary (only
   under-counted rows can remain without `--allow-increase`).
2. Spot-check one repaired user (meter − expected must equal the SUM of that
   user's pending reservation bytes — the in-flight part):

   ```sql
   -- docker compose -f docker-compose.yml -f docker-compose.prod.yml exec mysql mysql archive_db
   SELECT q.user_id, q.total_bytes AS meter,
          (SELECT COALESCE(SUM(p.size_bytes),0) FROM pages p WHERE p.user_id = q.user_id) AS stored,
          (SELECT COALESCE(SUM(r.bytes),0) FROM quota_reservations r WHERE r.user_id = q.user_id) AS pending
   FROM user_quotas q;
   ```

3. The admin dashboard's drift warning (§18) now shows pending reservation
   count/bytes next to it, so "meter > stored" reads as in-flight vs leaked.

### Rollback

- **Counters only** (usual case): restore the pre-change rows from the JSON
  snapshot — every record carries `user_id`, `pages_this_month`,
  `total_bytes`, `quota_reset_at`:

  ```sql
  UPDATE user_quotas SET pages_this_month = <snapshot>, total_bytes = <snapshot>,
         quota_reset_at = '<snapshot>' WHERE user_id = '<snapshot>';
  ```

  (one statement per snapshot row; rows NOT in the snapshot were not
  touched.)

- **Whole database**: restore `archive_db` from the `pre-repair` mysqldump
  (§3 step 10's restore-drill pattern — the dump carries no CREATE DATABASE,
  restore into an explicitly created scratch DB first and compare before
  pointing anything at it).

### Admin dashboard note (task 4.5)

`admin-service` now also SELECTs `archive_db.quota_reservations` (pending
reservation count/bytes per user). The least-privilege `pagepocket_admin`
user is granted EXACTLY the tables the service reads —
`archive_db.quota_reservations` is part of the canonical set in
`scripts/prod/lib-admin-grants.sh` (the single source of truth since
harden-admin-grants, §19a; it was originally added to the per-script lists,
which no longer exist). Re-run `create-admin-db-user.sh` as part of this
deploy, then `verify-admin-grants.sh` + `smoke-admin.sh`, otherwise the
admin users/detail endpoints fail at the database.

## Memory limits & host swap (7A.5/7A.7, D11)

Every prod container now carries `deploy.resources.limits.memory`: server
`db` **1g** (its InnoDB buffer pool is pinned at 256M BELOW the limit —
raise both together or mysqld gets OOM-killed inside its own limit), server
`app` **2g**, and the pagepocket stack from **256M** (redis) through
512M (services/gateway/archive-maintenance), 1G (archive-service) and 2G
(mysql). CI enforces it (7A.6): the `compose-render`
job (`.github/scripts/check_compose_render.py`) renders both prod compose
configs and FAILS if any service lacks a memory limit (and if
`${MYSQL_ROOT_PASSWORD:?}` lost its required-var guard).

Host swap — RESOLVED (user decision 2026-12-07): a 2–4 GB swapfile WILL be
added as the OOM safety net. **(user, sudo — pending execution):**

```bash
# 4 GB example (2 GB fine if disk is tight):
sudo fallocate -l 4G /swapfile      # or: sudo dd if=/dev/zero of=/swapfile bs=1M count=4096
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
free -h && swapon --show            # verify it is active
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
echo 'vm.swappiness=10' | sudo tee /etc/sysctl.d/99-vm-swappiness.conf
sudo sysctl --system                # apply; verify: sysctl vm.swappiness -> 10
```

Record the executed commands + `swapon --show` output in the deploy log.

## 9. Certificates (spike finding b — read before touching certs)

- **Host PKI is authoritative.** Live certs (repo `pagepocket/certs/` is a
  STALE copy) expire **Jun 7 2036**; two different CAs exist between the
  repo set and the host set — never "sync" the repo set to prod.
- The only cert on a sub-year horizon on the host: `extension-client.pem`
  (May 2027) — legacy naming; the monolith actually mounts
  `extension-server-key.pem`/`extension-server.pem`.
- **SUPERSEDED (7A.1/D10): the old advice "chmod 0644 the `*.pem` so
  rootless uid 999 can read them" is RETIRED — it was the ROOT CAUSE of the
  world-readable private keys.** The host now runs the group scheme of
  §9's "Key-permission hardening" below: keys `0640
root:pagepocket-certs`, certs `0644`, dir `0750`, containers get
  `group_add: ["10002"]`, and `ca-key.pem` no longer lives in any
  container-mounted directory at all.
- `make certs` (7.3-fixed) generates the canonical `extension-server-*`
  names **for local dev only**. Regenerated local certs must NEVER be copied
  to prod — that would break every service's mTLS identity at once. Real
  rotation (7.4, only if ever needed before 2036) happens ON the host, in a
  coordinated sequence: CA → service certs → api-gateway → monolith client
  cert, recreating the stack once. Rotation reads the CA key from
  `/root/pagepocket-ca/ca-key.pem` (`PAGEPOCKET_CA_KEY` env override) and
  fails loudly if it is absent.

### Key-permission hardening (7A.1/7A.1a, D10) — supersedes the chmod 0644 guidance

End state on the host, applied by `scripts/prod/fix-cert-perms.sh`:

    pagepocket/certs/                 -> 0750  root:pagepocket-certs
    pagepocket/certs/*-key.pem        -> 0640  root:pagepocket-certs
    pagepocket/certs/*.pem (non-key)  -> 0644  root:pagepocket-certs
    ca-key.pem                        -> MOVED to /root/pagepocket-ca/ca-key.pem
                                         0600 root:root (dir 0700 root:root)

- Group `pagepocket-certs`, FIXED GID **10002** — the prod compose files
  pin `group_add: ["10002"]` on every service mounting `certs/` (the
  pagepocket mTLS services + archive-maintenance in
  `pagepocket/docker-compose.prod.yml`, and the monolith `app` in
  `server/docker-compose.pagepocket.yml` — the cloud overlay; the standalone
  base has no cert mount and therefore no group). The `0750` DIRECTORY is
  the actual access
  gate (group traverse); the `0644` certs are world-readable by design —
  the group ownership on them is for uniformity, not access.
- `ca-key.pem` leaves every container-mounted path (spec hard requirement).
  Preferred long-term: offline encrypted backup; accepted now:
  `/root/pagepocket-ca/` at `0600 root:root`.
- Procedure — the script and the compose `group_add` MUST land TOGETHER,
  followed by a container recreate (applying the script alone locks every
  mTLS container out of its identity):
  ```bash
  sudo scripts/prod/fix-cert-perms.sh            # 1. DRY-RUN (default) — review the plan
  # 2. confirm group_add: ["10002"] in pagepocket/docker-compose.prod.yml AND
  #    server/docker-compose.yml (already in-repo — verify on the HOST checkout)
  sudo scripts/prod/fix-cert-perms.sh --apply    # 3. apply (needs root)
  cd /var/www/Web-Downloader-Extension/pagepocket
  docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --force-recreate
  cd ../server && docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml up -d --force-recreate app   # 4. recreate monolith too (COMPOSE_FILE in server/.env makes plain `docker compose up -d --force-recreate app` equivalent)
  # 5. verify: stat -c '%a %U:%G %n' ../pagepocket/certs ../pagepocket/certs/*-key.pem
  #    sudo ls -la /root/pagepocket-ca/
  #    then gateway<->service mTLS + backend health gate + monolith client
  #    cert round-trip (7A.4)
  ```
- Rotation failure mode: if `pagepocket/generate-certs.sh` ever errors
  "CA key not found", the key was relocated, not lost — restore it to
  `/root/pagepocket-ca/ca-key.pem` (`0600`) or point `PAGEPOCKET_CA_KEY` at
  the offline copy.
- Coordination: `server-runtime-reliability` depends on this host-side fix
  (its containers read the same certs via the same group) — apply the host
  script and the compose recreates in one window, never one without the
  other.

## 10. Rollback notes

- **Backend services (code):** prefer the scripted path —
  `scripts/prod/rollback-backend.sh` (`BACKUP_DIR` defaults to
  `$HOME/backups/mysql`; `--dry-run` prints the full plan first). Target:
  `.deploy/last-good-sha` when it differs from HEAD (the deploy at HEAD never
  passed its gate), else `.deploy/previous-good-sha` (HEAD passed the gate but
  is bad — rolls back ONE release); `--to <sha>` overrides. It takes the shared
  deploy lock, refuses a dirty host tree, and FAILS CLOSED on the DB half: the
  dump tag defaults to the deploy being undone
  (`pre-deploy-$(git rev-parse --short=12 HEAD)`); when
  `$BACKUP_DIR/pre-deploy/*_<that tag>_<ts>.sql.gz` dumps exist it prints the
  exact per-DB restore command and exits 1 until re-run with
  `--i-restored-the-dumps`. No dump for that tag = code-only with a warning
  (dumps of other tags are never suggested without an explicit `--tag`).
  Confirmed, it resets to the target, rebuilds + recreates the five services
  and `archive-maintenance`, restarts the gateway and polls
  `GET /api/v1/health` 30×2s, then records the target as last-good-sha. It
  never touches the frontend, the monolith, or alembic. Manual equivalent:
  `git reset --hard <previous-commit>` on the host, then re-run the deploy
  sequence. If only the gateway is unhealthy: `docker compose ... up -d
--no-deps --force-recreate api-gateway` after reverting the offending commit.
- **Monolith:** `scripts/prod/monolith-release.sh prepare` tags the running
  image `server-app:rollback-<PREV_SHA12>` before any rebuild (manual
  equivalent: `docker tag "$(docker inspect -f '{{.Image}}' server-app-1)"
server-app:rollback-<PREV_SHA12>`). Roll back with
  `scripts/prod/monolith-release.sh rollback <PREV_SHA12>` (retags to
  `server-app:latest`, `up -d --no-build --force-recreate app`). Code only —
  migrations 009/010 are IRREVERSIBLE: restore the step-2 dump if they ran.
- **Alembic / schema:** deploys only ever run `upgrade head`; a rollback
  that needs a downgrade must be deliberate (`alembic downgrade -1` per
  service) — never automatic, and `IRREVERSIBLE:`-marked migrations must
  NOT be downgraded at all (§Expand/contract migration rules). Restore the
  schema from the pre-deploy dumps instead — DB restore is always
  operator-confirmed and destructive: run the exact per-DB restore commands
  `rollback-backend.sh` prints, verify the restore like `restore-drill.sh`
  does, and only then re-run the script with `--i-restored-the-dumps`.
  A code-only rollback (no restore) is safe ONLY when release N's
  migrations were backward-compatible (expand/contract held — release N-1
  code runs against schema N).
- **Frontend:** releases live at `pagepocket/frontend-releases/<sha>`
  (FULL tree incl. `node_modules` + `.next`); `pagepocket/frontend-current`
  is a symlink to the live one. Rollback = re-point the symlink to the
  previous release and restart:
  ```bash
  cd /var/www/Web-Downloader-Extension/pagepocket
  ln -sfn frontend-releases/<previous-sha> frontend-current.tmp && mv -T frontend-current.tmp frontend-current
  sudo systemctl restart pagepocket-frontend && systemctl is-active pagepocket-frontend
  # then re-run the three probes (§4a) — deploy.yml re-runs them after its
  # automatic rollback and fails the job if they still fail
  ```
  The whole release dir moves as ONE unit — `node_modules` rolls back WITH
  the build output (the old caveat that node_modules was not restored is
  obsolete). `deploy-frontend` does this automatically when the
  post-restart three-probe health gate fails (re-point to the previous
  target, restart, re-probe, report both results; releases are pruned to
  the newest 3). The frontend binds to **127.0.0.1 only** (nginx is the
  sole public entry).
- **Redis password:** `pagepocket/.env.bak-<ts>` + re-run
  `roll-redis-password.sh --password "<old>"`.
- **MySQL credentials:** `server/.env.bak-<ts>` / `pagepocket/.env.bak-<ts>`
  - ALTER USER back + recreate (see the summary output of
    `rotate-credentials.sh`).
- **DB users (D12/2.16):** `pagepocket/.env.bak-<ts>` holds the pre-run
  `DB_PASSWORD_*`; restore it, re-run `rotate-db-users.sh --yes` (re-grants
  - rotates back to those values), and the services come up as before.
- **Monolith compose split (server-runtime-reliability D4):** reverting to
  the old single `server/docker-compose.yml` (a pre-split commit) REQUIRES
  removing the `COMPOSE_FILE=docker-compose.yml:docker-compose.pagepocket.yml`
  line from `server/.env` in the same step — otherwise every compose command
  tries to render an overlay file that no longer exists (or, on the old
  single file, composes nothing useful). After removing the line, bare
  `docker compose …` renders the old single file exactly as before. No other
  state changes: images are content-addressed, the `server_mysql_data`
  volume and `server_default` network survive the revert untouched.
- **mTLS key/cert permissions (7A.1/D10):** the old guidance here — make
  the mounted `pagepocket/certs/*.pem` group/other-readable (`chmod 0644`)
  for the rootless uid 999 — is SUPERSEDED and RETIRED: it was the root
  cause of the world-readable private keys. The fix is the group scheme
  (§9, "Key-permission hardening"): keys `0640 root:pagepocket-certs`,
  certs `0644`, dir `0750`, every certs-mounting container
  `group_add: ["10002"]`, applied via `scripts/prod/fix-cert-perms.sh`
  (dry-run → `--apply`) TOGETHER with the compose change + container
  recreate. If a recreated service still cannot read its mTLS material,
  check the supplemental group landed in the container
  (`docker exec <svc> id` must list gid 10002) before touching any file
  mode. Rolling back to root containers = rebuild from a pre-4.9 commit.

## Expand/contract migration rules (5.4, D3)

deploy-backend runs `alembic upgrade head` BEFORE the new containers start
serving — and a rollback runs release N-1 CODE afterwards — so schema N
must work with BOTH release N-1 and release N code:

- A migration in release N MUST keep release N-1 working: add nullable
  columns / new tables FIRST; drop, rename or tighten (`NOT NULL`, narrowed
  types, bulk NULL-outs) only in a LATER release, once N-1 code is gone.
- A migration that cannot comply (data-destructive — e.g. NULLing the only
  copy of a value, deleting duplicate rows) MUST carry an
  `IRREVERSIBLE: <reason>` marker in its module docstring. Such a migration
  REQUIRES the pre-migration backup — deploy-backend takes one
  automatically for every DB where `alembic current != heads`
  (`backup-mysql.sh --tag pre-deploy-<sha12>`, aborting the deploy on
  failure) — and a release-checklist sign-off (§Monolith release step 5
  records row counts; the deploy log records the migration for pagepocket
  services).
- CI enforces the marker: `.github/scripts/lint_workflows.py` (CI job
  `workflow-lint`) diffs migration files CHANGED relative to the base ref
  (`**/alembic/versions/*.py`, incl. `server/app/db/migrations/versions/`)
  and FAILS when `op.drop_column`, `op.drop_table`,
  `op.alter_column(..., nullable=False)` or a bulk NULL-out
  (`op.update(...).values(... None)` / `SET col = NULL`) appears without
  the `IRREVERSIBLE:` substring in the docstring.
- NEVER `alembic downgrade` an `IRREVERSIBLE:`-marked migration (§10): the
  downgrade of e.g. monolith 009 mints random placeholder keys and breaks
  every registered client — restore the pre-deploy dump instead.

## Monolith release

The monolith (`server/`, `server.pagepocket.app`) is NEVER deployed by CI:
`server/**` only triggers a `::warning::monolith changed — manual release
required (scripts/prod/README.md §Monolith release)` (deploy.yml job
`notify-monolith`). Releases are deliberate, operator-run, in this exact
order; every evidence item goes into the deploy log (§13-style entry).

1. **Record `PREV_SHA`**: `git rev-parse HEAD` on the host BEFORE any
   change (plus the origin tip being released). This is the monolith's
   rollback target — `.deploy/last-good-sha` does NOT cover the monolith
   (it tracks the pagepocket services only). **Also tag the CURRENT image
   BEFORE rebuilding**: `docker tag "$(docker inspect -f '{{.Image}}'
server-app-1)" server-app:rollback-<PREV_SHA12>`.
   `scripts/prod/monolith-release.sh prepare` does steps 1-2 plus this tag
   under the shared deploy lock (`$HOME/.deploy/lock`); run the remaining
   steps while holding no other deploy. Roll back with
   `monolith-release.sh rollback <PREV_SHA12>` (§10).
2. **Pre-migration backup** (monolith DB only):
   `BACKUP_DIR=/home/siim/backups/mysql scripts/prod/backup-mysql.sh --tag
pre-deploy-<sha12> --db website_downloader` (container `server-db-1`).
   Record the exact dump path from the log
   (`$BACKUP_DIR/pre-deploy/website_downloader_pre-deploy-<sha12>_<ts>.sql.gz`).
   A non-zero exit = STOP, no release.
3. **(user/sudo — ONE-TIME until ownership drifts; the `deploy-pipeline-hardening`
   MONOLITH RELEASE CHECKLIST owns these steps — its repo section is the
   authoritative procedure, this is the runbook mirror)**
   `sudo chown -R 10001:10001 server/storage` — the host dir is currently
   `root:root 0755` while the new image runs uid 10001
   (`server/Dockerfile`), which cannot write a root-owned bind mount.
   Verify: `stat -c '%U:%G %a' server/storage` → `10001:10001`.
   Also make the monolith's client key readable by uid 10001: after
   `fix-cert-perms.sh` the keys are `0640 root:pagepocket-certs`, so the
   container MUST carry the supplemental group —
   `server/docker-compose.pagepocket.yml` (the cloud overlay; the standalone
   base has no cert mount) `app` ALREADY has `group_add: ["10002"]`
   (verified in-repo); the actual requirement is therefore that the §9
   cert hardening was applied on the host AND the app container is
   recreated after it (step 6 does that). The app enforces this at BOOT
   since server-runtime-reliability D1: a startup preflight fails fast with
   the path, uid, owner/mode and a pointer to THIS checklist — an app that
   crash-loops at startup with that message means step 3 (or the key
   readability half of it) was skipped, not a code bug.
   Spot-check in step 7:
   `docker exec server-app-1 id` must include group `10002` and
   `docker exec server-app-1 ls -l /app/certs/extension-server-key.pem`
   must succeed.
4. `docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml build app`
   (with the REQUIRED `COMPOSE_FILE` line in `server/.env`, §2, plain
   `docker compose build app` resolves identically)
5. `docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml run --rm app alembic upgrade head`
   — **this release carries `009_client_api_key_hash_only` (IRREVERSIBLE:
   plaintext API keys are NULLed; a downgrade mints random placeholder
   keys and breaks every registered client) and
   `010_html_chunks_page_scroll_unique` (dedup DELETES legacy duplicate
   html_chunks rows before the unique index). RECORD row counts before and
   after**:
   `docker exec server-db-1 sh -c 'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" website_downloader -N -e "SELECT COUNT(*) FROM clients; SELECT COUNT(*) FROM html_chunks;"'`
   — both numbers go into the log. The step-2 dump is the only way back.
6. `docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml up -d`
   (recreates `app` with the current compose: uid 10001, the overlay's
   `group_add` + narrowed cert mounts, confinement network, limits).
   **Sanity-check the overlay is actually applied** (this is what
   `COMPOSE_FILE` in server/.env guarantees for bare commands): the rendered
   config must contain `pagepocket-monolith` and `ARCHIVE_SERVICE_ADDR` —
   `docker compose config | grep -E 'pagepocket-monolith|ARCHIVE_SERVICE_ADDR'`.
   Without the overlay the monolith boots healthy but with cloud features
   SILENTLY disabled (standalone base) — health alone will not catch it.
7. **Health + round-trip:** `curl -s https://server.pagepocket.app/api/v1/health`
   → `{"status":"ok"}`; `/docs` and `/openapi.json` → 404 (docs are off by
   default); `curl -s -H "X-API-Key: $SERVER_API_KEY" .../api/v1/health/details`
   shows `"mysql":"ok"`; then ONE register →
   authenticated-write round-trip with a scratch client (register → create
   session → one chunk upload), then delete the probe rows (zero residue,
   §13 style). Re-run the §7 confinement checks after a recreate
   (archive/auth OK; search/library/share blocked).
8. **Deploy-log entry:** SHAs (PREV_SHA → released SHA), backup path, row
   counts before/after, who ran the checks.

CI aid: any push touching `server/**` makes the deploy workflow emit the
warning above — treat it as a release OBLIGATION, not noise (it exists
because a server-only push deploys NOTHING: deploy-backend's path filter
excludes `server/**`, so the host checkout also needs `git fetch` +
`git reset --hard origin/pagepocket` before step 4 — the §13 stale-tree
lesson).

## Host apply steps for this release

Run in this order as a sudo-capable operator after the branch is deployed
(`git -C /var/www/Web-Downloader-Extension log -1` shows the release commit).
Each step: command, verification, revert. Stop at the first failed verification.

**Status 2026-12-08: steps 0-8 APPLIED on the host.** Still open: (1) the
optional ufw Cloudflare-only script (`cloudflare-ufw.sh`), run by the operator
from a SECOND SSH session; (2) `certbot --expand` so the cert covers
`app.pagepocket.app` (it covers only `pagepocket.app` today) — required before
switching Cloudflare to Full (strict). Host frontend unit `ExecStart` is
`/home/siim/.nvm/versions/node/v24.15.0/bin/node node_modules/next/dist/bin/next start -H 127.0.0.1 -p 3000`;
the repo unit now matches. A node upgrade changes that path: edit the unit in
the repo and on the host together.

1. **Root-owned scripts + units** (replaces root units that exec the checkout)
   - `cd /var/www/Web-Downloader-Extension && sudo scripts/prod/install-root-scripts.sh`
   - Alternative when the checkout is not readable by root's sudo context: copy the needed `scripts/prod` files to a staging dir (e.g. `~/host-apply-<ts>/`) and run `install-root-scripts.sh` from there; it can run from a staging dir.
   - Verify: `ls -l /usr/local/sbin/pagepocket-frontend-health /usr/local/sbin/update-cloudflare-ips`
     (both `root root -rwxr-xr-x`); `sudo visudo -cf /etc/sudoers.d/pagepocket-frontend`
     (file must exist; create per the health unit header if not);
     `sudo systemctl start pagepocket-frontend-health.service && sudo journalctl -t pagepocket-frontend-health -n 3`
     (expect `OK: all 3 probes`); `systemctl show -p User pagepocket-frontend-health.service` -> `User=siim`.
   - Revert: `sudo git -C /var/www/Web-Downloader-Extension show <old-sha>:scripts/prod/systemd/pagepocket-frontend-health.service | sudo tee /etc/systemd/system/pagepocket-frontend-health.service` (same for cloudflare unit), `sudo systemctl daemon-reload`.
2. **Frontend unit: loopback bind (`-H 127.0.0.1`)** — keep the node path already on the host
   - `sudo cp /etc/systemd/system/pagepocket-frontend.service /root/pagepocket-frontend.service.bak`
   - Edit the installed unit: append ` -H 127.0.0.1 -p 3000` to the `ExecStart=` line (leave the host's real node path), then
     `sudo systemctl daemon-reload && sudo systemctl restart pagepocket-frontend`
   - Verify: `ss -ltnp | grep :3000` shows `127.0.0.1:3000` only (not `*:3000`/`0.0.0.0`);
     `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/` -> 2xx/3xx; `systemctl is-active pagepocket-frontend`.
   - Revert: `sudo cp /root/pagepocket-frontend.service.bak /etc/systemd/system/pagepocket-frontend.service && sudo systemctl daemon-reload && sudo systemctl restart pagepocket-frontend`.
3. **Disable the leftover user unit** (2026-12-07 cutover record; a second supervisor fights the system unit for :3000)
   - As siim: `systemctl --user disable --now pagepocket-frontend.service; systemctl --user is-enabled pagepocket-frontend.service` (expect `disabled`/not found); optionally `mv ~/.config/systemd/user/pagepocket-frontend.service ~/pagepocket-frontend.user-unit.bak && systemctl --user daemon-reload`.
   - Verify: `systemctl is-active pagepocket-frontend` still `active`; `pgrep -af next-server` shows exactly one tree; `ss -ltnp | grep :3000` one listener.
   - Revert: move the unit back, `systemctl --user daemon-reload` (do NOT enable it while the system unit runs).
4. **nginx lockdown with the Cloudflare geo gate** (design in §1b / `scripts/prod/nginx/README.md`)
   - `sudo tar -czf ~/nginx-backup-$(date +%F).tgz /etc/nginx` then `sudo /usr/local/sbin/update-cloudflare-ips` (dry-run, review) and `sudo /usr/local/sbin/update-cloudflare-ips --apply`.
     Installs `/etc/nginx/conf.d/cloudflare-geo.conf` + `/etc/nginx/snippets/cloudflare-{gate,realip}.conf`; harmless until included. Confirm `nginx -V 2>&1 | grep -c realip_module` is 1.
   - **Prerequisite (4a): give `app.pagepocket.app` an explicit server block BEFORE any 444 default server.** Host facts: sites are `/etc/nginx/sites-enabled/{default,pagepocket.app,server.pagepocket.app}`; certs come from certbot under `/etc/letsencrypt/live/`; the `default` site listens on port 80 ONLY. There is NO `app.pagepocket.app` block today: that hostname works only by falling through to the first 443 server (the `pagepocket.app` block). Enabling a 443 `default_server` returning 444 would break it. Fix first: add `app.pagepocket.app` to the `pagepocket.app` block's `server_name` (check the cert SANs cover it: `sudo openssl x509 -noout -ext subjectAltName -in /etc/letsencrypt/live/pagepocket.app/fullchain.pem`; else `sudo certbot certonly --expand`), or add a dedicated block per `scripts/prod/nginx/site-example.conf`. `sudo nginx -t && sudo systemctl reload nginx`; verify `curl -sI --resolve app.pagepocket.app:443:127.0.0.1 https://app.pagepocket.app/` still answers (no 444) and `sudo nginx -T | grep -n 'server_name'` lists the name.
   - **Start on the `pagepocket.app` block** (it also serves `app.pagepocket.app`): include `snippets/cloudflare-realip.conf`, then `snippets/cloudflare-gate.conf`, then `snippets/header-overwrites.conf` (copy the file to `/etc/nginx/snippets/` first) per `site-example.conf`. Remove any `cloudflare-allow.conf` include (allow/deny + realip blocks everyone). `sudo nginx -t && sudo systemctl reload nginx`.
   - Verify (§1b probes): the site works through Cloudflare on `pagepocket.app` AND `app.pagepocket.app`; `curl -sk --resolve app.pagepocket.app:443:<origin-ip> https://app.pagepocket.app/` is refused/empty reply (444); spoof `-H 'CF-Connecting-IP: 1.2.3.4' -H 'X-Forwarded-For: 9.9.9.9'` directly is also refused. Record in the §1b probe log. Then `server.pagepocket.app` (and a dedicated `app.` block if you added one), and LAST the default servers (`default-server.conf`; the host's current default only covers :80, the 443 default is new).
   - Optional defence in depth: review then `sudo bash /usr/local/sbin/cloudflare-ufw.sh` with a second SSH session open.
   - Revert: remove the two include lines from the server block (or `sudo mv` the `.bak-<ts>` files back), `sudo nginx -t && sudo systemctl reload nginx`; ufw: `sudo ufw status numbered` then delete the `cloudflare-web`/`web-cf-only-catchall-deny` rules or `sudo ufw disable`.
5. **Weekly timers** (after step 4 is verified): `sudo systemctl enable --now pagepocket-frontend-health.timer cloudflare-ips-update.timer`; verify `systemctl list-timers 'cloudflare-ips-update*' 'pagepocket-frontend-health*'`; revert `sudo systemctl disable --now <timer>`.
6. **Secret env files 0600**: `chmod 600 /var/www/Web-Downloader-Extension/pagepocket/.env /var/www/Web-Downloader-Extension/server/.env /var/www/Web-Downloader-Extension/pagepocket/frontend-shared/.env.production.local` (owner siim, no sudo needed; use sudo if owned by root).
   - Verify: `stat -c '%a %U %n' <those files>` -> `600 siim`; `docker compose ps` unchanged (compose reads env as siim); frontend still starts on next restart.
   - Revert: `chmod 640 <file>` (previous mode was recorded by the `stat` before the change — take it first).
7. **Certs permission check** (read-only unless it reports drift): `sudo scripts/prod/fix-cert-perms.sh` (dry-run; expect "nothing to change" — see §9), `stat -c '%a %U:%G %n' /var/www/Web-Downloader-Extension/pagepocket/certs/*`: keys `640 root:pagepocket-certs`, certs `644`, `ca-key.pem` NOT in that directory. Only if drift: apply per §9 together with the compose `group_add` recreate. Revert: per §9.

## 11. Ops actions requiring user confirmation (from the spike — checklist)

- [ ] Close 33060 / 8000 / 8090 to the internet (lands via 5.11 compose
      changes on the first deploy) **and** rotate the monolith MySQL root
      credential (5.12) — highest-priority pair
- [ ] Rotate pagepocket `MYSQL_ROOT_PASSWORD` off the committed default (5.12)
- [ ] Set a Redis password (5.10/5.13) — coordinated env change + restart
- [ ] Install the nightly backup cron (5.4) and pick the off-host target
      (R2 / B2 / remote ssh — see §3 step 7)
- [ ] Execute one restore drill into a scratch DB and record it in §3
      (post-D13/4.1 the drill also proves the canary: marker row present in
      the scratch DB and ABSENT from the source DB — record that line too)
- [ ] Rotate the per-service DB users + cut services over to scoped
      credentials (§6 / D12/2.16) — run BEFORE the first deploy carrying
      the new prod overlay (its render hard-fails without `DB_PASSWORD_*`)
- [ ] Arm share-service `ENVIRONMENT=production` + public `BASE_URL`
      (lands via the overlay; verify a short link uses the public host)
- [ ] Apply the monolith network confinement + run the reachability
      verification (§7 / D12/2.17)
- [ ] Roll out the narrowed `TRUSTED_PROXIES` after verifying the host's
      real bridge gateway address (§5 / D3/1.9)
- [ ] Apply the cert/key permission hardening (7A.1/D10) — SUPERSEDES the
      retired `chmod 0644` advice: `sudo scripts/prod/fix-cert-perms.sh`
      (dry-run, review) → `--apply`, TOGETHER with the compose
      `group_add: ["10002"]` (already in `pagepocket/docker-compose.prod.yml`
      and, since the compose split, `server/docker-compose.pagepocket.yml` —
      the monolith's cert mounts live on that overlay now) + a container
      recreate, then verify per §9 "Key-permission hardening".
      Never run the script without the compose group + recreate landing in
      the same window.
- [ ] Cert expiry work is NOT needed (valid to 2036); the `make certs` rename
      (7.3) only affects local dev naming — no coordinated prod cert change
      required for this change
- [ ] First monolith redeploy (~4 months of accumulated commits) — schedule
      and smoke-test deliberately; nothing deploys it automatically
- [ ] Deploy-gate runs `git reset --hard origin/pagepocket` on the host —
      confirmed safe: only TRACKED changes are clobbered; the untracked
      host artifacts (`frontend-releases/`, `frontend-shared/`,
      `frontend-current`, old `frontend/.next.bak-*`, `next.log`) survive
      the reset
- [ ] Origin lockdown rollout (§1b, origin-access-control): run
      `update-cloudflare-ips.sh` (dry-run → `--apply`), stage the per-site
      includes (explicit `app.pagepocket.app` name first, then the
      `pagepocket.app` block, default servers LAST), run BOTH probes after each
      step and record them in the §1b probe log, then the ufw script,
      optional AOP (`optional` one day → `on`), and the weekly
      `cloudflare-ips-update.timer` install (task 2.5)

## 12. Script inventory (`scripts/prod/`)

| Script                                 | Purpose                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --- |
| `backup-mysql.sh`                      | nightly per-DB `--single-transaction` dumps (5 pagepocket DBs + monolith) → `BACKUP_DIR` (default `$HOME/backups/mysql` = prod `/home/siim/backups/mysql`, no sudo; dumps are written umask 077), log + freshness marker, 14-day pruning, optional rclone off-host copy. Dumps carry NO `CREATE DATABASE`/`USE` (D13/4.1) — restores must target an explicitly created scratch DB. **TAGGED mode (5.1/D3)**: `--tag <label> [--db NAME]... [--keep N] [--dry-run]` dumps to `$BACKUP_DIR/pre-deploy/<db>_<label>_<ts>.sql.gz` with COUNT-based retention (default keep 20 newest, `TAGGED_KEEP_COUNT`), rclone copy only if `BACKUP_RCLONE_REMOTE` is set, non-zero exit when a dump fails; tags must NOT contain `_` (filename `<db>_<tag>_<ts>` must stay parseable). Used by deploy-backend (`--tag pre-deploy-<sha12>`) and the §Monolith release checklist. Nightly mode unchanged                                                                                                                 |
| `frontend-health.sh`                   | three-probe frontend health check against `127.0.0.1:3000` (GET / → 2xx/3xx; GET /login → 200 + `>Sign in</a>` marker; GET /api/session → 200 JSON with an `authenticated` key); on any failure logs one `err` line (`logger -t pagepocket-frontend-health`) and restarts `pagepocket-frontend` ONCE, then exit 1. Run by the systemd timer every 2 min (§4a)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `monolith-health-check.sh`             | monolith health check: container guard (`docker inspect server-app-1` must be `running` — siim is in the docker group, no sudo/no sudoers rule) + `GET 127.0.0.1:8000/api/v1/health` → 200 `{"status":"ok"}` info/exit 0; 200 `degraded` WARN-ONLY/exit 0 (unit stays green); anything else one `err` line (`logger -t pagepocket-monolith-health`) + exit 1, NO restart (compose `restart:always` owns recovery — detection/alerting only). Run by the systemd timer every 2 min (§4b)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `rollback-backend.sh`                  | backend CODE rollback (§10): reads `.deploy/last-good-sha` (last health-gate-passed deploy), refuses a dirty host tree, fail-closed DB gate — prints the exact per-dump restore commands from `$BACKUP_DIR/pre-deploy/` and exits 1 without `--i-restored-the-dumps` — then reset → build → up → gateway restart → health poll 30×2s. Flags: `--tag`, `--dry-run`, `--i-restored-the-dumps`. Never touches frontend/monolith/alembic                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `fix-cert-perms.sh`                    | one-shot host cert/key hardening (7A.1/D10): group `pagepocket-certs` fixed GID 10002, keys `0640`, non-key certs `0644`, dir `0750`, `ca-key.pem` moved to `/root/pagepocket-ca/` `0600` (DRY-RUN by default; `--apply` needs root). MUST be applied together with the compose `group_add: ["10002"]` + container recreate (§9)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `systemd/pagepocket-frontend*`         | the supervised-frontend units (`pagepocket-frontend.service`, `-frontend-health.service`, `-frontend-health.timer`): User=siim, WorkingDirectory=`pagepocket/frontend-current`, absolute-node ExecStart, Restart=always, journald; 2-min three-probe health timer (§4a — install steps in the unit headers)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `install-root-scripts.sh`              | sudo-run: installs ROOT-OWNED copies `/usr/local/sbin/pagepocket-frontend-health` + `/usr/local/sbin/update-cloudflare-ips` + `/usr/local/sbin/pagepocket-monolith-health` and the health/cloudflare/monolith units (units no longer exec the siim-owned checkout); refuses uncommitted script changes; checks the sudoers rule (frontend only — the monolith unit needs none). Re-run after changing those scripts/units                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `monolith-release.sh`                  | `prepare` (PREV_SHA, `server-app:rollback-<sha12>` image tag, pre-migration dump) / `rollback <sha12>`; both under the shared `$HOME/.deploy/lock` (§Monolith release, §10)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `update-cloudflare-ips.sh`             | fetch + strict-CIDR-validate Cloudflare's published ranges → generate `cloudflare-geo.conf` (http{} geo map) / `cloudflare-gate.conf` / `cloudflare-realip.conf` / `cloudflare-ufw.sh`; synthetic `nginx -t` before anything; DRY-RUN default (diffs only), `--apply` = `.bak-<ts>` backup → prepare-then-rename install (`/etc/nginx/conf.d/` + `/etc/nginx/snippets/` + `/usr/local/sbin/`) → live `nginx -t` → reload ONLY on success; ANY failure restores backups, never reloads, non-zero exit (§1b)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `nginx/*`                              | copy-in reference snippets for the host's live nginx config (NOT deployed automatically): `header-overwrites.conf` (overwrite semantics, D2), `default-server.conf` (444 + `ssl_reject_handshake`), `authenticated-origin-pulls.conf` (optional AOP staging), `site-example.conf` (include order per site), `site-admin-example.conf` (admin.pagepocket.app 443 block: static UI + token-injected `/api/` proxy + basic auth, §18), `README.md` (§1b)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `systemd/cloudflare-ips-update.*`      | weekly Cloudflare-range refresh (Sun 04:20 + catch-up): runs the root-owned `/usr/local/sbin/update-cloudflare-ips --apply` as root (contract above makes it safe to automate); results via `logger -t cloudflare-ips-update`; install steps in the unit header (§1b, task 2.5)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `systemd/pagepocket-monolith-health.*` | 2-min detection-only monolith health timer (§4b — install steps in the unit headers): oneshot service `User=siim`, `NoNewPrivileges=yes`, ExecStarts the root-owned `/usr/local/sbin/pagepocket-monolith-health`; no restart action, no sudoers rule (§4b)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `restore-drill.sh`                     | restore a backup into `<db>_drill_<ts>` (explicitly CREATEd), verify row counts vs source, run the scratch-only canary (marker row asserted ABSENT from the source DB), drop scratch (dry-run by default)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `rotate-credentials.sh`                | generate + install MySQL credentials in host env files, ALTER USER in both containers, scoped recreates, health verification (dry-run by default). Monolith recreate is overlay-safe: runs `docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml` in server/ (equivalently guarded by the REQUIRED COMPOSE_FILE line in server/.env)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `rotate-db-users.sh`                   | create/rotate the per-service least-privilege users (`pagepocket_<svc>` → own schema only) + the admin dashboard user `pagepocket_admin` (the canonical 9-grant set from `lib-admin-grants.sh`, REVOKE-first, §18/§19a), write `DB_PASSWORD_*` into `pagepocket/.env`, cutover recreate + health verification (dry-run by default; D12/2.16)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `roll-redis-password.sh`               | set `REDIS_PASSWORD`, coordinated redis-first rolling restart, AUTH + health verification (dry-run by default)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `setup-admin-page.sh`                  | provision the admin dashboard vhost inputs (§18): generate-if-missing `ADMIN_API_TOKEN` + `DB_PASSWORD_ADMIN` in `pagepocket/.env` (0600, reuse-on-rerun — never rotated), stage the nginx token conf as a 0600 file, print the exact sudo bundle (rsync UI → `/var/www/admin.pagepocket.app/`, token conf install, INTERACTIVE htpasswd, port-80 edit, §15b cert expand, 443 site, reload, Cloudflare DNS). Runs as siim, never calls sudo (dry-run by default)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `create-admin-db-user.sh`              | admin DB user (§18/§18a/§19a): `pagepocket_admin`@`%` converged (REVOKE-first) onto the canonical 9-grant set from `lib-admin-grants.sh` — no list of its own; evidence via SHOW GRANTS + a live probe (SELECT-ok on every granted table + both mail tables, migration_tokens/pro_grant_tokens INSERT/UPDATE-ok rolled back, users UPDATE-denied); no container restarts. `[--dry-run\|--yes\|--print-grants]`, dry-run by default; ends with `NEXT: verify-admin-grants.sh && smoke-admin.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `lib-admin-grants.sh`                  | SOURCED, never run: the ONE canonical `pagepocket_admin` grant set (`ADMIN_SCHEMA_GRANTS` / `ADMIN_TABLE_GRANTS`) + `admin_grant_lines` (the only GRANT emitter; schema wildcard never backtick-quoted) + `admin_grants_summary`. A new admin table's privilege is added HERE and in the pinned set of `pagepocket/tests/test_admin_grant_scripts.py`, in the feature's own change (§19a)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `verify-admin-grants.sh`               | READ-ONLY live drift check (§19a): `SHOW GRANTS FOR 'pagepocket_admin'@'%'` (root creds via a 0600 defaults file inside the container) diffed per privilege per object against the lib; ignores the `USAGE ON *.*` baseline, masks `IDENTIFIED BY`, fails on unparseable lines. Exit 0 zero drift / 1 drift (MISSING/EXTRA table) / 2 user missing / 3 unparseable or query error. `--input FILE` parses saved output offline                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `smoke-admin.sh`                       | GET-only smoke of EVERY admin read surface (§19a): users (+quota fields), user detail (+`stats` quota fields), pages, emails, mail list, templates, template detail — never `GET /api/admin/mail/{id}` (marks mail read). Token `ADMIN_API_TOKEN` from `pagepocket/.env` (header file, never argv), target `ADMIN_SMOKE_URL`/`--url` (default `http://127.0.0.1:8091`; never `BASE_URL`). Exit 0 pass / 1 fail / 2 INCOMPLETE (zero users/templates → SKIP + WARNING) / 64 config; `--json`. A route rename must update it in the same change                                                                                                                                                                                                                                                                                                                                                                                                                                                           |     |
| `setup-mail-inbox.sh`                  | provision the admin mail inbox env keys (§19): generate-if-missing `MAIL_INGEST_TOKEN` in `pagepocket/.env` (0600, reuse-on-rerun — never rotated; values never printed, only masked lengths), WARN loudly if the owner-provided `SMTP_PASSWORD` is missing (never generated; outbound is backend → Cloudflare Email Service SMTP — no relay keys), print the post-steps checklist (create-mail-db.sh → Cloudflare worker deploy per `cloudflare/email-worker/README.md` → operator-ensure `SMTP_*`/`MAIL_FROM` + admin-service restart → sudo vhost edit for the ingest location → probes). Runs as siim, never calls sudo (dry-run by default)                                                                                                                                                                                                                                                                                                                                                        |
| `create-mail-db.sh`                    | one-time mail inbox schema (§19): `mail_db` (utf8mb4, init.sql-style) + `mail_db.emails` (§19 schema, `provider_message_id` UNIQUE dedupe key, template-send columns `user_id`/`template_id`/`template_name` with `idx_user`/`idx_template`) + `mail_db.email_templates` (reusable outbound templates; the "Google login switch" seed is INSERT IGNORE with a fixed id — re-runs never overwrite owner edits) + `pagepocket_admin` grant convergence onto the canonical 9-grant set from `lib-admin-grants.sh` (REVOKE ALL first; no DDL; no list of its own) — incl. SELECT,INSERT,UPDATE on `mail_db.*` plus DELETE on `email_templates` ONLY (template definitions are hard-deleted; sent rows keep their denormalized `template_name` — `emails` history is never deletable), `--print-grants` mode, evidence via SHOW GRANTS + rolled-back INSERT/UPDATE/SELECT probe (zero residue) + rolled-back templates INSERT+DELETE probe + DELETE-denied probe; no container restarts (dry-run by default) |
| `archive-maintenance/loop.py`          | the 5.9 sidecar loop (RetryPendingIndexing / SweepOrphanR2Objects over mTLS)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `repair-quota-drift.py`                | one-off quota meter drift repair (fix-quota-meter-drift D10, §8b): dry-run by default (report per drifting user, no writes), refuses without the `quota_reservations` ledger; `--apply` needs a fresh `--backup-file` (< 1 h) + writes a JSON snapshot of every changed `user_quotas` row first, then lowers counters per user under `FOR UPDATE` (raise only with `--allow-increase`; `--skip-backup-check` needs `--yes`); runs INSIDE the archive-service container via `python - < script`. **Production apply requires explicit user approval**                                                                                                                                                                                                                                                                                                                                                                                                                                                    |

## 13. close-cloud-lifecycle-gaps deploy record (2026-10-16)

Shipped: `DELETE /api/v1/cloud/link` (idempotent unbind), opt-in federated
delete (`DELETE /api/v1/sessions/{id}?delete_cloud=true`, binding-gated,
locally authoritative), `CLOUD_MAX_ASSETS` (default 200) stat-only push
pre-flight, gateway trusted-proxy drift alarm + `health.trusted_proxies`.
Final SHA `5d373f2` (local `main` == `pagepocket` == host checkout).

Deploy mechanics learned (add to the §4 path-filter notes):

- **`server/**`is NOT in the deploy-backend path filter (by design — the
monolith is manual-only).** A server-only push therefore deploys NOTHING
and leaves the host checkout behind. For a monolith fix: fetch +`git
  reset --hard origin/pagepocket` on the host by hand, then rebuild
  (§3 step 3b). Learned the hard way: rebuilt from a stale tree and the
  422→401 header fix wasn't in the image.
- Backend deploy marker comment used again in `pagepocket/docker-compose.yml`
  (third time) to make an otherwise non-backend push deploy the gateway.

Verification evidence (all 2026-10-16, all green):

- **Gateway:** health now reports `"trusted_proxies":"ok"` (field shipped
  with this change; covered-config case silent). Compose recreate came from
  the gated deploy run 38938768180 (`deploy-backend: success` on `999ab55`,
  then monolith rebuilt manually at `5d373f2`).
- **Unbind (wire):** scratch client → `curl -X DELETE .../cloud/link` →
  `{"bound":false,"api_version":"v1"}`, repeated → identical (idempotent).
  Missing/unknown key → **401** (a required-`Header(...)` previously let
  FastAPI answer 422 before the dependency's 401 — fixed in
  `get_current_client`; HTTP-layer regression tests pin it).
- **Federated delete (wire):** `?delete_cloud=true` on a non-cloud session →
  `{"deleted":true,"cloud":{"deleted":false,"reason":"not_cloud"},...}`;
  default delete → `reason:"not_requested"`.
- **Asset cap (live, no RPC):** in-container `push_to_archive` with 201
  assets → `error: session exceeds cloud asset limit: 201 assets (max 200)`,
  `page_id: None`, and **zero** ingest lines in archive-service logs during
  the window — pre-flight rejects before any gRPC traffic (no retry burn).
- **Drift alarm (scratch run, incident shape):** `TRUSTED_PROXIES=172.18.0.1`
  - gateway recreate → health `"trusted_proxies":"drift"` (gateway still
    boots/serves) and one structured ERROR per worker: `TRUSTED_PROXIES drift:
derived default-route gateway 172.19.0.1 matches none of the configured
entries ['172.18.0.1'] — XFF is distrusted...Remediation: docker network
inspect pagepocket_default ...`. Restored
    `172.19.0.1,172.18.0.1,172.17.0.1` → health `"ok"`.
- **Bucketing re-verified after restore (§5):** 21 register calls with the
  same XFF → 20×400 then **429** (shared bucket trips at the limit); a
  distinct XFF immediately after → not-429 (isolated bucket).

Still operator-side (needs a PagePocket-bound client, i.e. the extension
smoke): real bind → cloud push → checkbox delete removes the PP page
(7.3), the bound→unbind transition on PP logout (7.2's second half), and a
real >200-asset page end-to-end (7.4's wire path is proven above).

## 14. fix-archived-page-pipeline deploy verification checklist (pre-deploy probes)

Probes referenced by the deploy-gated tasks 6.1–6.6 of
`openspec/changes/fix-archived-page-pipeline/` (frontend fixes A+B ship via
`deploy-frontend`; monolith fix C is a manual rebuild — gotcha below).
Execute each at deploy time and record the evidence here, §13-style.

- [ ] **Fix A (opaque-origin viewer CORS):** re-open page
      `5ecce3ab-7b6c-4a8c-a467-6a06ff791f37` in the logged-in viewer at
      `app.pagepocket.app` → fonts, images, and styles render; NO CORS console
      errors. (The viewer iframes run on a sandboxed origin `null` by design —
      the BFF file proxies now echo the request Origin into ACAO; the gateway
      is untouched.)
- [ ] **Fix B (share-proxy allow-list):** mint a share link via the UI dialog →
      open `/s/{token}` → renders. Authenticated smoke:
      `curl -X POST https://app.pagepocket.app/api/pp/share` no longer returns
      400 `Proxied route not allowed` (bare family root `/api/v1/share` is now
      admitted).
- [ ] **Fix C (`resources_received` reconcile):** multipart resource upload to
      a scratch session → the `resources` row appears; after finalize
      `SELECT resources_received FROM sessions WHERE id='…';` equals the
      resources row count. Deficit probe (upload fewer than
      `resources_discovered`) greps `resources_received deficit at finalize`
      in server logs while finalize stays 202.
- [ ] **Monolith rebuild gotcha (repeated from §13):** `server/**` is in NO
      deploy path filter — on the host run `git fetch` +
      `git reset --hard origin/pagepocket` BEFORE rebuilding `server-app-1`
      (§3 step 3b); manual rebuild only.

### Deploy record — 2026-10-18 (SHA `4d4eb41`)

- CI `39142833995` green (`backend` job skipped in 0s — path filter, gateway
  untouched). Deploy `39142834030`: `deploy-frontend` ✓ 48s,
  `deploy-backend` skipped. Host tree pinned at `4d4eb41` by the deploy
  script's own SHA-gated `git reset`; `pagepocket/frontend/.next` rebuilt
  17:59 local, pm2 `next-server` on :3000 → 200. Rollback copy:
  `.next.bak-*` (hardlink).
- **Fix C verified in prod** (probe session `13fcfb51-7905-464e-9682-91722eff139b`,
  scratch client `probe-20261018-c`, deleted after the check):
  column `resources_received` = 0 mid-flight (per-upload writes stay gone),
  finalize → 202, exactly ONE warning line — `resources_received deficit at
finalize: session_id=… resources_discovered=3 resources_received=1 (2
discovered resource(s) never uploaded; finalize proceeds)` — column = 1 ==
  resources rows = 1 post-finalize, `/status` live-counts (received 1,
  discovered 3, status `ready`).
- Monolith rebuilt per §3 step 3b from the `4d4eb41` tree (`build app` +
  `alembic upgrade head` (no-op) + `up -d`), app healthy.
- Pending user-side: Fix A visual (page `5ecce3ab…` renders fully), Fix B
  (UI share dialog + `/s/{token}`), 6.6 extension rebuild+reload checks
  (kill-the-SW resume, hung-upload retry, failed-count banner).

### Deploy record — 2026-10-19 (fix E: signed asset tokens, `5a02a26`)

- Prod finding: stored archived HTML references assets via RELATIVE urls
  (`./styles/…`, inline CSS `mask: url("./images/…")`) with NO `<base>` tag;
  the browser resolves them against the iframe document URL. CORS-mode loads
  (`crossorigin` tags, webfonts) cannot send cookies by spec → the authed file
  route 401s them; the browser masks this as "No 'Access-Control-Allow-Origin'".
- Fix E shipped across `ba32a45` (gateway) + `5a02a26` (BFF base-href
  injection; body-URL rewriting replaced after the R2 finding). Lint fix
  `e648558`; deploy-frontend re-fired via `44e3bc6` (README env docs) after
  the services-only push skipped it.
- `ASSET_TOKEN_SECRET` provisioned 2026-10-19 on the host: gateway via
  `pagepocket/.env` (compose substitution), BFF via
  `pagepocket/frontend/.env.production.local`. Same 64-hex value both sides;
  NOT in the repo. TTL 604800s both sides.
- Deploy `39270583892` (backend ✓ 1m11s — gateway restarted with env) and
  `39273648344` (frontend ✓ 53s). Note: first attempt `ba32a45` was CI-blocked
  (3 ruff errors in the new tests) — gate worked as designed.
- Prod proof (gateway, credential-less): valid token → 200 (`text/html` 213 KB
  index, `image/svg+xml`, `text/css`); tampered / wrong-page / no-token → 401;
  Bearer requests unaffected. Token mint: `payload_b64url.mac_b64url`,
  HMAC-SHA256(ASSET_TOKEN_SECRET), bucket `e=(floor(now/TTL)+2)*TTL`.
- Residual (capture-time, NOT serving): page `17860421…` references
  `images/day-cloudy.svg` which was never uploaded (CSS-`mask` ref missed by
  the extension harvester; 64 images + 4 svg + 28 scripts + 11 styles ARE
  stored). Ingest-integrity gate / harvester improvement = follow-up change.

### Incident + config record — 2026-10-19 (cap raise + credential-drift recovery)

- Symptom: alkostar.hr download (280 assets) never appeared. Monolith log:
  `Cloud push rejected pre-flight: assets=280 limit=200` — 5 attempts, all
  rejected by the gateway `MAX_INGEST_ASSETS` cap (D2 default 200).
- Fix (user-approved): `MAX_INGEST_ASSETS=2000` in `pagepocket/.env` +
  `CLOUD_MAX_ASSETS=2000` in `server/.env` (pre-flight parity), containers
  recreated. Verified live in both containers.
- INCIDENT during recreation: `docker compose up -d` (base file only) resolved
  every service DB*URL to `root` + per-service `DB_PASSWORD*_`— a latent
drift:`DB*USER*_`were never in`.env`, and old containers predated the
  current env. auth/archive/library/search/share crashed on MySQL auth.
- Recovery: `scripts/prod/rotate-db-users.sh --yes` — provisioned the five
  `pagepocket_{auth,archive,library,search,share}` users (reusing the existing
  `DB_PASSWORD_*` values) and recreated services WITH the
  `docker-compose.prod.yml` overlay (which hardcodes the scoped users).
  Gateway health 200, zero unhealthy containers. Env backup:
  `pagepocket/.env.bak-20261019_171824`.
- LESSON: pagepocket stack mutations MUST use
  `-f docker-compose.yml -f docker-compose.prod.yml` (as the rotation script
  does). Plain `docker compose up` resolves dev-default DB users.
- Follow-ups (not yet built): extension-side early warning when a page
  exceeds the publish cap (fail before uploading N assets); monolith ingest
  batching for pages above the cap; harvester gap — CSS `mask: url(...)`
  references are not captured (day-cloudy.svg class of misses).

### Deploy record — 2026-10-19 (fix F: stylesheet/script href storage-path map, `96da85e`)

- Prod finding (alkostar.hr, page `054feafd…`): all 44 stylesheet hrefs 404 —
  stored HTML referenced `styles/<basename>.css` (legacy basename fallback,
  html_converter.py) while storage uses full path + `_hash8`
  (buildArchivePath). Root cause: assembler seeded the conversion map from
  the extension's IMAGE-ONLY filename map; CSS/JS never matched.
- Fix: zip_assembler seeds the map from `all_resources`
  (`original_url → local_path`), image map stays authoritative; collision
  dedup unchanged. 412 monolith tests incl. a red/green regression test that
  fails with the exact prod symptom when reverted.
- Deploy: monolith rebuilt on host from `96da85e` (runbook §3 step 3b:
  reset → build → alembic upgrade head → up -d). Health 200. CI run
  `39281563100` green before rebuild (was queued ~20 min on runner capacity).
- Existing pages keep their broken links (stored HTML is immutable);
  re-download produces correct refs. Nuxt-style pages were unaffected by
  luck (hashed basenames coincide with storage keys).

### Deploy record — 2026-10-20 (professional-marketing-site, `caae50f`)

- Marketing site rework shipped via CI-gated `deploy-frontend` (run `39468822896`:
  ci-gate 1m39s → deploy-frontend 1m9s). Frontend-only change; monolith/services untouched.
- Live checks: all 19 public routes 200 (incl. /privacy, /terms — previously 404);
  og:image 1200×630 PNG via hashed metadata route; JSON-LD on `/` = FAQPage +
  Organization + SoftwareApplication (2 offers, no aggregateRating); robots.txt
  disallows /app, /s/, /api/ + sitemap ref; sitemap lists all marketing/content routes;
  CSP on non-API paths gained script-src 'self' 'unsafe-inline' static.cloudflareinsights.com
  (beacon renders only when NEXT_PUBLIC_CF_BEACON_TOKEN is set — currently unset);
  share page /s/ 200 (flow untouched).
- Follow-ups in openspec/changes/professional-marketing-site/handoff.md: CF analytics
  token, Search Console + sitemap submit, Chrome Web Store listing rename (description
  text ready in description/en.md, 44 locales surgically fixed), nginx root-vs-app
  server_name decision.

### Deploy record — 2026-10-20 (add-page-export-zip, `69e69db`)

- Dashboard ZIP export shipped: streaming `ExportPage` RPC (archive-service),
  `GET /api/v1/archive/pages/{id}/zip` (gateway), Download button + `d` hotkey
  (viewer), card-menu entry (dashboard). No DB migrations; monolith (`server/`)
  untouched — last commit there is still `96da85e`, no rebuild needed.
- Deploys: backend rolled in run `39484333322` (deploy-backend ✓ 1m22s @
  `4a3bd74`); frontend rolled in run `39485941017` (deploy-frontend ✓ 1m09s @
  `69e69db`). Two deploy-infra fixes landed on the way:
  1. `docker-compose.it.yml` — s3mock bucket init now retries (compose
     `depends_on` started ≠ listening; flaked CI run `39480046424`).
  2. `deploy.yml` — `deploy-frontend` now `needs: deploy-backend` (allows
     skipped): both jobs `git reset --hard` the SAME host checkout and raced
     on `.git/index.lock` on the first-ever dual-path push (frontend job of
     `39484333322` failed; rerun also refused by the queue-race SHA guard, as
     designed).
- Prod verification: all 9 containers healthy, gateway health ok, external
  ports 33060/8000/8090 closed, unauth export probe → 401. End-to-end on prod
  (demo account): ingest → export (`200`, `application/zip`,
  `Content-Disposition: attachment; filename="Prod Smoke Page.zip"`, entries
  index.html + meta.json + assets/smoke.png, relative refs, 0 script tags) →
  delete → 200, re-fetch 404 (zero residue). Note: page ingest requires a
  Content-Length header and the BFF streams request bodies chunked — ingest
  via `/api/pp/*` is not possible; that is the extension/monolith path by
  design.

### Deploy record — 2026-10-22 (dashboard SSR resilience fix, `675d639`)

- Trigger: user-reported "Something went wrong" on `/app` (Server Components
  render error, digest-only in prod console), self-healing on reload.
- Root cause (verified from gateway logs): expired `pp_access` + valid
  `pp_refresh` (historical pre-migration names; now `__Host-pp_access` / `__Host-pp_refresh`) → middleware passes through by design → SSR `listPages` in
  `(app)/app/page.tsx` sent the stale bearer → gateway 401 → uncaught
  `AuthenticationError` → error boundary. Reload worked because client calls
  go through `/api/pp/[...path]`, which refreshes the cookie. It was the only
  unguarded SSR fetch in the `(app)` tree.
- Fix: `loadInitialPages()` try/catch → on any SSR fetch failure (401/network/
  5xx) log server-side and render `<Dashboard initialData={undefined}>`;
  client react-query fetches through the refreshing proxy. No login redirect
  on 401 (refresh may still be valid). 5 new tests, 189 pass; build/typecheck/
  lint green.
- Deploy: run `39749785347` — `deploy-frontend` ✓ (1m16s), `deploy-backend`
  skipped (frontend-only). Host tree pinned at `675d639`.
- Prod verification: marketing `/` → 200; `/app` unauth → 307 login redirect;
  regression case (garbage `pp_access` + `pp_refresh` present — previously the
  error boundary) → **200 with dashboard fallback, no error boundary**;
  demo-account real token → 200 hydrated dashboard.

### Deploy record — 2026-10-22 (easier-auth, `291bc67`)

- Deploy: commit `291bc67` (feat(auth): keep-signed-in + Google sign-in),
  CI run `39769377370` (3m25s, all jobs green) → deploy run `39769377390`
  (7m03s: ci-gate, extension-artifact, deploy-backend 2m06s,
  deploy-frontend 1m02s — frontend redeployed due to docs content changes).
- Env provisioning (pre-push): `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` +
  `CORS_ALLOW_ORIGINS=https://pagepocket.app,https://app.pagepocket.app,chrome-extension://aeojmgngnebhbjpncamiplkimkbnmpmk`
  appended to `pagepocket/.env` (backup `pagepocket/.env.bak-20261022_131340`);
  compose render verified pre-push (fail-fast guard would have blocked boot
  otherwise).
- Migration: auth-service alembic `001 → 002` (google_sub nullable-unique
  `ix_users_google_sub`; `password_hash` now nullable) applied by
  deploy-backend; other services no-op at head.
- Post-deploy verification (all pass): health ok (rate_limiter/trusted_proxies
  ok); `POST /api/v1/auth/google` `{}` → 400 "Missing required field: code"
  (public route live); invalid-code E2E → 401 "google sign-in failed"
  (server-side exchange reached Google, failed closed); CORS preflight from
  the extension origin echoed; all ports still localhost-bound (33060
  unpublished); frontend :3000 → 200; compose ps all healthy.
- Note: extension distribution remains manual — operator rebuild + reload;
  the CI store artifact (extension-artifact) is built WITHOUT
  `VITE_GOOGLE_CLIENT_ID` so the Google button stays hidden in store builds
  until that var is added as a build secret (pending follow-up).

### Deploy records — 2026-10-22 (easier-auth follow-ups)

- `0d3b498` — auth-service: log Google token-endpoint
  `error`/`error_description` on exchange failure (diagnosing
  invalid_grant vs invalid_client); CI run `39772601954`, deploy
  `39772601856`, deploy-backend only. Diagnosis probe result:
  `invalid_grant` on a deliberately bogus code → configured
  GOOGLE_CLIENT_SECRET is correct.
- `410242c` — frontend auth proxy: added `google` to ALLOWED_PATHS in
  `pagepocket/frontend/src/app/api/v1/auth/[...path]/route.ts`
  (POST /api/v1/auth/google previously 404'd "Unknown auth endpoint" at
  app.pagepocket.app — root cause of the operator's first Google sign-in
  test failure; extension traffic goes through the frontend proxy, not
  the gateway directly). CI run `39774087908`, deploy `39774087931`,
  deploy-frontend only. Post-fix E2E through the public URL: `{}` → 400
  missing-code; invalid code → 401 google sign-in failed; full chain
  proxy→gateway→auth-service→Google confirmed in logs. LESSON for the
  runbook: deploy verification for extension-facing auth endpoints must
  probe through app.pagepocket.app (the proxy), not the host-local
  gateway port.

### Deploy record — 2026-10-22 (easier-auth web follow-up)

- `82dced8` — web Google sign-in: server-side PKCE start/callback routes
  (`/api/auth/google/start`, `/api/auth/google/callback`), Google-first
  login/register UI. CI run `39783560013` (frontend + extension green,
  server/backend skipped) → deploy run `39783559921`, deploy-frontend ✓.
- `8b5a3e2` — extension UI: Google sign-in button first in the auth form.
- Host (pre-push, authorized like §15): `GOOGLE_CLIENT_ID` +
  `GOOGLE_OAUTH_REDIRECT_URI` appended to
  `pagepocket/frontend/.env.production.local`; picked up by the deploy's
  `nohup next start` restart (the host ran no process manager then — the
  pm2 branch in deploy.yml was a dormant fallback), so no manual restart
  was needed.
  (Historical — superseded 2026-12-07: the frontend runs under the
  systemd unit, §4a; env-file changes now need
  `sudo systemctl restart pagepocket-frontend` or a deploy.)
- Post-deploy E2E through the public URL (all pass): start → 302 to
  accounts.google.com with client_id/redirect_uri/response_type/scope=
  openid+email+profile/S256/state/code_challenge/prompt=select_account +
  `pp_g_oauth` cookie (HttpOnly, Path=/api/auth/google, Max-Age=600);
  callback without cookie → 302 `/login?error=google`, cookie cleared;
  login/register render "Continue with Google" (client component — SSR
  payload carries `googleEnabled:true`, label confirmed in shipped chunk
  and rendered DOM); extension proxy regression `POST /api/v1/auth/google`
  `{}` → 400; `/login` → 200. NOTE (cosmetic): the error-path redirect
  Location is absolute `https://localhost:3000/login?error=google`
  (Host derived from the internal port behind Cloudflare); the success
  path redirects to the relative target from the signed cookie (`/app`),
  so the real flow is unaffected.

### Deploy record — 2026-10-24 (text-native-downloads monolith rebuild, `05688e7`)

- Feature `text-native-downloads` (openspec change, commit `05688e7`):
  text-only output modes (markdown/content → no HTML in artifact), raw
  single-file delivery (`.md`/`.txt` instead of zip), multi-format cloud
  pages (`index.md`/`index.txt` via additive gRPC `ContentDocument`),
  viewer format switcher + markdown render/raw toggle, share-validate
  `content_formats` enrichment. pagepocket backend+frontend already live
  via CI (deploy run `40091595138`); monolith is manual-by-design.
- Host: checkout reset `05688e7` → `8d2a6eb` (code-identical tick commit)
  BEFORE build (§13/§14 stale-checkout rule); `server/.env` intact;
  `pagepocket-monolith` network present; pagepocket stack running(9).
- §3 step 3b: `docker compose -f docker-compose.yml build app` →
  `run --rm app alembic upgrade head` (no-op — change has NO migrations,
  storage/proto-only) → `up -d` (server-app-1 + server-db-1 healthy).
- §7 confinement re-verified after recreate: archive :50052 OK,
  auth :50051 OK; search/library/share getaddrinfo all FAIL (blocked).
- Probes: `/api/v1/health` → `{"status":"ok"}` (details: `/health/details` + API key);
  `TRUST_PROXY=true`; unauth `POST /api/v1/cloud/link` → 401; new code in
  container (`grep -c content_documents archive_client.py` → 4).
- External surface: :8000 and :33060 refuse connections.
- Note: extension side needs the operator's local `npm run build` +
  reload to exercise the new flags/saver end-to-end (task 7.4).

### Deploy record — 2026-10-30 (api-abuse-hardening monolith rebuild, `7b96e26`)

- Change: PoP registration — re-registering a registered instance ID requires its
  current API key as `X-API-Key` proof (200 re-unlock / 409 `reauth_required`
  without proof / 401 `reauth_proof_invalid` with wrong proof); session-create
  URL validation (400 `url_not_allowed` + `reason`: `scheme_not_allowed` /
  `private_address_not_allowed` / `invalid_url`; http/https allowlist,
  private/loopback/link-local IP-literal blocklist, literal-only v1); per-client
  session quotas (429 `session_limit_exceeded`, 20 active / 200 per rolling 24h,
  accurate `Retry-After` on the daily cap). No migrations. Extension side
  (proof header + 409→rotate recovery) ships with the operator's next local
  build; server is BREAKING for ID-only re-registration by design
  (operator-only consumers per the 2026-10-16 order).
- Ship path: fast-forward `4a50228..7b96e26` pushed `main` → `pagepocket`; CI
  run `40690413261` (server ✓ 8 steps, extension ✓ 13 steps, backend/frontend
  skipped — path filter); deploy run `40690413278` (ci-gate ✓,
  extension-artifact ✓, deploy-backend/frontend skipped). Monolith manual §3
  step 3b: host reset to `7b96e26` → `build app` → `alembic upgrade head`
  (no-op) → `up -d`. Build survived a coordinator restart (docker layer cache).
- Post-rebuild verification: §7 confinement re-verified (archive :50052 / auth
  :50051 OK; search/library/share getaddrinfo FAIL); `/api/v1/health` ok
  (mysql ok); new code confirmed in container (`reauth_required` ×3 in
  auth.py; validator probed in-container: `file://` → `scheme_not_allowed`,
  `169.254.169.254` → `private_address_not_allowed`, `https://example.com` →
  allowed).
- **Wire probes over `127.0.0.1:8000`** (probe client
  `probe-20261030-apiabuse`, left in place — orphaned-key cleanup owns it):
  fresh register → 201; ID-only replay → 409 `reauth_required` (no key
  material, body names the `X-API-Key` requirement); proof replay → 200 with
  the SAME key + same client UUID, client row count still 1
  (`api_key_hash` populated); wrong proof → 401 `reauth_proof_invalid`;
  `file:///etc/passwd` → 400 `scheme_not_allowed`;
  `http://169.254.169.254/…` and `http://127.0.0.1:8000/` → 400
  `private_address_not_allowed`; control `https://example.com/` → 201 then
  `DELETE` → 200 (zero residue); unauth `POST /api/v1/cloud/link` → 401
  (regression intact).
- Per-IP register bucket observed live at 5/min on loopback (6 spaced probe
  calls, no spurious 429; `TRUST_PROXY=true` unchanged). External surface:
  :8000/:33060/:8090 all refuse from outside. Quota caps (429 active/daily)
  not exercised on prod — covered by the suite (680 tests incl. bite-proofed
  quota cases); observe defaults (20/200) in production.

### Deploy record — 2026-11-02 (archive-warning-and-replace-fixes monolith rebuild, `8a85d9d`)

- Change: merger integrity + quota net-charge (D3/D4/D5): skeleton-source HTML-chunk
  replacement regenerates the skeleton (recorded source index + per-chunk size map;
  stale registration/dedup entries dropped, `total_size` recomputed) — fixes the
  duplicated first scroll on fresh and post-eviction jobs; `_dom_merge` carries
  chunk-body bare text (text-only chunks no longer silently dropped); replace-mode
  uploads charged NET growth (conflict query + dedup moved above the size pre-check;
  413 body = true pre-state `current_size` + net-growth `upload_size`) — near-limit
  legitimate replaces no longer falsely 413. Extension half (cancelled-phase
  partial-archive card, `archive_warning` surfacing, 45-locale keys, dead
  `isPushForPanel` removal) ships with the operator's local rebuild. No migrations.
- Ship path: `8a85d9d` pushed `main`+`pagepocket` (CI `41450021644`: server ✓,
  extension ✓, backend/frontend skipped — path filter; deploy `41450021623`:
  ci-gate ✓, extension-artifact ✓ with `VITE_GOOGLE_CLIENT_ID`, deploy jobs
  skipped). Monolith manual §3 step 3b: host reset `8a85d9d` → `build app` →
  alembic (no-op) → `up -d`. One transient SSH drop during deploy day (throttle/
  flake — resolved by retry with keepalives; no host action needed).
- Post-rebuild verification: §7 confinement re-verified (archive/auth OK;
  search/library/share blocked); `/api/v1/health` ok (mysql ok); new code in
  container (`skeleton_source_scroll_index` in routes + service).
- **Wire probe (index-0 replace)**: create session → chunk 0 (OLD-FIRST) → chunk 1
  (SECOND-SCREEN) → re-POST chunk 0 (NEW-FIRST) → `200 replaced=true
deduplicated=false`; in-container storage audit: **OLD marker in 0 files**
  (pre-fix the skeleton kept it — the decisive discriminator), NEW in exactly the
  2 designed places (route's atomically-swapped `0.html` + regenerated skeleton),
  SECOND in 1; probe session deleted (zero residue).
- **Wire probe (bare-text merge)**: service-level run against the DEPLOYED image
  (`_dom_merge` with a text-only chunk) → text survives once, skeleton content
  kept — D5 live.
- D4 (net-growth quota) not exercised on prod (needs a near-limit session) —
  covered by the suite incl. the falsely-413-at-HEAD regression test. External
  surface: :8000/:33060/:8090 all closed. Probe client row from the 2026-10-30
  record reused; probe sessions deleted after each check.

### Deploy record — 2026-11-11 (multipage-download-fixes, `74edcc9`)

- Change: 41/44 tasks shipped in one change across four deployables — linked-page
  asset gating (option-snapshot per category); true pause + parked state (queue
  snapshot, resume-from-park, checkpoint `paused`); liveness-proof completion/
  interruption (persisted heartbeat 90 s staleness, merge heartbeat — kills the
  false "Done!" and false "service was restarted" cards); per-page text streaming
  (main-first, `accumulatedText` deleted, new `POST …/content/pages` endpoint,
  hash-keyed replace-on-rewrite); text zip `index.txt` + `pages/<slug>.txt`;
  cloud push carries per-page md/text `PageDocument`s + meta.json pages manifest
  (proto additive, archive-service storage, gateway detail + share validation);
  pagepocket viewer subpage sidebar (`?page=`) + retryable load failures;
  page counter / paused card / honest merge wording / 413 partial note; i18n ×45.
- Ship path: `ce40bdc` pushed (CI backend job FAILED — lint; ci-gate correctly
  blocked deploy-backend; deploy-frontend + extension-artifact still shipped).
  Root cause: CI's floating ruff flags SIM102 on `api-gateway/middleware/
rate_limit.py:259` — a file UNCHANGED since the last green CI (tooling drift,
  not a regression). Fixed `74edcc9` (combine nested if; 30 rate-limit tests
  pass) → CI green both branches → Deploy ✓ (ci-gate ✓, deploy-backend ✓ 2m44s;
  deploy-frontend + extension-artifact correctly path-skipped — frontend was
  already live from the first run, same content).
- Monolith manual §3 step 3b: host reset `74edcc9` → `build app` → alembic
  (no-op, no migrations) → `up -d`. Health ok (mysql ok); new code in container
  (8 refs `content_pages` routes / assembler helpers).
- §7 confinement re-verified (archive/auth OK; search/library/share blocked).
- **Wire probe (content/pages)**: create session → main (`page_url=null` →
  `hash="main"`) → about V1 → about V2 → `201 replaced=true`, hash matches
  computed `sha256[:16]` (`746af0ced5836908`); legacy append endpoint still 200.
  In-container storage audit: `content_pages/` = exactly `main.txt` +
  `746af0ced5836908.txt`; **V1 content in 0 files** (replace-on-rewrite live),
  V2 ×1, main ×1, legacy content.txt ×1. Probe session deleted (zero residue).
- Zip-layout + cloud-push behaviors not exercised on prod (need full multi-page
  sessions) — suite-covered (monolith 731, archive-service 160, gateway 282).
  External surface: :8000/:33060/:8090 all closed. Probe client row reused;
  probe sessions deleted.
- Extension: artifact built by CI (`extension-artifact ✓`, run 43039873767);
  installation is the operator's local rebuild + reload (also clears the
  `chrome.alarms` warnings — manifest re-read).
- Note for follow-up: CI backend lint floats with unpinned ruff ("Install
  tooling") — consider pinning the ruff version to stop unrelated style-drift
  failures like this one.

### Deploy record — 2026-11-12 (Google sign-in hotfixes, `545efaa` frontend `93667d2`)

- Operator report: "Google sign-in failed. Please try again." on BOTH pagepocket.app
  and the extension. Two independent root causes found and fixed:
  1. **Web (proven on prod): cross-host state-cookie loss.** `/start` sets the
     host-only `pp_g_oauth` state cookie on the initiating host, but the OAuth
     redirect_uri is pinned to `app.pagepocket.app/api/auth/google/callback`.
     Initiated from `pagepocket.app` (marketing /login), the cookie landed on
     pagepocket.app while the callback ran on app.pagepocket.app → state check
     failed pre-gateway (differential curl proof: cross-host callback with a
     matching state → `/login?error=google` with ZERO gateway traffic;
     same-host control → gateway called). Broken since easier-auth for any
     marketing-host initiation. Fix `93667d2`: `/start` hops to the canonical
     origin (derived from the absolute `GOOGLE_OAUTH_REDIRECT_URI`) when the
     public Host header differs — cookie + callback now always cohabit.
     Live-verified: pagepocket.app/start → 302 hop → canonical start → Google
     with `pp_g_oauth` set for app.pagepocket.app (cookie host == callback host).
  2. **Extension: chrome.identity unavailable in the sidepanel.** The flow ran
     in the panel context (its only chrome.identity consumer); clicking the
     button hit the `unavailable` branch with no popup. Fix `545efaa`: the flow
     moved to the background service worker via a new `GOOGLE_SIGN_IN` message
     (structured typed-error reply + `console.warn("[GoogleSignIn] failed:",
code)` in both SW and panel consoles so any residual failure names itself).
- Server-side auth pipeline verified healthy during diagnosis (gateway →
  auth-service → Google token endpoint round-trips; 401s are per-contract).
  CI green both branches; deploy-frontend shipped the fix; extension ships
  with the operator's rebuild + reload. Runbook note: CI backend lint floats
  with unpinned ruff (see 2026-11-11 record) — pinning still recommended.

### Deploy record — 2026-12-08 (Cloudflare Email Service + password reset rollout, `d598b19`)

- `93f3713` feat(auth): password reset via email — CI+Deploy success ~13:47 UTC;
  `931d11e` fix(server,gateway) — CI+Deploy success ~14:21 UTC (both
  pushed/verified by a parallel session); monolith `server-app-1` rebuilt
  14:28 UTC.
- Host `pagepocket/.env`: appended Cloudflare Email Service SMTP block —
  `SMTP_HOST=smtp.mx.cloudflare.net`, `SMTP_PORT=465`,
  `SMTP_USER=api_token` (literal string),
  `SMTP_PASSWORD=<Cloudflare API token, Email Sending: Edit — value not
recorded here>`, `MAIL_FROM=noreply@pagepocket.app`,
  `MAIL_FROM_NAME=PagePocket`. Backup at
  `pagepocket/.env.bak-20261208-smtp`. auth-service recreated (both compose
  files, `--no-deps`), api-gateway restarted after (safety rules 1+2).
- `d598b19` fix(frontend): BFF auth catch-all
  (`pagepocket/frontend/src/app/api/v1/auth/[...path]/route.ts`) now
  allowlists `password/forgot` + `password/reset` — before this, public
  `/api/v1/auth/password/*` returned 404 "Unknown auth endpoint" from the
  frontend BFF while the gateway itself served them (deploy verification
  finding). CI+Deploy success ~15:0x UTC.
- Post-deploy verification: public POSTs → 202 with identical
  anti-enumeration message (`/api/v1/auth/password/forgot`,
  `/api/session/forgot`, bogus address identical); gateway
  `{"status":"ok"}`, frontend 200, auth-service loglines matching
  smtp/error = 0; external ports 8000/8090/33060 closed. Live SMTP test
  through `smtp.mx.cloudflare.net:465` sent OK (wrangler OAuth + API token
  verified; sending domain `pagepocket.app` onboarded/enabled, DNS
  MX/SPF/DKIM/DMARC confirmed via `wrangler email sending`).

### Deploy record — 2026-12-08 (PagePocket quota errors + local fallback, monolith migration 011, `bfacd89`)

- Commits: `b5abf62` (sidepanel watchdog), `185fa6b` (server: classify
  PagePocket quota errors, local fallback), `37a948a` (extension pre-flight),
  `bfacd89` (migration 011 `IRREVERSIBLE:` docstring marker — first CI run
  `48143625007` failed workflow-lint on the downgrade `drop_column`; fixed,
  CI `48143943794` + Deploy `48143943738` success; deploy ran no backend/frontend
  changes, only the notify-monolith warning).
- Monolith release (runbook §Monolith release): PREV_SHA `52fa3839f785` ->
  `bfacd897933e`; rollback image `server-app:rollback-52fa3839f785`; backup
  `/home/siim/backups/mysql/pre-deploy/website_downloader_pre-deploy-bfacd897933e_20261208_203730.sql.gz`;
  no active sessions beforehand (ready 11 / failed 6); `alembic upgrade head`
  ran `010 -> 011` (adds nullable `sessions.cloud_error_code`); row counts
  before/after unchanged (clients 9, html_chunks 232). No sudo needed.
- Verified: alembic current `011 (head)`, column present, `/health` ok
  (local + public), gateway ok, overlay applied, container uid 10001 +
  group 10002, new code present in image, zero errors in app logs.

### Ops record — 2026-12-07 (outage: host power-cycle → frontend supervision: @reboot cron → systemd user unit)

- Outage: abrupt host power-cycle ~15:05 CET (no shutdown record in wtmp —
  power was cut, not a clean reboot); the frontend ran unsupervised
  (plain `next start`, no process manager — §1), so nothing brought it back
  → pagepocket.app served 502 until manual restart 15:38 CET
  (`nohup npm run start -- -H 127.0.0.1 > next.log 2>&1 < /dev/null &`;
  next-server PID 63190 on 127.0.0.1:3000).
- Interim fix (user-approved; **superseded same day**, see below): `@reboot`
  auto-start added to siim's crontab — idempotent (`pgrep` guard: no second
  instance when one is already up), sources nvm explicitly (cron's PATH has
  no nvm), 20 s boot-settle sleep, logs overwrite `next.log` (runbook
  convention), stdin /dev/null, setsid+nohup+`&` detached. Exact line
  installed (after the pre-existing 03:15 MySQL backup entry from §3 step 6):
  ```
  @reboot sleep 20 && export NVM_DIR="$HOME/.nvm" && . "$NVM_DIR/nvm.sh" && cd /var/www/Web-Downloader-Extension/pagepocket/frontend && (pgrep -f "[n]ext-server" >/dev/null || nohup setsid npm run start -- -H 127.0.0.1 > next.log 2>&1 < /dev/null &)
  ```
  **Do not "fix" the pattern back to bare `next-server`**: cron runs the
  whole line as one `sh -c` argv, so the pattern text appears in the
  guard's own cmdline and `pgrep -f "next-server"` matches itself → guard
  always "succeeds" → the server would NEVER start at boot (verified on
  host). The `[n]ext-server` bracket regex matches the real process only.
  (Matters again only if cron supervision is ever re-adopted.)
- Interim fix verified 2026-12-07 without rebooting (live server untouched):
  the line's inner body executed exactly as cron would (`sh -c`, single
  argv) while next-server ran → guard detected it, spawned nothing (still
  exactly one `next-server`, PID 63190; :3000 → 200); not-running branch
  dry-run → nvm.sh sources under cron's `/bin/sh`, npm resolves
  (`~/.nvm/versions/node/v24.15.0/bin/npm`), start path armed. Also
  supersedes §8's spike-era "no user crontab" note.
- **Final supervision (same day, user-approved): systemd user unit.**
  (SUPERSEDED by the repo's system units —
  `scripts/prod/systemd/pagepocket-frontend.service` + the health timer,
  §4a: system-level `Restart=always` under `multi-user.target`, absolute
  node path, journald, 2-min three-probe health. Replace the user unit
  below on the host when installing the repo units; kept here as the
  cutover record.) The
  @reboot line above was removed from siim's crontab when the unit cutover
  landed 15:53 CET; the 03:15 MySQL backup entry was kept and the
  pre-change crontab saved on the host to
  `/home/siim/crontab-backup-2026-12-07-pre-systemd-frontend.txt`.
  Unit `~/.config/systemd/user/pagepocket-frontend.service`:

  ```ini
  [Unit]
  Description=PagePocket frontend (Next.js via nvm node)

  [Service]
  Type=simple
  WorkingDirectory=/var/www/Web-Downloader-Extension/pagepocket/frontend
  ExecStart=/bin/bash -lc 'export NVM_DIR="$$HOME/.nvm" && . "$$NVM_DIR/nvm.sh" && exec npm run start -- -H 127.0.0.1'
  Restart=always
  RestartSec=5
  StandardOutput=append:/var/www/Web-Downloader-Extension/pagepocket/frontend/next.log
  StandardError=append:/var/www/Web-Downloader-Extension/pagepocket/frontend/next.log

  [Install]
  WantedBy=default.target
  ```

  - **The `$$` escapes are load-bearing**: systemd expands `$VAR` in
    ExecStart even inside quotes, BEFORE the shell sees it, and `NVM_DIR`
    is not in the user manager's environment → a single `$NVM_DIR` arrives
    empty (probe-verified `NVM_DIR=[]`) and nvm sourcing would fail.
    `$$` hands bash a literal `$`, which then expands it itself (probe
    through the exact unit line: node v24.15.0, same
    `~/.nvm/versions/node/v24.15.0/bin/npm` as the manual run).
  - `loginctl enable-linger` as siim works without sudo → `Linger=yes`;
    the headless user manager (`systemd --user`, PID 61440) starts the
    unit at boot with no login session. Over SSH `systemctl --user` just
    works (`XDG_RUNTIME_DIR=/run/user/1000` already exported). systemd
    255 supports `StandardOutput=append:`, so logging stays on the
    existing `next.log` (append now, no longer overwrite).
  - Cutover + verification 2026-12-07: unit `enable`d (default.target
    wants), manual instance stopped (npm wrapper 63118 SIGTERM — its
    next-server child 63190 outlived it and was killed separately; npm
    does not reliably forward signals), unit started → active. npm PID
    94353 parented by user systemd, exactly one next-server tree;
    :3000 → 200; `curl -sI https://pagepocket.app` → 200. Crash-restart
    test: killed next-server 94664 → systemd respawned PID 95594
    (Restart=always/5 s), unit active, :3000 and pagepocket.app → 200
    again. Final crontab = only the 03:15 MySQL backup line.

- Same-day docker hygiene (user-approved; live app untouched): server-app-1
  restart policy `on-failure` → `unless-stopped` via `docker update`
  (on-failure only revives non-zero exits, so it is no guarantee across a
  power-cycle/boot; unless-stopped always comes back on daemon start
  unless manually stopped — policy took effect without restarting the
  container, verified via `docker inspect`); removed the ~7-month-old
  exited `hello-world` leftover (`mystifying_johnson`, Exited (0)) after
  verifying image + status — `docker ps -a` no longer lists it.
  server-app-1 stayed Up throughout, `:8000/api/v1/health` → 200.

## 15. Extension ID & Google OAuth redirect URI (easier-auth)

The extension ID is pinned by the `key` field in `public/manifest.json`
(RSA-2048 public key, base64 SPKI/DER). The ID is the SHA-256 of that DER
public key, first 16 bytes, each hex digit mapped to `a`–`p`:

- **Extension ID:** `aeojmgngnebhbjpncamiplkimkbnmpmk`
- **Google OAuth redirect URI:** `https://aeojmgngnebhbjpncamiplkimkbnmpmk.chromiumapp.org/`
- The same ID is visible in the Chrome Web Store listing URL and
  `tests/e2e/README.md`; `chrome.runtime.id` equals it at runtime.

**Never rotate the manifest `key`** — a new key means a new extension ID,
which orphans every install (new store listing) and breaks the Google
OAuth client's authorized redirect URI (`docs/key-rotation-runbook.md`
records a past private-key leak; the _public_ manifest key was never part
of it). The private upload/signing key (`dist.pem`) lives OUTSIDE the repo
(`~/.keys/`, `*.pem` gitignored) and is independent of the manifest key.

To re-derive the ID from the key (verification only — no regeneration):

    openssl rsa -in dist.pem -pubout -outform DER | base64   # manifest key form
    # ID = sha256(DER public key)[0:16], hex digits mapped to a-p

The Google OAuth client (Web application type, task 4.1 of
`openspec/changes/easier-auth/`) must register EXACTLY the redirect URI
above; its client ID goes into the extension build as
`VITE_GOOGLE_CLIENT_ID` (empty = Google button hidden).

Deploy prerequisites for Google sign-in (backend side):

- The api-gateway and auth-service require `GOOGLE_CLIENT_ID` and
  `GOOGLE_CLIENT_SECRET` in the environment — production config fails
  fast without them once the Google route is enabled.
- Deployment requires Alembic migration `002_google_signin`
  (nullable unique `google_sub`, nullable `password_hash`) to run
  **before** the new backend handles traffic — deploy backend + migration
  first, extension build last.

## 14. monolith deploy record (2026-12-08)

First monolith release under the uid-10001 image, executed per §Monolith
release by the coordinator agent (user-ordered).

- **SHAs:** released tree `954a43c` (origin/pagepocket tip; `server/` code
  identical to `d8addb7`). PREV_SHA (rollback tree): `954a43c`; previous
  running container was the pre-rootless image from 2026-11-11 (uid 0).
- **Pre-migration backup:** `website_downloader_pre-deploy-d8addb78f012_20261208_074530.sql.gz`
  (`/home/siim/backups/mysql/pre-deploy/`, tagged run, local-only).
- **Host prep:** `chown -R 10001:10001 server/storage` (was `root:root 0755`).
- **Migrations:** `alembic upgrade head` → `008 → 009_client_api_key_hash_only
(IRREVERSIBLE)` → `010_html_chunks_page_scroll_unique`; alembic_version now
  `010`.
- **Row counts:** clients 4 (plaintext `api_key` 4 → **0**; `api_key_hash`
  present on all 4); html_chunks 0 → 0 (dedup no-op, empty table).
- **Container:** `server-app-1` recreated — `uid=10001(app)`,
  groups include `10002`; `extension-server-key.pem` group-readable inside
  the container (`0640 root:10002` after §9 cert hardening).
- **Health + round-trip:** `/api/v1/health` 200 (local + public). Scratch
  client registered (201, minted key returned once), `POST /api/v1/sessions`
  with `X-API-Key` → 201 session + storage dir created by uid 10001 —
  hash-only auth proven end-to-end. Probe rows deleted afterwards
  (session + client residue 0/0; session storage dir removed).
- **Confinement:** auth/library/search/share/archive-service have NO
  published ports (mTLS-only) — unchanged.

## 15b. Ops record - Let's Encrypt cert expanded to app.pagepocket.app (2026-12-08)

User-ordered, executed on the host. The `pagepocket.app` cert now covers
`pagepocket.app` AND `app.pagepocket.app` (SAN verified), expires 2027-03-08.

- Backup first: root-only `/root/letsencrypt-backup-<ts>.tgz` (/etc/letsencrypt + /etc/nginx).
- Cause of the earlier failure path: the port-80 `pagepocket.app` block did not
  name `app.pagepocket.app`, so HTTP for it hit the 444 default server
  (Cloudflare 520). Fix: port-80 block now has
  `server_name pagepocket.app app.pagepocket.app;` and the certbot redirect
  `if` matches both hosts. `nginx -t` + reload.
- Authenticator/installer are `nginx` (renewal conf); command used:
  `certbot certonly --nginx --cert-name pagepocket.app --expand -d pagepocket.app -d app.pagepocket.app`
  (dry run first, then real).
- Note: `certbot renew --dry-run` run non-interactively sleeps a random delay
  of up to ~8 min before starting; this is normal.
- **User step (Cloudflare dashboard):** SSL/TLS mode can now be switched to
  **Full (strict)**. Re-verify https://pagepocket.app, https://app.pagepocket.app
  and https://server.pagepocket.app/api/v1/health afterwards.

## 16. Security notes

- **Google takeover of unverified accounts — residual window** (task 6.2 doc
  half, `pagepocket-edge-and-share-fixes`): when Google sign-in takes over an
  unverified password account, refresh tokens are revoked and the password
  hash is cleared — but the squatter's OUTSTANDING access JWT stays valid up
  to its 1-hour expiry until `server-side-session-revocation` lands (its
  `token_version` bump will invalidate outstanding tokens in the same
  transaction; TODO at `services/auth-service/servicer.py:317-318`). ≤1 h
  residual window, accepted and documented — revisit when that change ships.

## 17. Auth-hardening release notes (host-only cookies, register enumeration, session revocation)

Written ahead of the deploy (no host action taken yet). Deploy ORDER is
mandatory:

1. `make migrate` in `pagepocket/` (auth migration 003, additive
   `token_version` column; old code ignores it) — BEFORE any restart.
2. Rebuild/restart auth-service and the gateway (`restart-prod.sh` or the CI
   deploy). Additive column + proto fields are inert for the old frontend.
3. Frontend build/release last (§4a). Rollback = redeploy previous images.

Per-change host notes:

- **host-only-session-cookies (5.2):** session cookies are renamed to
  `__Host-pp_access` / `__Host-pp_refresh` (host-only, `Secure`, `Path=/`, no
  `Domain`). The rename forces a ONE-TIME RE-LOGIN for every user; legacy
  Domain-scoped `pp_*` cookies are cleared whenever the app clears the session
  (logout / failed refresh) and otherwise expire on their own. Remove `COOKIE_DOMAIN` from the
  host `pagepocket/frontend-shared/.env.production.local` (the variable is no
  longer read; leaving it is harmless but misleading). Older `pp_access` /
  `pp_refresh` names elsewhere in this runbook are historical.
- **fix-register-user-enumeration (6.5):** register now answers uniformly. The
  shared mailer (currently the Google-takeover notification) sends real mail only
  when configured. Optional env in the host
  `pagepocket/.env` (see §2 table): `SMTP_HOST`, `SMTP_PORT` (587),
  `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM`, `MAIL_FROM_NAME`,
  `SMTP_TIMEOUT_SECS` (5), `SMTP_STARTTLS` (true), `PUBLIC_APP_URL`. Without
  `SMTP_HOST` the mailer only logs ("log-only mailer", recipient masked), so
  the deploy is safe before ops provides credentials; add them later and
  `docker compose up -d auth-service`.
- **server-side-session-revocation (6.3):** see the order above; logout now
  revokes via the refresh credential and bumps `token_version`.

### Deploy record — 2026-12-08 (gateway rate-limit buckets for archive/share assets, `52fa383`)

- `d3543ab` fix(gateway): archive asset GETs get their own `user_archive_asset`
  bucket (6000/min), share assets 3000/min/IP, friendly HTML 429 for
  navigations. First push failed the CI lint gate (ruff I001 x2 + RUF012; the
  ci-gate blocked deploy run 48119680231, nothing touched on host).
  `52fa383` style(gateway) fixed lint; CI 48120140607 + Deploy 48120140611
  success (deploy-backend only; frontend/monolith untouched, no
  monolith-release).
- Verified read-only: host at `52fa383`, `pagepocket-api-gateway-1` healthy,
  `user_archive_asset` present in container `rate_limit.py`, gateway health
  `status=ok rate_limiter=ok trusted_proxies=ok`, no errors in 10 min of logs.

### Deploy record — 2026-12-10 (monolith restart-policy fix, `341c2de`)

- Change: `server/docker-compose.yml` only — `deploy.restart_policy.condition`
  `on-failure` (delay 5s, max_attempts 3) → `always` (no delay/max_attempts).
  Fixes the 2026-12-09 clean-reboot failure mode (app exited 0 after kernel
  unattended-upgrades, on-failure never fired, download server down ~14h).
  No `server/` code changes, **no migrations** (`bfacd89..341c2de` touches no
  `server/**` outside the compose file). Extension/i18n commits in the range
  ship with the operator's local extension rebuild (not part of this release).
  User-ordered manual release, executed per §Monolith release + §3 step 3b.
- SHAs: PREV_SHA `bfacd897933e` → released `341c2dee48de` (host checkout reset
  AFTER `prepare`, per the script's own ordering — prepare must see the old
  HEAD to tag the rollback image correctly). CI green on `341c2de` (monolith
  pytest + alembic-check + compose render) before the release.
- Rollback image: `server-app:rollback-bfacd897933e`
  (sha256:74dc1fe2e518…, the image the old container ran). Rollback path:
  `monolith-release.sh rollback bfacd897933e` (§10).
- Pre-migration backup: `website_downloader_pre-deploy-341c2dee48de_20261210_114233.sql.gz`
  (`/home/siim/backups/mysql/pre-deploy/`, 3944 bytes, gzip-verified, schema +
  both non-empty tables). Small because the DB is nearly empty now
  (sessions/resources/html_chunks all 0 — cleaned up since the 2026-12-08
  release, whose 726 KB dump still held 232 html_chunks). Local-only (no
  `BACKUP_RCLONE_REMOTE`).
- Row counts before/after: clients 10 → 10, html_chunks 0 → 0 (unchanged;
  `alembic upgrade head` ran as a NO-OP — `alembic_version` already
  `011 (head)`, confirmed in-container after boot).
- Recreate: `up -d` at 10:43:48Z recreated ONLY `server-app-1`
  (`server-db-1` untouched, still up since 2026-12-09T19:32:46Z). New
  container started 10:43:51Z, `/api/v1/health` 200 at 10:43:56Z —
  **downtime ≈ 8 s**. No api-gateway restart (runbook is silent on gateway
  restarts for monolith releases; gateway health verified ok afterwards —
  the stale-gRPC-channel gotcha in §4 step 7 targets recreated pagepocket
  services, and the monolith was the recreated party here).
- **Decisive check:** restart policy `on-failure 3` (before) → **`always 0`**
  (after), via `docker inspect server-app-1
--format '{{.HostConfig.RestartPolicy.Name}}
{{.HostConfig.RestartPolicy.MaximumRetryCount}}'`.
- Verified (all green): `GET /api/v1/health` → `{"status":"ok"}` local AND
  public (`https://server.pagepocket.app/api/v1/health`); `/docs` +
  `/openapi.json` → 404/404; unauth `POST /api/v1/cloud/link` → 401;
  `TRUST_PROXY=true`; uid `10001(app)` + group `10002`, client key
  `0640 root:10002` readable in-container; overlay applied
  (`ARCHIVE_SERVICE_ADDR=archive-service:50052`, `pagepocket-monolith`
  network); §7 confinement re-verified (archive :50052 / auth :50051 OK,
  search/library/share getaddrinfo FAIL); `127.0.0.1:8000` loopback-only
  (`ss -tln`), direct probe of `185.213.25.5:8000` from outside times out;
  gateway health ok (`rate_limiter`/`trusted_proxies` ok); clean boot log
  (startup cleanup all-zero, "Alembic migrations complete", no errors).
- Extension-side binding round-trip (§3 step 3b's last item) remains
  operator-side (needs the real extension build). Storage ownership
  re-checked: `server/storage` = `10001:10001 755` — §3 step 3 no-op.
- Operator: coordinator subagent (user-ordered in session), 2026-12-10
  ~10:42–10:45 UTC. No sudo needed. Deploy-log entry written locally,
  uncommitted/unpushed (pushes trigger CI — user decides).

## 18. Admin dashboard page (admin.pagepocket.app — admin-service)

Status: **repo artifacts landed; HOST ROLLOUT PENDING (user/sudo + manual
Cloudflare DNS)** — same shape as §1b. A read-only ops dashboard is served at
`admin.pagepocket.app`: static UI files + a JSON API from a NEW loopback
backend, both behind nginx basic auth, reachable only through Cloudflare
(the §1b gate includes apply to this block like every other named 443 site).

### Architecture

| Layer     | What                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| --------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Edge      | Cloudflare (proxied record `admin`) → origin :443                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| nginx     | `server_name admin.pagepocket.app`, cert `/etc/letsencrypt/live/pagepocket.app/` (expanded), includes per `scripts/prod/nginx/site-admin-example.conf` (realip → gate → AOP → header-overwrites, `proxy_set_header Host $host` at server level)                                                                                                                                                                                                                                                           |
| Static UI | `location /` → `alias /var/www/admin.pagepocket.app/` (rsynced from repo `scripts/prod/admin-page/`; index.html no-cache, css/js `max-age=300`)                                                                                                                                                                                                                                                                                                                                                           |
| API       | `location /api/` → `http://127.0.0.1:8091` (admin-service, loopback only, JSON under `/api/admin/*` + `/healthz`)                                                                                                                                                                                                                                                                                                                                                                                         |
| Auth 1    | HTTP basic auth on the WHOLE vhost — `/etc/nginx/.htpasswd-admin` (`0640 root:www-data`), password chosen INTERACTIVELY by the user, never in scripts/repo                                                                                                                                                                                                                                                                                                                                                |
| Auth 2    | nginx injects `X-Admin-Token: <ADMIN_API_TOKEN>` toward :8091 only (include `/etc/nginx/admin-api-token.conf`, `0600 root:root`); the token never reaches a browser                                                                                                                                                                                                                                                                                                                                       |
| DB        | `pagepocket_admin`@`%` — the canonical 9-grant set defined ONCE in `scripts/prod/lib-admin-grants.sh` (§19a): SELECT on `auth_db.users`, `auth_db.refresh_tokens`, `archive_db.pages`, `archive_db.user_quotas`, `archive_db.quota_reservations`; SELECT+INSERT+UPDATE on `auth_db.migration_tokens` and `auth_db.pro_grant_tokens` (one-time links, §18a); SELECT+INSERT+UPDATE on `mail_db.*` and DELETE on `mail_db.email_templates` only (§19). No DDL/global grants; user-data tables stay read-only |

Repo artifacts (reference/provisioning only — the host rollout is an operator
act; nginx site configs are edited ON THE HOST, repo copies are reference):

- `scripts/prod/nginx/site-admin-example.conf` — the 443 reference block
  (include order, token include, caching, basic auth, port-80 note, cert
  expansion note)
- `scripts/prod/setup-admin-page.sh` — host-side provisioning as siim
  (env keys + token staging file) and printer of the exact sudo bundle
- `scripts/prod/create-admin-db-user.sh` — `pagepocket_admin` creation and
  REVOKE-first convergence onto the lib's canonical set (no sudo;
  `docker exec pagepocket-mysql-1`), with a live least-privilege probe:
  SELECT-ok on every granted table, INSERT/UPDATE-ok on the two link tables
  (rolled back), UPDATE-denied on `auth_db.users`
- `scripts/prod/lib-admin-grants.sh`, `verify-admin-grants.sh`,
  `smoke-admin.sh` — the canonical grant set, the read-only live drift
  check and the admin smoke (§19a)
- `scripts/prod/admin-page/` — the static UI (index.html/style.css/app.js,
  separate change)

### Env keys (`pagepocket/.env`, 0600 — generated by `setup-admin-page.sh`, never committed)

| Variable            | Set by                                                                   | Notes                                                                                                                                                                                                        |
| ------------------- | ------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ADMIN_API_TOKEN`   | `setup-admin-page.sh` (reuse-on-rerun)                                   | nginx injects it as `X-Admin-Token` toward 127.0.0.1:8091; admin-service compares it against the same env key. Existing values are NEVER rotated by re-runs (the nginx token file and the service pin to it) |
| `DB_PASSWORD_ADMIN` | `setup-admin-page.sh` / `create-admin-db-user.sh` / `rotate-db-users.sh` | password of `pagepocket_admin`; same generate-if-missing pattern as `DB_PASSWORD_*` (§2)                                                                                                                     |

### Deploy checklist (ordered; script steps vs user/sudo steps vs Cloudflare)

0. Precondition: admin-service exists in the pagepocket compose stack
   (separate change) and `scripts/prod/admin-page/` is populated.
1. **siim, no sudo** — `bash scripts/prod/setup-admin-page.sh` (dry-run,
   review) → `bash scripts/prod/setup-admin-page.sh --yes`. Writes the two
   env keys (0600, `.bak-<ts>`) and stages
   `~/.admin-page-staging/admin-api-token.conf` (0600).
2. **sudo bundle** (printed verbatim by step 1 — run in order):
   rsync UI → `/var/www/admin.pagepocket.app/` (`D755,F644`,
   `--exclude '*.test.*' --delete-excluded` — unit tests are never
   published), install the
   token conf from the staging file (`0600 root:root`), then
   `sudo htpasswd -c /etc/nginx/.htpasswd-admin <user>` (**interactive**;
   `-c` ONLY the first time — it truncates; later users:
   `sudo htpasswd /etc/nginx/.htpasswd-admin <user>`), then
   `chown root:www-data` + `chmod 640` on it.
3. **sudo** — port-80: add `admin.pagepocket.app` to the pagepocket.app :80
   block's `server_name` (+ one certbot-style redirect `if`).
   **CRITICAL (§15b): without the port-80 name, http://admin... hits the 444
   default server → Cloudflare 520, and certbot cannot verify.**
4. **sudo** — cert expansion per **§15b** (backup first):
   `sudo certbot certonly --nginx --cert-name pagepocket.app --expand -d pagepocket.app -d app.pagepocket.app -d admin.pagepocket.app`
   **GOTCHA: repeat ALL existing `-d` names** — `--expand` sets the complete
   SAN list; naming only the new host would DROP pagepocket.app/app.
5. **sudo** — install the 443 block per `site-admin-example.conf`
   (copy directives into the host's site file) → `sudo nginx -t` →
   `sudo systemctl reload nginx`.
6. **siim, no sudo** — `bash scripts/prod/create-admin-db-user.sh` (dry-run)
   → `--yes`. Creates the user + runs the least-privilege probe.
   (Future rotations: `rotate-db-users.sh` includes it; re-running
   `create-admin-db-user.sh` REVOKEs first, converging to the canonical
   set in `lib-admin-grants.sh`, §19a.)
   \*\*Then `bash scripts/prod/verify-admin-grants.sh` (expect zero drift)
   - `bash scripts/prod/smoke-admin.sh` (expect all checks 200, exit 0)\*\* —
     the run is not done until both pass (§19a rule 1).
7. **Cloudflare dashboard (user, manual — no API token on file)**: add a
   PROXIED A/CNAME record `admin` → same target as `app`/`pagepocket`.
8. Record the probe results below.

### Probes / verification (after EVERY change to this vhost)

```bash
# through Cloudflare (real answer; basic auth expected):
curl -sI https://admin.pagepocket.app/
# EXPECT: 401 (no creds) — proves the vhost + basic auth + CF path
curl -s -u <user> https://admin.pagepocket.app/ -o /dev/null -w '%{http_code}\n'
# EXPECT: 200 (UI); then curl -su <user> https://admin.pagepocket.app/api/admin/users
# EXPECT: JSON (nginx → :8091 proxy works; NO X-Admin-Token visible in the response)
#   This proves only the vhost/proxy path. The SERVICE-level check is the
#   admin smoke over every read surface (on the host, loopback, no basic auth):
#     bash scripts/prod/verify-admin-grants.sh && bash scripts/prod/smoke-admin.sh
#   EXPECT: zero drift, then every smoke check PASS (exit 0). A single
#   /api/admin/<endpoint> probe is NOT enough — on 2026-12-21 /users
#   answered 200 while every mail endpoint returned 500.
#   service health itself is loopback-only on the host (NOT exposed through the
#   vhost — /healthz would hit the static location): curl -s http://127.0.0.1:8091/healthz

# direct origin from a NON-Cloudflare network (§1b probe style):
curl -sk --resolve admin.pagepocket.app:443:185.213.25.5 https://admin.pagepocket.app/ -o /dev/null -w '%{http_code}\n'
# EXPECT: connection refused/reset/444 — NEVER page content

# host-local loopback probe — GEO-GATE GOTCHA: loopback is NOT a CF range, so
# the gate include closes the connection WITHOUT an HTTP answer. This is BY
# DESIGN and doubles as the gate's canary:
curl -sI --resolve admin.pagepocket.app:443:127.0.0.1 https://admin.pagepocket.app/
# EXPECT: TLS handshake completes, then "Empty reply from server" (curl exit 52).
# An HTTP answer from THIS probe means the cloudflare-gate include is MISSING —
# fix before exposing anything.
```

Regression set after any reload: gateway health
(`curl -s http://127.0.0.1:8090/api/v1/health` → 200), frontend
(`https://pagepocket.app`), monolith (`https://server.pagepocket.app/api/v1/health`)
— all three must be UNCHANGED (a broken include order in the new block must
not take the old sites down; `nginx -t` gates the reload, but a semantic
mistake passes `-t`).

### Rollback

1. Remove the vhost:
   `sudo rm /etc/nginx/sites-enabled/admin.pagepocket.app` → `sudo nginx -t`
   → `sudo systemctl reload nginx` (keep `sites-available` if you plan to
   return). The cert expansion is harmless to keep (SAN superset).
2. Drop the backend via compose (in `pagepocket/`, per the compose change):
   `docker compose -f docker-compose.yml -f docker-compose.prod.yml stop admin-service`
   (or `up -d --remove-orphans` after removing the service from the compose
   files). Nothing else restarts; gateway/frontend/monolith untouched.
3. Optional cleanup: remove `/var/www/admin.pagepocket.app/`,
   `/etc/nginx/admin-api-token.conf`, `/etc/nginx/.htpasswd-admin`.
   `ADMIN_API_TOKEN` / `DB_PASSWORD_ADMIN` may stay in `pagepocket/.env`
   (documented §2-style keys; unused values are inert).
4. **DB grants are left in place and harmless**: `pagepocket_admin` holds
   only the canonical set from `lib-admin-grants.sh` (read-only on user
   data; writes limited to the two link tables and the mail inbox) — it
   grants access to nothing beyond what the dashboard already showed/wrote. Full removal (optional):
   `DROP USER 'pagepocket_admin'@'%';` (grants vanish with the user).

**Note (by design): the admin DB user is read-only on user data.** No
DDL/global grants; the write surfaces are the two link tables
(`auth_db.migration_tokens`, `auth_db.pro_grant_tokens` — SELECT+INSERT+UPDATE,
§18a) and the mail inbox (`mail_db.*` SELECT+INSERT+UPDATE, DELETE on
`mail_db.email_templates` only, §19). The user-data tables stay strictly
SELECT-only, verified live by `create-admin-db-user.sh` (the
UPDATE-on-users probe must be DENIED) and re-converged by every
REVOKE-first script run onto the lib's set (§19a).

### 18a. One-time Google migration links (google-only-auth release)

Admin-service gained its FIRST and only write: password-only accounts
(`password_hash` set, no `google_sub` — the UI shows an amber `migrate`
badge and a "Generate migration link" action on the user's detail page)
can be switched to Google-only sign-in via a one-time link.

**How to generate a link (operator flow):**

1. Open `https://admin.pagepocket.app`, find the user (the list shows the
   amber `migrate` badge on eligible accounts), open the detail view.
2. "Account & usage" panel → **Migration → Generate migration link**.
3. A modal shows the URL (`https://app.pagepocket.app/migrate?token=<raw>`),
   a Copy button, and the expiry (UTC, 30 days). Send the link to the user
   over a PRIVATE channel — anyone holding it can claim the account's
   Google migration. Never post it in a shared ticket/chat.
4. Regenerating a link silently expires the previous unclaimed one
   (single-active-token policy); a redeemed link is dead by `used_at`.

**Deploy prerequisite (ORDER MATTERS):** after shipping admin-service +
auth-service, RE-RUN `bash scripts/prod/create-admin-db-user.sh --yes` on
the host BEFORE creating any links. It converges the grants to
`SELECT` on the four read tables + `SELECT,INSERT,UPDATE` on
`auth_db.migration_tokens` (REVOKE-first, idempotent). Without it, the
older SELECT-only grant set makes every link generation fail (INSERT
denied → 500 in the dashboard). The script's write probe exercises the new
grants inside a ROLLED-BACK transaction, so no probe rows are left behind.

**nginx method allowance: NONE needed.** The `/api/` location in
`site-admin-example.conf` has no `limit_except`/method restriction — POST
proxies to :8091 exactly like the existing GETs, and admin-service answers
405 for wrong methods on the new path. If the LIVE host vhost was ever
edited to add a method restriction, remove it at deploy time; the repo
example required no change.

Env knob: `MIGRATION_URL_BASE` (optional, defaults to
`https://app.pagepocket.app`) — the base the generated links point at;
the auth-service serves `/migrate` there.

## 19. Admin mail inbox (`hello@pagepocket.app` — Cloudflare Email Worker)

Status: **repo artifacts landed; ROLLOUT PENDING (operator + Cloudflare
dashboard steps)** — same shape as §18. A real admin mailbox lives at
`hello@pagepocket.app`: inbound mail lands in `mail_db.emails` and shows in
the admin dashboard (unread badge); the dashboard can reply, and outbound
mail is sent from `hello@pagepocket.app` by the backend (admin-service)
directly via Cloudflare Email Service SMTP (`smtp.mx.cloudflare.net`, the
`SMTP_*` keys in `pagepocket/.env` — §2 table). The Cloudflare worker is
INBOUND-only; no mail server on the Contabo host — everything
Cloudflare-native.

Artifacts:

- `scripts/prod/cloudflare/email-worker/` — `worker.js` (inbound-only:
  `email()` ingest handler + a `/healthz` probe route; NO send relay),
  `wrangler.toml`, `README.md` (**THE Cloudflare-side runbook,
  written against the live docs 2026-12** — onboarding, deploy, routing
  rule, SPF/DKIM/DMARC, tests, rollback; read it before any Cloudflare step)
- `scripts/prod/create-mail-db.sh` — `mail_db` schema (utf8mb4, same as
  init.sql): `emails` (incl. the template-send columns `user_id` /
  `template_id` / `template_name`) + `email_templates` with the seeded
  "Google login switch" template (INSERT IGNORE + fixed id — see Templates
  below) + `pagepocket_admin` grant convergence onto the canonical
  9-grant set from `lib-admin-grants.sh` (§19a) — incl. SELECT,INSERT,UPDATE
  on `mail_db.*` + DELETE on `email_templates` ONLY (the backend hard-deletes
  template definitions, sent rows keep their denormalized `template_name`,
  so the `emails` history is never deletable); REVOKE-first, probes,
  dry-run default
- `scripts/prod/setup-mail-inbox.sh` — generates-if-missing
  `MAIL_INGEST_TOKEN` into `pagepocket/.env` (0600, `.bak-<ts>`,
  reuse-on-rerun, never rotated; values never printed) and WARNS loudly if
  the owner-provided `SMTP_PASSWORD` is missing (never generated — see the
  outbound note below); prints the post-steps checklist
- `scripts/prod/nginx/site-admin-example.conf` — the exact-match ingest
  location (basic auth OFF for that one path)

### Architecture

```
inbound:   user → hello@pagepocket.app → Cloudflare Email Routing (MX)
             → routing rule → pagepocket-mail-worker (email() handler,
             postal-mime parse, attachment contents DROPPED — names+sizes
             only, subject/body caps)
             → POST https://admin.pagepocket.app/api/admin/mail/ingest
               (X-Mail-Ingest-Token == MAIL_INGEST_TOKEN; nginx: basic-auth
               OFF, everything else unchanged)
             → admin-service → mail_db.emails (dedupe on provider_message_id)
             → dashboard unread badge

outbound:  dashboard reply → admin-service
             → SMTP direct: smtp.mx.cloudflare.net:465 (implicit TLS)
               (SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASSWORD in
               pagepocket/.env — same mailer as auth-service, §2)
             → "PagePocket <hello@pagepocket.app>" → recipient

           (the worker carries NO outbound path: no send binding, no
           relay route, no sender secret)
```

### Templates

Reusable outbound templates live in `mail_db.email_templates` (name,
`subject_template`, `body_template` MEDIUMTEXT with `{{placeholder}}`
variables, `created_at`/`updated_at`). A send that used a template records
it on the mail row itself — `emails.user_id` / `template_id` /
`template_name` (indexed `idx_user` / `idx_template`) — so the per-user
template history lives in the **dashboard user page**, not in the template
table.

`create-mail-db.sh` seeds templates with `INSERT IGNORE` and FIXED ids
(`00000000-0000-4000-8000-000000000001`, `…002`) — **idempotent**: re-running
the script NEVER overwrites edits an owner made to a template. Seeded:
"Google login switch" (`Switch PagePocket to Google sign-in`) — the
Google-only sign-in migration notice — and "Free Pro month gift"
(`A free month of PagePocket Pro for you`) — the one-time free-Pro-month
gift-link notice; the bodies use plain hyphens instead of em/en-dashes
deliberately (email-client safety).

Template variables (unknown placeholders render as-is — they are NOT
stripped):

| Variable                   | Replaced with                         |
| -------------------------- | ------------------------------------- |
| `{{email}}`                | recipient's email address             |
| `{{name}}`                 | recipient's display name              |
| `{{migration_link}}`       | the one-time personal migration link  |
| `{{migration_expires_at}}` | when that link expires                |
| `{{pro_link}}`             | the one-time free-Pro-month gift link |
| `{{pro_expires_at}}`       | when that gift link expires           |

(The admin-service/UI siblings on this branch own the rendering; this list
is the placeholder contract.)

### Env keys (`pagepocket/.env`, 0600 — never committed)

| Key                                     | Set by                                          | Notes                                                                                                                 |
| --------------------------------------- | ----------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `MAIL_INGEST_TOKEN`                     | `setup-mail-inbox.sh` (reuse-on-rerun)          | == worker secret `INGEST_TOKEN`; the only auth on the ingest endpoint                                                 |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` | **operator**                                    | outbound SMTP endpoint — Cloudflare reference: `smtp.mx.cloudflare.net`, `465`, user literally `api_token` (§2 table) |
| `SMTP_PASSWORD`                         | **owner-provided** (never generated by scripts) | Cloudflare API token with "Email Sending: Edit"; `setup-mail-inbox.sh` WARNS loudly when it is missing                |
| `MAIL_FROM`                             | **operator**                                    | outbound From address, `hello@pagepocket.app`                                                                         |

Outbound reuses the SAME `SMTP_*` keys as the auth-service mailer (§2) —
one set of credentials for both senders. Sending-domain onboarding
(Compute → Email Service → Email Sending → Onboard Domain) is required
once for `pagepocket.app`; note Workers Free plan limits sending to
verified destination addresses — check plan before relying on arbitrary
recipients (worker README, architecture note).

Worker-side names differ by design: `INGEST_URL` / `MAIL_TO` (vars) and
`INGEST_TOKEN` (secret) — exact mapping table in
`scripts/prod/cloudflare/email-worker/README.md`. `SMTP_*` changes are
read by admin-service at startup → restart admin-service after ANY change
(`docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
admin-service`).

### Deploy checklist (ordered)

0. Precondition: admin-service (with `POST /api/admin/mail/ingest` +
   the outbound SMTP mailer) is deployed — backend change.
1. **siim, no sudo** — `bash scripts/prod/create-mail-db.sh` (dry-run,
   review) → `--yes`: `mail_db.emails` + `mail_db.email_templates` (incl.
   the INSERT IGNORE "Google login switch" seed) + grant convergence (incl.
   the rolled-back INSERT/UPDATE/SELECT probe, the rolled-back templates
   INSERT+DELETE probe and the DELETE-denied probe). **Then
   `bash scripts/prod/verify-admin-grants.sh` (expect zero drift) +
   `bash scripts/prod/smoke-admin.sh` (expect all checks 200, exit 0)** —
   the grant step is not done until both pass (§19a rule 1).
2. **siim, no sudo** — `bash scripts/prod/setup-mail-inbox.sh` (dry-run) →
   `--yes`: writes the ingest token into `pagepocket/.env` (0600, backed
   up); heed its loud WARNING if `SMTP_PASSWORD` is still missing.
3. **Cloudflare (operator, per the worker README)** — Email Routing
   onboarding for `pagepocket.app` (auto MX/SPF/DKIM records), deploy
   `pagepocket-mail-worker`, `wrangler secret put` INGEST_TOKEN (paste the
   env value), routing rule `hello@pagepocket.app` → worker. (Sending-domain
   onboarding — see the env-key section above — is required once too, for
   the outbound SMTP path.)
4. **siim** — ensure `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` /
   `SMTP_PASSWORD` (owner-provided) + `MAIL_FROM=hello@pagepocket.app` in
   `pagepocket/.env`, then **restart admin-service**
   (`docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
admin-service`; siim runs docker, no sudo). Skip if already set — but
   repeat on ANY change to those keys (they are read at startup).
5. **sudo** — vhost edit: add the exact-match ingest location below to the
   LIVE `/etc/nginx/sites-available/admin.pagepocket.app` (repo file is
   reference-only), then `sudo nginx -t && sudo systemctl reload nginx`.
6. Probes (below) + record results.

### The nginx snippet for the LIVE vhost (sudo edit)

Add inside the existing `server {}` for admin.pagepocket.app, ABOVE the
`location /api/` block:

```nginx
    # §19 mail ingest — Cloudflare worker → admin-service. Basic auth OFF
    # for this path ONLY (a Worker cannot do the interactive basic-auth
    # handshake); NOT open: admin-service authenticates by the
    # X-Mail-Ingest-Token header (pagepocket/.env MAIL_INGEST_TOKEN), and
    # the §1b Cloudflare gate still applies. No X-Admin-Token here.
    location = /api/admin/mail/ingest {
        auth_basic off;
        proxy_pass http://127.0.0.1:8091;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        include snippets/header-overwrites.conf;   # REQUIRED re-include (inheritance caveat)
    }
```

Everything else in the vhost (basic auth, X-Admin-Token include, static UI)
stays untouched. The header-overwrites re-include is mandatory —
`proxy_set_header Host` drops the inherited headers (see the INHERITANCE
CAVEAT comment in `site-admin-example.conf`).

### Probes / verification

```bash
# 1) ingest auth (through Cloudflare, no basic-auth creds):
curl -si https://admin.pagepocket.app/api/admin/mail/ingest -H 'content-type: application/json' -d '{"from":"a@b.c","to":"hello@pagepocket.app"}'
# EXPECT: 401 (missing X-Mail-Ingest-Token) — basic-auth OFF but NOT open
curl -si https://admin.pagepocket.app/api/admin/mail/ingest -H 'X-Mail-Ingest-Token: wrong' -H 'content-type: application/json' -d '{"from":"a@b.c","to":"hello@pagepocket.app"}'
# EXPECT: 401 (wrong token)
# 2) ingest happy path (correct token from pagepocket/.env):
curl -si https://admin.pagepocket.app/api/admin/mail/ingest \
  -H "X-Mail-Ingest-Token: $(grep -E '^MAIL_INGEST_TOKEN=' pagepocket/.env | cut -d= -f2-)" \
  -H 'content-type: application/json' \
  -d '{"from":"probe@example.com","to":"hello@pagepocket.app","subject":"probe","text":"probe","message_id":"probe-delete-me"}'
# EXPECT: 200/2xx JSON; a mail_db row appears (clean up: that row is
# identifiable by message_id probe-delete-me)
# 3) worker probe + SMTP auth probe (outbound is backend → SMTP direct,
#    NO relay — the worker answers only /healthz, everything else 404):
curl -s https://pagepocket-mail-worker.<account>.workers.dev/healthz    # EXPECT: {"ok":true}
curl -si https://pagepocket-mail-worker.<account>.workers.dev/send -H 'content-type: application/json' -d '{}'
# EXPECT: 404 {"error":"not found"} (inbound-only worker; no relay route)
python3 - <<'PY'   # SMTP auth probe — credentials from pagepocket/.env
import smtplib, ssl
env = dict(l.split("=", 1) for l in open("pagepocket/.env") if "=" in l and not l.startswith("#"))
with smtplib.SMTP_SSL(env.get("SMTP_HOST", "smtp.mx.cloudflare.net"),
                      int(env.get("SMTP_PORT", "465")),
                      context=ssl.create_default_context(), timeout=10) as s:
    s.login(env["SMTP_USER"], env["SMTP_PASSWORD"])
    print("SMTP auth OK")
PY
# EXPECT: "SMTP auth OK" (Free-plan caveat: sending limited to verified
# destination addresses — see the env-key section + worker README)
# 4) end-to-end inbound: personal mailbox → hello@pagepocket.app → row in
#    mail_db.emails (direction='in') + unread badge on admin.pagepocket.app
# 5) end-to-end outbound: dashboard compose/reply → REAL send by the
#    backend over SMTP → direction='out' row → delivery (check spam
#    folder); SPF/DKIM/DMARC = pass (worker README step 5)
# 6) regression: dashboard UI + /api/admin/* still basic-auth protected:
curl -sI https://admin.pagepocket.app/          # EXPECT: 401 (no creds)
curl -sI https://admin.pagepocket.app/api/admin/overview   # EXPECT: 401
```

### Rollback

1. **Inbound off**: Cloudflare → Email Routing → Routing Rules → delete the
   `hello` rule (senders bounce at Cloudflare's MX). Worker README has the
   detail + optional domain offboarding.
2. **Outbound off (backend keeps running)**: remove/disable the `SMTP_*`
   keys in `pagepocket/.env` → restart admin-service (they are read at
   startup, so removal needs the same recreate; without `SMTP_HOST` the
   mailer is log-only per its own docs — §2).
3. Optional: `npx wrangler delete` (worker + its secret), revert the vhost
   edit (`sudo nginx -t` + reload), drop the `MAIL_INGEST_TOKEN` key from
   `pagepocket/.env` (inert if left).
4. `mail_db` is untouched by all of the above; `DROP DATABASE mail_db;`
   only if decommissioning the feature entirely (data loss), and
   `REVOKE SELECT, INSERT, UPDATE ON mail_db.*; REVOKE DELETE ON
mail_db.email_templates FROM 'pagepocket_admin'@'%';` — but note the
   lib's canonical set still contains the mail grants, so decommissioning
   also means removing them from `lib-admin-grants.sh` + the CI pinned set
   in the same change (§19a rule 2); then `create-admin-db-user.sh --yes`
   - `verify-admin-grants.sh`.

## 19a. Admin DB grant convergence (harden-admin-grants)

The admin dashboard DB user `pagepocket_admin`@`'%'` has ONE canonical
privilege set, defined in `scripts/prod/lib-admin-grants.sh` and sourced by
the three scripts that provision it. Production holds exactly these 9 grants:

| Object                          | Privileges           | Used for                                                                                                   |
| ------------------------------- | -------------------- | ---------------------------------------------------------------------------------------------------------- |
| `mail_db.*` (schema-level)      | SELECT,INSERT,UPDATE | mail inbox read/ingest/send, mark-read, templates                                                          |
| `auth_db.users`                 | SELECT               | user list/detail                                                                                           |
| `auth_db.refresh_tokens`        | SELECT               | user detail                                                                                                |
| `archive_db.pages`              | SELECT               | pages, stored bytes                                                                                        |
| `archive_db.user_quotas`        | SELECT               | quota fields                                                                                               |
| `archive_db.quota_reservations` | SELECT               | pending-reservation fields (§8b)                                                                           |
| `auth_db.migration_tokens`      | SELECT,INSERT,UPDATE | one-time Google migration links (§18a)                                                                     |
| `auth_db.pro_grant_tokens`      | SELECT,INSERT,UPDATE | free-Pro-month gift links                                                                                  |
| `mail_db.email_templates`       | DELETE               | template deletion (the ONLY table-level mail grant — the schema grant already covers SELECT/INSERT/UPDATE) |

**Rules.** (1) Any REVOKE-first grant script — `create-admin-db-user.sh`,
`rotate-db-users.sh`, `create-mail-db.sh` — is a **privilege-destructuring
operation**: it REVOKEs ALL and re-grants only the lib's set, so it strips
every privilege the set lacks. Every run therefore goes: dry-run (review
the printed grant summary) → `--yes` → `bash scripts/prod/verify-admin-grants.sh`
(expect zero drift) → `bash scripts/prod/smoke-admin.sh` (expect all checks
200, exit 0); the run is not done until both pass (each script prints this
as its `NEXT:` line). (2) Any new DB table the admin user needs ships **in
the same change as the grant-list update** — one line in
`scripts/prod/lib-admin-grants.sh` plus the pinned set in
`pagepocket/tests/test_admin_grant_scripts.py` (CI fails until both agree);
per-script grant lists must never be re-introduced, and a route rename in
admin-service must update `smoke-admin.sh` in the same change.
Rationale — the **2026-12-21 incident**: a `create-admin-db-user.sh --yes`
re-run whose own list predated the mail feature stripped every `mail_db`
grant; every admin mail endpoint returned a bare 500 while the
`/api/admin/users` probe passed, so nobody noticed.

Layers that now catch it:

- **CI** (`make test` → `pagepocket/tests/test_admin_grant_scripts.py`): runs
  each script's side-effect-free `--print-grants` and fails if any emitted
  set differs from the lib, the lib differs from the pinned set, a script
  keeps a private list, or any other `scripts/prod/` script re-grants the
  admin user.
- **Host, read-only** (`verify-admin-grants.sh`): live `SHOW GRANTS` vs the
  lib, lists MISSING/EXTRA, exit non-zero on drift / missing user /
  unparseable output. Run after every grant-script run and every backend
  deploy (§4, `docs/RELEASE_CHECKLIST.md`).
- **Host, GET-only** (`smoke-admin.sh`): every admin read surface + quota
  fields; zero users/templates → SKIP + WARNING + exit 2 (`INCOMPLETE`),
  never a silent pass.
- **Runtime**: admin-service answers a MySQL permission denial (errno
  1142/1143/1044) with a JSON 500 `{"error":"admin_grant_missing","table",
"privilege","hint"}` and logs one ERROR line starting with
  `admin_grant_missing` (`docker compose logs admin-service | grep
admin_grant_missing`); the dashboard shows the hint — "admin DB user
  missing grants — run scripts/prod/create-admin-db-user.sh --yes on the
  host" — instead of `Internal Server Error`.

Fix for drift or an `admin_grant_missing` error:
`bash scripts/prod/create-admin-db-user.sh` (dry-run) → `--yes` →
`verify-admin-grants.sh` → `smoke-admin.sh`. Note: until the first
converging run after this change, a host where `create-mail-db.sh` ran last
shows the redundant table-level `SELECT,INSERT,UPDATE` on
`mail_db.email_templates` as EXTRA — effective privileges are unchanged;
converging removes it.

`pagepocket/init-users.sh` (fresh-datadir bootstrap) intentionally grants a
different, schema-wide read-only set (table-level grants fail before the
tables exist) and is outside this rule; run `create-admin-db-user.sh` after
any fresh bootstrap to converge.

### Deploy record — 2026-12-22 (harden-admin-grants + extension 5.1.0.3 privacy page, `6527bb2`)

- Deploy: push of `pagepocket` 6527bb2 → CI run 51029542331 green → Deploy
  run 51029542529 green (deploy-backend + deploy-frontend). Host HEAD and
  `.deploy/last-good-sha` = 6527bb2; all pagepocket containers healthy;
  `GET :8090/api/v1/health` → `status:ok`, rate_limiter ok; `:3000` 200;
  `frontend-current` → `frontend-releases/6527bb2…`.
- Pre-converge (read-only, as deployed): `verify-admin-grants.sh` →
  `canonical pairs: 15 live pairs: 15`, `VERDICT: OK — zero drift`, exit 0
  (no redundant table-level grant on `mail_db.email_templates` present —
  nothing EXTRA). `smoke-admin.sh` → 9 PASS / 0 fail / 0 skip
  (users 530 rows, user detail/pages/emails, mail, templates,
  template-detail), `VERDICT: PASS`, exit 0.
- Convergence proof: `create-admin-db-user.sh` dry-run (plan printed,
  nothing changed) → `--yes` → `RESULT: OK` (SHOW GRANTS = the 9 lib
  grants; probe: SELECT ok incl. mail_db, link-table INSERT+UPDATE ok and
  rolled back, users UPDATE denied; env backup `.env.bak-20261222_111352`)
  → `verify-admin-grants.sh` zero drift, exit 0 → `smoke-admin.sh` 9/9
  PASS, exit 0. The 2026-12-21 failure mode (re-run strips mail_db) did
  not recur.
- Static UI: `rsync -rc --delete --chmod=D755,F644 scripts/prod/admin-page/
/var/www/admin.pagepocket.app/` run as siim (the dir is siim-owned, so no
  sudo was needed); `app.js` sha256 matches the repo copy (6d3b1771…).
  That command also published `error-message.test.mjs`; it was deleted from
  the host the same day, and the command is now
  `rsync -rc --delete --delete-excluded --exclude '*.test.*' --chmod=D755,F644
  scripts/prod/admin-page/ /var/www/admin.pagepocket.app/`.
