## Why

The 2026-12 deploy-pipeline review found that the CI-gated deploy can still ship untested frontend code, that neither deploy path can actually roll back what it changed (frontend `node_modules`, backend schema), and that the monolith (`server/`) has no automated or checklisted release path at all. A further set of low-severity supply-chain, toolchain, secrets-default and repo-hygiene gaps make releases less reproducible than the existing `deployment-routing` spec promises.

Verified findings (all on branch `security-audit-fixes`):

1. **HIGH** — `.github/workflows/deploy.yml:253-259`: `deploy-frontend` has `if: !cancelled() && needs.changes.outputs.frontend == 'true' && (deploy-backend success || skipped)`. When `ci-gate` fails, `deploy-backend` is _skipped_; `!cancelled()` replaces the implicit `success()` check on `needs`, so the frontend job **runs and deploys despite red/missing CI**. This violates the existing "Frontend Deploys Are CI-Gated" requirement.
2. **MEDIUM** — frontend rollback (`deploy.yml:354-392`) restores the old `.next` but `pnpm install --frozen-lockfile` (`:358`) already moved the live `node_modules` to the new lockfile (this release bumps Next `16.2.4 → 16.4.6`, commit `7885584`); the rollback comment at `:375-376` and `scripts/prod/README.md:381-382` acknowledge it. The health check (`:344-353`) only requires `GET /` to answer 2xx/3xx — a redirect or static shell passes even if API-backed routes are broken.
3. **MEDIUM** — backend deploy (`deploy.yml:209-235`) runs `alembic upgrade head` for every service before recreating containers, with no pre-migration backup and no rollback ("rolling forward is NOT automatic", `:232`); `scripts/prod/README.md:371-373` makes downgrades manual-only. Migrations are not required to be backward-compatible with the previous release.
4. **MEDIUM** — monolith `server/` changes are never deployed by CI (`scripts/prod/README.md:174-176`, "Nothing deploys the monolith automatically"; deploy path filters `deploy.yml:39-66` do not include `server/**`). This release needs `server/Dockerfile:18-22` uid/gid `10001` bind-mount `chown` and monolith Alembic `009_client_api_key_hash_only` (irreversible: plaintext keys NULLed; downgrade mints random keys) + `010_html_chunks_page_scroll_unique` — none of which is on any checklist.
5. **LOW** — first-party actions are tag-pinned, not SHA-pinned: `actions/checkout@v4` (`ci.yml:25,71,112,158,221`; `deploy.yml:30,120`), `actions/setup-node@v4` (`ci.yml:75,116`; `deploy.yml:122`), `actions/setup-python@v5` (`ci.yml:160,223`), `actions/upload-artifact@v4` (`ci.yml:94`; `deploy.yml:137`). Third-party actions are already SHA-pinned.
6. **LOW** — `grpcio-tools` pin drift: every service `requirements.txt` pins `grpcio-tools==1.84.0` (e.g. `pagepocket/services/auth-service/requirements.txt:8`), while `pagepocket/requirements-dev.txt:10` and `.github/workflows/ci.yml:170` pin `1.78.0` (stub-freshness guard).
7. **LOW** — repo hygiene: `zip_test/*.zip` (6 release zips, ~15 MB) tracked and not gitignored (`.gitignore:12` only ignores `zip`); empty junk files `pagepocket/frontend/frontend@0.1.0` and `pagepocket/frontend/next` tracked (shell-redirect artifacts); uncommitted openspec work in the tree.
8. **LOW** — `pagepocket/docker-compose.yml:26` defaults `MYSQL_ROOT_PASSWORD` to `pagepocket`; the prod overlay (`docker-compose.prod.yml:29-35`) does not override it with a `:?` required form despite its header (`:7`) claiming "no committed default may survive in prod". Dev-default `JWT_SECRET` (`docker-compose.yml:77,112,216`) is fail-fast-checked only by the gateway (`services/api-gateway/config.py:75-95`), not by auth-/archive-service which also receive it.
9. **Release checklist** — `public/manifest.json:5` is still `5.0.0.5`, the version live in the Chrome Web Store; the extension fixes on this branch need a version bump before packaging.

Additional findings from the read-only production check (2026-12-07, coordinator), cross-checked against the repo where possible:

10. **HIGH (live outage)** — the Next frontend runs as a bare `nohup npm run start` (`deploy.yml:338-341`, `scripts/prod/README.md:13` "no pm2") with no supervisor; it did not come back after the 2026-12-07 kernel reboot, so `pagepocket.app`/`app.pagepocket.app` returned 502 with nothing listening on :3000. Nothing checks frontend health after boot.
11. **MEDIUM** — the monolith container still runs as root on the host and host `server/storage` is `root:root 0755`; the new uid-10001 image (`server/Dockerfile:18-22`, bind mount `server/docker-compose.yml:32`) cannot write it until chowned (extends finding 4).
12. **MEDIUM** — on the host every `pagepocket/certs/*-key.pem` is `0644` (world-readable), and `ca-key.pem` lives in the `certs/` directory that is bind-mounted read-only into every mTLS container (`pagepocket/docker-compose.prod.yml:78,95,…,219`; `server/docker-compose.yml:34`), so any compromised service container can read the CA signing key and mint client/server certs.
13. **LOW/MEDIUM** — `server-db-1` (`server/docker-compose.yml` `db:`) and `archive-maintenance` (`pagepocket/docker-compose.prod.yml:206-219`) have no memory limit, and the host has no swap: one runaway process can OOM-kill unrelated containers.

Referenced, not duplicated: `/docs`, `/redoc`, `/openapi.json` returning 200 on prod → `harden-prod-api-surface`; nginx origin reachable directly at the host IP (no Cloudflare allow-list / `set_real_ip_from`) → `pagepocket-edge-and-share-fixes`.

## What Changes

- `deploy-frontend` requires `needs.ci-gate.result == 'success'` explicitly (fail-closed), alongside the existing backend-serialization condition.
- Frontend deploys become atomically reversible: build into a versioned release directory (own `node_modules` + `.next`) and switch a `current` symlink, or at minimum back up `node_modules` with `.next`; the health gate probes a real dynamic route and a frontend→gateway API path, not only `GET /`.
- Backend deploys take a per-DB pre-migration backup (`scripts/prod/backup-mysql.sh`) before `alembic upgrade head`, record the previous SHA, and the runbook gains a scripted rollback; migrations must follow expand/contract so release N-1 runs against schema N.
- Monolith release becomes explicit: a CI-triggered (or `workflow_dispatch`) monolith deploy job **or** a mandatory release checklist covering build, `chown 10001:10001` of bind mounts, pre-migration backup, `alembic upgrade head` (009/010 called out as irreversible), and health verification.
- All `actions/*` uses are SHA-pinned with a version comment (Dependabot/Renovate keeps them current).
- One `grpcio-tools` version across CI, `requirements-dev.txt` and service requirements; stubs regenerated with it.
- Repo hygiene: untrack `zip_test/` (+ gitignore), delete the two empty junk files, commit or discard pending openspec work.
- Prod compose requires `MYSQL_ROOT_PASSWORD` (`:?`), and every service that consumes `JWT_SECRET` fails fast on the dev default in production.
- The frontend runs under a systemd unit (`Restart=always`, `WantedBy=multi-user.target`, loopback bind) instead of `nohup`; deploys restart it via `systemctl`, and a post-deploy and post-boot health check (systemd timer or `ExecStartPost` probe + alert) verifies :3000.
- Monolith release checklist explicitly chowns `server/storage` to `10001:10001` (currently `root:root 0755`) before the first non-root image starts.
- mTLS private keys on the host are `0640` with a dedicated group the containers run with (`group_add`), and `ca-key.pem` is moved out of every container-mounted directory (offline/off-host or a root-only path).
- Memory limits for `server-db-1` and `archive-maintenance` (and a CI/compose-render check that every prod service has one); host swap decision documented.
- Release checklist includes bumping `public/manifest.json` version above the live store version.

Out of scope (covered elsewhere — do not duplicate): `dist.pem` history purge and CWS key rotation (`fix-key-leak-and-key-replay`); monolith `TRUST_PROXY` explicitness (`harden-login-security`); prod API surface incl. `/docs`, `/redoc`, `/openapi.json` (`harden-prod-api-surface`); Cloudflare-only origin / nginx allow-list (`pagepocket-edge-and-share-fixes`).

## Capabilities

### New Capabilities

- `production-runtime`: Host-level runtime guarantees for production — supervised frontend process that survives reboots with post-boot health verification, private-key file permissions and CA-key isolation, and memory limits for every production container.
- `release-process`: Release-time obligations outside the automated pipeline — monolith release checklist (or job), extension manifest version bump, repository hygiene for release artifacts, and toolchain/action pinning consistency.

### Modified Capabilities

- `deployment-routing`: **Frontend Deploys Are CI-Gated** gains an explicit gate-result condition and a "backend skipped because gate failed" scenario; **Post-deploy health checks** requires a real-route/API probe and a rollback that restores dependencies too; **One authoritative schema-migration mechanism** requires a pre-migration backup, a rollback procedure and backward-compatible (expand/contract) migrations. New requirement: production secrets have no committed defaults and every consumer fails fast.

## Impact

- **Host (user/sudo)**: systemd unit file `/etc/systemd/system/pagepocket-frontend.service`, health timer, `chown` of `server/storage`, cert file modes/groups and CA-key relocation, optional swap file.
- **Compose**: `server/docker-compose.yml` (`db` memory limit, cert mount narrowed), `pagepocket/docker-compose.prod.yml` (`archive-maintenance` memory limit, `group_add`, cert mounts exclude CA key).
- **CI/CD**: `.github/workflows/deploy.yml` (frontend `if:`, frontend release layout + health probe, backend pre-migration backup + previous-SHA record, optional monolith job), `.github/workflows/ci.yml` (SHA pins, grpcio-tools pin).
- **Ops**: `scripts/prod/README.md` (§4 deploy flow, §10 rollback, monolith release checklist), `scripts/prod/backup-mysql.sh` (callable pre-migration with a tag), host layout under `/var/www/Web-Downloader-Extension` for frontend releases (one-time migration on the host; sudo only if ownership changes).
- **Config**: `pagepocket/docker-compose.prod.yml`, `pagepocket/services/{auth,archive}-service` config fail-fast, `pagepocket/requirements-dev.txt`, `pagepocket/services/*/requirements.txt`, regenerated stubs in `pagepocket/shared/proto_generated/` if codegen output changes.
- **Repo**: `.gitignore`, removal of `zip_test/*.zip`, `pagepocket/frontend/frontend@0.1.0`, `pagepocket/frontend/next`; `public/manifest.json` version.
- **No runtime API change**; no user-visible behavior change except safer deploys.
