# Production Operations Runbook — PagePocket + extension monolith

Host: `185.213.25.5` (Contabo), checkout: `/var/www/Web-Downloader-Extension`
(branch `pagepocket` = production trunk). Everything below is runnable from
this repo — **prod is only ever mutated by running these scripts / the deploy
workflow, never ad-hoc.**

## 1. Routing contract (spike, 2026-10-15 — authoritative topology)

| Public name             | Path                                                                                                                                                          | Backend                                           |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------- |
| `server.pagepocket.app` | Cloudflare (proxied) → nginx :443 (`/etc/nginx/sites-enabled/server.pagepocket.app`) → `127.0.0.1:8000`                                                       | monolith (`server-app-1`)                         |
| `pagepocket.app`        | Cloudflare → nginx :443 → `127.0.0.1:3000`                                                                                                                    | Next.js frontend (plain `next start`, **no pm2**) |
| `app.pagepocket.app`    | falls through to the same frontend via nginx's implicit default-server block (works by accident — one explicit `server_name` block would make it intentional) | Next.js frontend                                  |
| (none)                  | gateway `127.0.0.1:8090` — **no public hostname**; nginx does not front it today                                                                              | pagepocket api-gateway                            |

Header provenance:

- `X-Forwarded-For` / `X-Forwarded-Proto` / `X-Real-IP` / `Host` are set by **nginx**.
- `CF-Connecting-IP` is set by the **Cloudflare edge** (real client IP — this is
  what the gateway rate limiter keys on).
- Reaching :8000/:8090 directly (not through the proxy) means **every
  forwarding header is client-supplied and spoofable** — that is the rationale
  for 5.11's loopback-only port bindings (below).

Ports that USED to be open to the internet (external probe, spike finding c):
`33060` (monolith MySQL, root credential committed!), `8000`, `8090`. After
the 5.11 compose changes all three are loopback-only/unpublished; the
first deploy that lands them closes the exposure.

Health endpoints (both **GET only** — the monolith returns 405 for HEAD):

- monolith `GET http://127.0.0.1:8000/api/v1/health` → `{"status":"ok","mysql":"ok",...}`
- gateway `GET http://127.0.0.1:8090/api/v1/health` → `{"status":"ok","api_version":"v1","rate_limiter":"ok"}`

## 2. Environment files the host must have BEFORE the first hardened deploy

`pagepocket/.env` (0600):

| Variable                                                                                                        | Required?                                                       | Notes                                                                                                                                                                                                                                                                                  |
| --------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `REDIS_PASSWORD`                                                                                                | **REQUIRED** — prod compose refuses to render without it (5.10) | generate: `openssl rand -hex 24`; or run `scripts/prod/roll-redis-password.sh`                                                                                                                                                                                                         |
| `JWT_SECRET`                                                                                                    | REQUIRED in practice                                            | gateway refuses to boot in prod with unset/dev-default (4.6); already differs from the default per the spike                                                                                                                                                                           |
| `MYSQL_ROOT_PASSWORD`                                                                                           | REQUIRED by 5.12                                                | rotated off the committed default by `scripts/prod/rotate-credentials.sh`                                                                                                                                                                                                              |
| `CORS_ALLOW_ORIGINS`                                                                                            | optional                                                        | default `https://pagepocket.app,https://app.pagepocket.app`; append published `chrome-extension://` origins                                                                                                                                                                            |
| `TRUSTED_PROXIES`                                                                                               | optional (NARROWED default in compose)                          | default `172.18.0.1,172.17.0.1` — only the docker bridge gateway IPs a host→`127.0.0.1:8090` connection can be source-NATed to (nginx AND the host-side Next.js server both traverse docker-proxy). Verify the actual value on the host (see §TRUSTED_PROXIES rollout) and set it here |
| `BASE_URL`                                                                                                      | **REQUIRED** (share arming, 4.8)                                | prod overlay refuses to render without it; the share-service fail-fast now actually runs (`ENVIRONMENT=production` is armed). Expected: `https://pagepocket.app` — confirm the public short-link host before the deploy                                                                |
| `DB_PASSWORD_AUTH` / `DB_PASSWORD_ARCHIVE` / `DB_PASSWORD_LIBRARY` / `DB_PASSWORD_SEARCH` / `DB_PASSWORD_SHARE` | **REQUIRED** (D12/2.16)                                         | prod overlay refuses to render without them; the scoped users `pagepocket_<svc>` are created/rotated by `scripts/prod/rotate-db-users.sh`, which generates + writes these. Run it BEFORE the first deploy carrying the overlay (the render fails fast otherwise)                       |
| `MAX_UPLOAD_BYTES`                                                                                              | optional                                                        | default `268435456` (256 MB, matching the gRPC limit)                                                                                                                                                                                                                                  |
| `MAX_INGEST_ASSETS`                                                                                             | optional                                                        | default `200` — per-ingest asset-count cap (D2)                                                                                                                                                                                                                                        |
| `GATEWAY_WORKERS`                                                                                               | optional                                                        | default `2` — uvicorn workers for the gateway (D1); Redis-backed limiter makes multi-worker safe                                                                                                                                                                                       |
| `R2_*`                                                                                                          | as before                                                       | unchanged                                                                                                                                                                                                                                                                              |

`server/.env` (0600) — new interpolated keys (5.12):

| Variable                        | Required?        | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ------------------------------- | ---------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `MYSQL_ROOT_PASSWORD`           | REQUIRED by 5.12 | legacy default `root_password` remains only as a dev fallback                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `MYSQL_USER` / `MYSQL_PASSWORD` | REQUIRED by 5.12 | feed `MYSQL_CONNECTION_STRING` + the db container                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `TRUST_PROXY`                   | REQUIRED in prod | `true` — REQUIRED for TWO reasons behind nginx: (1) without it `download_url` is built from uvicorn's http scheme behind the proxy → the extension rejects the download; (2) without it the per-IP **registration** limiter keys every client by the nginx peer address, so all registrants share the proxy's single 5/min bucket (shared-bucket collapse → mass registration 429s). The monolith logs a rate-limited WARNING when requests carry `X-Forwarded-For` while `TRUST_PROXY` is off — treat it as a prod-config alarm |

`TRUST_PROXY` and the registration limiter: the per-IP registration
throttle (5/min) is keyed by `get_client_ip` — the peer address unless
`TRUST_PROXY=true`. Production binds `127.0.0.1:8000` behind nginx, so
with `TRUST_PROXY` unset every registrant's key is the nginx hop address:
all clients collapse into ONE bucket and a handful of registrations 429
everyone. Verify `TRUST_PROXY=true` in `server/.env` on the host as part
of the pre-deploy env checklist (both for `download_url` and for
registration limiting).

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
   docker compose -f docker-compose.yml build app
   docker compose -f docker-compose.yml run --rm app alembic upgrade head
   docker compose -f docker-compose.yml up -d
   ```
   The new compose attaches the confinement network (`pagepocket-monolith`)
   and the mTLS env is compose-provided — no new server/.env keys needed.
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
   instead of the default `/var/backups/mysql` — creating the latter needs
   sudo; the home path needs nothing. Run the drill with the same env:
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
    rebuilds stay deliberate, operator-driven acts (see §10).

### Restore-drill log (spec: recorded evidence)

- **2026-10-16 17:35 UTC** — first drill after D13/4.1 fix. `--db auth_db --yes`.
  Backup: auth_db_20261016_173523.sql.gz (post-rotation, post-hardening deploy).
  Result: DRILL VERIFIED — all tables + row counts match; alembic_version row
  matches; **canary: marker row present in scratch, ABSENT from source** (restore
  targeted scratch only). Scratch dropped. Operator: coordinator agent.

| Date                                          | Backup used | DB  | Result | Canary evidence |
| --------------------------------------------- | ----------- | --- | ------ | --------------- |
| _(pending — execute step 10 and record here)_ |             |     |        |                 |

## 4. Regular deploy flow (backend)

> **Atomicity rule (learned 2026-10-16):** a commit that touches ONLY backend
> paths deploys ONLY the backend — the frontend keeps its last build. The new
> frontend assumes the new gateway and vice-versa (share-validate schema,
> by-id viewer route), so **pair backend+frontend changes in one push, or
> hand-deploy the frontend immediately after** (`pagepocket/frontend`:
> build in a staging copy, stop the server, `pnpm install --frozen-lockfile`,
> `mv .next .next.bak-$(date +%s)`, move the staged `.next` in, restart
> `next start -H 127.0.0.1`, `curl` :3000 — mirror of `deploy-frontend`).

`git push origin pagepocket` → CI (same SHA) must be green → `deploy.yml`:

1. `git fetch origin` on the host, then **SHA pinning (D13/4.2)**: the job
   aborts unless `git rev-parse origin/pagepocket` equals the gated
   `DEPLOY_SHA` (a newer commit landing mid-queue is NOT shipped — re-run
   the deploy for the newer SHA), then `git reset --hard "$DEPLOY_SHA"`.
   The host tree is therefore always EXACTLY the commit CI gated.
2. `docker compose -f docker-compose.yml -f docker-compose.prod.yml build <services>`
3. `up -d --no-deps mysql redis` (idempotent)
4. per service: `docker compose run --rm --no-deps <svc> python -m alembic -c /app/alembic.ini upgrade head`
   — **Alembic is the single authoritative schema mechanism** (5.6);
   `AUTO_CREATE=false` in prod means implicit `create_all` can never shape prod.
5. recreate services + `archive-maintenance`
6. `up -d --no-deps api-gateway` + `restart api-gateway`
   (**gotcha:** stale gRPC channels to recreated services — the restart
   re-dials; do not skip it)
7. poll `GET http://127.0.0.1:8090/api/v1/health` 30×2s — non-200 fails the job

Frontend deploys are CI-gated too (D13/4.3): `deploy-frontend` needs the
same always-on `ci-gate` job, so a frontend-only push can no longer ship
with red or missing CI.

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
docker compose up -d --no-deps --force-recreate app

# 2. verify ALLOWED services resolve and connect
docker exec server-app-1 python -c "import socket;socket.create_connection(('archive-service',50052),timeout=3);print('archive OK')"
docker exec server-app-1 python -c "import socket;socket.create_connection(('auth-service',50051),timeout=3);print('auth OK')"

# 3. verify FOREIGN services are unreachable (all three must FAIL)
docker exec server-app-1 python -c "import socket;socket.getaddrinfo('search-service',50054)" && echo "LEAK: search resolvable" || echo "search blocked OK"
docker exec server-app-1 python -c "import socket;socket.getaddrinfo('library-service',50053)" && echo "LEAK: library resolvable" || echo "library blocked OK"
docker exec server-app-1 python -c "import socket;socket.getaddrinfo('share-service',50055)" && echo "LEAK: share resolvable" || echo "share blocked OK"

# 4. regression check: monolith + its own db + frontend still healthy
curl -s http://127.0.0.1:8000/api/v1/health | grep '"mysql":"ok"'
```

Rollback: `cd server && git checkout <previous-commit> -- docker-compose.yml
&& docker compose up -d --no-deps --force-recreate app` (or revert the
commit and recreate) — the monolith rejoins `pagepocket_default`.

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

## 9. Certificates (spike finding b — read before touching certs)

- **Host PKI is authoritative.** Live certs (repo `pagepocket/certs/` is a
  STALE copy) expire **Jun 7 2036**; two different CAs exist between the
  repo set and the host set — never "sync" the repo set to prod.
- The only cert on a sub-year horizon on the host: `extension-client.pem`
  (May 2027) — legacy naming; the monolith actually mounts
  `extension-server-key.pem`/`extension-server.pem`.
- **Rootless containers (4.9) read these files as uid 999 (`app`)**: the
  host copies must be readable beyond root (e.g. `chmod 0644` on `*.pem`)
  or the services come up unable to load their identity — see §10.
- `make certs` (7.3-fixed) generates the canonical `extension-server-*`
  names **for local dev only**. Regenerated local certs must NEVER be copied
  to prod — that would break every service's mTLS identity at once. Real
  rotation (7.4, only if ever needed before 2036) happens ON the host, in a
  coordinated sequence: CA → service certs → api-gateway → monolith client
  cert, recreating the stack once.

## 10. Rollback notes

- **Backend services:** `git reset --hard <previous-commit>` on the host,
  then re-run the deploy sequence (build → alembic → up → gateway restart →
  health gate). Images are content-addressed by build; the previous commit
  rebuilds the previous behavior. If only the gateway is unhealthy:
  `docker compose ... up -d --no-deps --force-recreate api-gateway` after
  reverting the offending commit.
- **Alembic:** deploys only ever run `upgrade head`; a rollback that needs a
  downgrade must be deliberate (`alembic downgrade -1` per service) — never
  automatic.
- **Frontend:** `deploy-frontend` builds in a staging copy
  (`/var/www/Web-Downloader-Extension/.frontend-build`) while the old build
  keeps serving; a failed build leaves the live `.next` untouched. Only after
  a successful build is the PREVIOUS live build moved to the single
  `.next.bak-<ts>` (older backups dropped at that moment) and the new `.next`
  swapped in. If the post-restart health check fails the job rolls back
  automatically (failed build kept as `.next.failed`). Manual rollback =
  `rm -rf .next && mv .next.bak-<ts> .next` + restart (`nohup npm run start --
-H 127.0.0.1 > next.log 2>&1 &`, or pm2 if it ever returns). Note:
  `node_modules` is not rolled back (it tracks the new lockfile). The
  frontend binds to **127.0.0.1 only** (nginx is the sole public entry).
- **Redis password:** `pagepocket/.env.bak-<ts>` + re-run
  `roll-redis-password.sh --password "<old>"`.
- **MySQL credentials:** `server/.env.bak-<ts>` / `pagepocket/.env.bak-<ts>`
  - ALTER USER back + recreate (see the summary output of
    `rotate-credentials.sh`).
- **DB users (D12/2.16):** `pagepocket/.env.bak-<ts>` holds the pre-run
  `DB_PASSWORD_*`; restore it, re-run `rotate-db-users.sh --yes` (re-grants
  - rotates back to those values), and the services come up as before.
- **Rootless containers (4.9):** service images run as user `app` (uid 999).
  If a recreated service cannot read its mTLS material, the mounted
  `pagepocket/certs/*.pem` are too restrictive on the host — make them
  group/other-readable (`chmod 0644 pagepocket/certs/*.pem`; the directory
  is loopback-mounted only) and recreate. Rolling back to root containers =
  rebuild from a pre-4.9 commit.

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
- [ ] Make the mounted mTLS material readable by the rootless service
      containers (`chmod 0644 pagepocket/certs/*.pem` on the host — §10)
- [ ] Cert expiry work is NOT needed (valid to 2036); the `make certs` rename
      (7.3) only affects local dev naming — no coordinated prod cert change
      required for this change
- [ ] First monolith redeploy (~4 months of accumulated commits) — schedule
      and smoke-test deliberately; nothing deploys it automatically
- [ ] Deploy-gate runs `git reset --hard origin/pagepocket` on the host —
      confirmed safe (tree clean apart from untracked `pagepocket/frontend/
.next.bak-*` and `next.log`)

## 12. Script inventory (`scripts/prod/`)

| Script                        | Purpose                                                                                                                                                                                                                                                                                                                                                                                |
| ----------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `backup-mysql.sh`             | nightly per-DB `--single-transaction` dumps (5 pagepocket DBs + monolith) → `BACKUP_DIR` (default `/var/backups/mysql`; **prod uses `/home/siim/backups/mysql`** — user decision 2026-10-16, no sudo), log + freshness marker, 14-day pruning, optional rclone off-host copy. Dumps carry NO `CREATE DATABASE`/`USE` (D13/4.1) — restores must target an explicitly created scratch DB |
| `restore-drill.sh`            | restore a backup into `<db>_drill_<ts>` (explicitly CREATEd), verify row counts vs source, run the scratch-only canary (marker row asserted ABSENT from the source DB), drop scratch (dry-run by default)                                                                                                                                                                              |
| `rotate-credentials.sh`       | generate + install MySQL credentials in host env files, ALTER USER in both containers, scoped recreates, health verification (dry-run by default)                                                                                                                                                                                                                                      |
| `rotate-db-users.sh`          | create/rotate the per-service least-privilege users (`pagepocket_<svc>` → own schema only), write `DB_PASSWORD_*` into `pagepocket/.env`, cutover recreate + health verification (dry-run by default; D12/2.16)                                                                                                                                                                        |
| `roll-redis-password.sh`      | set `REDIS_PASSWORD`, coordinated redis-first rolling restart, AUTH + health verification (dry-run by default)                                                                                                                                                                                                                                                                         |
| `archive-maintenance/loop.py` | the 5.9 sidecar loop (RetryPendingIndexing / SweepOrphanR2Objects over mTLS)                                                                                                                                                                                                                                                                                                           |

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
  `pp_refresh` → middleware passes through by design → SSR `listPages` in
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
  `nohup next start` restart (no pm2-managed process on host — pm2 branch
  in deploy.yml is a dormant fallback), so no manual restart was needed.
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
- Probes: `/api/v1/health` → `{"status":"ok","mysql":"ok"}`;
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
- **Final supervision (same day, user-approved): systemd user unit.** The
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
