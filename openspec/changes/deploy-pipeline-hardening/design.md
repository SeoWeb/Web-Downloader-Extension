## Context

Production (Contabo, single host) is deployed by `.github/workflows/deploy.yml` on push to `pagepocket`: `changes` → `ci-gate` (polls ci.yml for the exact SHA) → `deploy-backend` (SSH: reset → build → mysql up → `alembic upgrade head` ×5 → recreate → gateway restart → `/api/v1/health`) → `deploy-frontend` (SSH: staged `pnpm build` → stop → live `pnpm install` → swap `.next` → start → `curl /`). The monolith (`server/`, `server.pagepocket.app`) is deployed by hand per `scripts/prod/README.md` §3 step 3b / §10. The frontend runs as a bare `nohup next start` with no supervisor (down after the 2026-12-07 reboot). mTLS keys on the host are world-readable and the CA key is mounted into every container; `server-db-1` and `archive-maintenance` have no memory limit and the host has no swap. Backups exist (`backup-mysql.sh`, nightly cron, restore drill) but are not wired into deploys.

The release on this branch (`security-audit-fixes`) is unusually risky: Next 16.2.4 → 16.4.6 (`pagepocket/frontend/package.json`), non-reversible monolith migration 009 (plaintext API keys NULLed), monolith container now runs as uid 10001 (`server/Dockerfile:18-22`), plus several gateway/auth-service behavior changes.

## Goals / Non-Goals

**Goals:**

- A red or missing CI run can never deploy any component.
- Every automated deploy can be reverted to the previous release in one step, including dependencies and (via backup) schema.
- Monolith releases follow a written, verifiable procedure (or an automated job), not memory.
- Reproducible toolchain: SHA-pinned actions, one codegen version.
- No committed secret default can reach production.

**Non-Goals:**

- Blue/green or multi-host deploys, container registry/image tagging overhaul.
- `dist.pem` history purge / CWS key rotation (`fix-key-leak-and-key-replay`).
- Monolith `TRUST_PROXY` fail-fast (`harden-login-security`).
- Cloudflare origin lockdown (`pagepocket-edge-and-share-fixes`).

## Decisions

### D1. Explicit gate result in `deploy-frontend.if`

Use `!cancelled() && needs.ci-gate.result == 'success' && needs.changes.outputs.frontend == 'true' && (needs.deploy-backend.result == 'success' || needs.deploy-backend.result == 'skipped')`. `!cancelled()` is still needed so a _skipped_ backend (no backend changes) does not skip the frontend, but the gate must be checked by value because `!cancelled()` disables the implicit all-needs-succeeded check. Alternative — drop `!cancelled()` and use `always()`: same problem, more permissive. Alternative — split into two workflows: unnecessary.

Add an actionlint/CI assertion (a small shell/yq check or a unit-style test over the YAML) that every job with an `ssh-action` step lists `ci-gate` in `needs` and references `needs.ci-gate.result == 'success'` when its `if:` contains a status function, so the regression cannot silently return.

### D2. Frontend: release directories + symlink swap

Layout: `pagepocket/frontend-releases/<sha>/` (full tree incl. `node_modules` and `.next`), `pagepocket/frontend-current -> frontend-releases/<sha>`; the start command runs from `frontend-current`. Deploy builds in a fresh release dir (`pnpm install --frozen-lockfile && pnpm build`), stops the server, `ln -sfn` swaps, starts, health-checks; on failure re-points the symlink to the previous release and restarts. Keep the last 2–3 releases. The pnpm store makes per-release `node_modules` cheap (hard links).
Alternative (minimal): keep the current in-place layout but `mv node_modules node_modules.bak-<ts>` next to `.next.bak-<ts>` and restore both on rollback — acceptable as an interim step, but the build-in-place `pnpm install` window while the server is stopped remains. Symlink layout chosen because it removes the stop→install window entirely and makes rollback O(1). `.env.production.local` and `next.log`/`logs/` live in a shared dir symlinked into each release.

Health probe (`health_frontend`): require (a) `GET /` 2xx/3xx, (b) a dynamic App Router page that renders server-side with no session (e.g. `/login` → 200 with expected marker text), and (c) a BFF route that reaches the gateway (e.g. `GET /api/session` → 200 JSON `{"authenticated":false}`), all against `127.0.0.1:3000`. This catches Next runtime/dep mismatches and BFF→gateway breakage that a cached `/` would hide.

### D3. Backend: pre-migration backup + recorded previous SHA + documented rollback

Before the alembic loop: `PREV_SHA=$(git rev-parse HEAD)` (before reset) written to `.deploy/last-good-sha`; run `scripts/prod/backup-mysql.sh` with a `--tag pre-deploy-<sha>` (new flag; same dump code, separate retention, skips rclone if not configured) for every DB whose alembic `current` differs from `heads`. Fail the deploy if the backup fails. Rollback runbook (`scripts/prod/README.md` §10) becomes: reset to `PREV_SHA` → build → (if schema is not backward compatible) restore the `pre-deploy-<sha>` dumps per affected DB → up → health. An optional `scripts/prod/rollback-backend.sh` automates the code half; DB restore stays operator-confirmed (destructive).
Expand/contract rule: a migration in release N MUST keep release N-1 working (add nullable columns/new tables first; drop/rename/tighten in a later release). Migrations that cannot comply (data-destructive like monolith 009) are flagged in the migration docstring with `IRREVERSIBLE:` and require the pre-migration backup plus a release-checklist sign-off. A CI lint greps new migration files for `drop_column`/`drop_table`/`alter_column(... nullable=False)` and requires either the marker or a reviewer override.
Alternative — automatic `alembic downgrade` on health failure: rejected; downgrades are rarely tested and 009's downgrade mints random keys (breaks every client).

### D4. Monolith: explicit release checklist first, CI job optional

Add `scripts/prod/README.md` §"Monolith release" checklist: (1) record `PREV_SHA`; (2) backup `downloader` DB (pre-migration tag); (3) `chown -R 10001:10001 server/storage` and ensure `pagepocket/certs` monolith client key is readable by 10001 (sudo → user step); (4) `docker compose build app`; (5) `alembic upgrade head` — 009 irreversible, 010 dedups `html_chunks` (verify row counts); (6) `up -d`; (7) health `GET https://server.pagepocket.app/api/v1/health` + a register/key round-trip; (8) record in the deploy log. A `deploy-monolith` job (`workflow_dispatch` only, CI-gated like the others, same SSH pinning) may automate steps 1,2,4–7 later; the `chown` stays a documented one-time sudo step. Path filter: add `server/**` to `deploy.yml` `changes` as a `monolith` output that, at minimum, emits a `::warning::` "monolith changed — manual release required" so it is never silently forgotten.

### D5. SHA-pin first-party actions

Pin `actions/checkout`, `actions/setup-node`, `actions/setup-python`, `actions/upload-artifact` to full commit SHAs with `# vX.Y.Z` comments, matching the existing third-party style. Add `.github/dependabot.yml` (`github-actions` ecosystem) if absent so pins are bumped by PR.

### D6. One grpcio-tools version

Pick one version for codegen and runtime tooling. Preferred: bump `requirements-dev.txt` and `ci.yml:170` to `1.84.0`, regenerate stubs (`pagepocket/shared/proto_generated/`), commit them, and keep the stub-freshness guard green. Alternative: drop `grpcio-tools` from service runtime `requirements.txt` entirely (services only need `grpcio` + `protobuf` at runtime) and keep a single dev pin — viable: as of this review no non-test module under `pagepocket/services` or `pagepocket/shared` imports `grpc_tools`. Either way, exactly one pinned version remains in the repo.

### D7. Secrets defaults

In `docker-compose.prod.yml` add `mysql.environment.MYSQL_ROOT_PASSWORD: ${MYSQL_ROOT_PASSWORD:?...}` (mirrors the `DB_PASSWORD_*` pattern). Move the `JWT_SECRET` dev-default rejection into `shared/jwt_utils.py` (import-time check when `ENVIRONMENT=production`) so auth-service and archive-service fail fast too, and give both `ENVIRONMENT: production` + `JWT_SECRET: ${JWT_SECRET:?...}` in the prod overlay.

### D8. Repo hygiene and release checklist

`git rm --cached zip_test/*.zip` + `.gitignore` entry `zip_test/`; `git rm` the two empty files; the history weight of the zips is accepted (or folded into the `fix-key-leak-and-key-replay` filter-repo run via an extra `--path zip_test` if the user wants — coordinate, do not run separately). Release checklist (`scripts/prod/README.md` or `docs/`): bump `public/manifest.json` `version` above the live CWS version (currently `5.0.0.5`), build, package, upload; commit or archive outstanding `openspec/changes/*` before tagging.

### D9. Frontend under systemd (supersedes nohup/pm2 branches)

Unit `/etc/systemd/system/pagepocket-frontend.service`: `User=siim`, `WorkingDirectory=/var/www/Web-Downloader-Extension/pagepocket/frontend-current` (D2 symlink; plain `pagepocket/frontend` until D2 lands), `Environment=NODE_ENV=production HOSTNAME=127.0.0.1 PORT=3000`, `ExecStart=` absolute node path (nvm is not loaded in systemd — pin a node binary path or install node system-wide), `Restart=always`, `RestartSec=5`, `WantedBy=multi-user.target`, logs to journald. Installing/enabling needs sudo → user step. The deploy script uses `sudo systemctl restart pagepocket-frontend` via a narrowly scoped sudoers rule (`siim ALL=(root) NOPASSWD: /bin/systemctl restart pagepocket-frontend, /bin/systemctl is-active pagepocket-frontend`) — the user creates it; without it the deploy fails closed with a clear message. The `pkill`/`nohup` fallback and the pm2 branch are removed (pm2 cluster mode is also a correctness hazard, see `pagepocket-edge-and-share-fixes`). `ecosystem.config.cjs` is deleted or marked dev-only.
Post-boot/periodic health: `pagepocket-frontend-health.timer` (every 2 min, `OnBootSec=2min`) runs the D2 three-probe script; on failure it `systemctl restart`s once and logs at `err` priority (hook for external alerting). Alternative — rely on Restart=always only: does not catch a running-but-broken process or a unit that is disabled. Alternative — external uptime monitor (e.g. Cloudflare health check / UptimeRobot): recommended in addition, out of repo scope.

### D10. Private-key permissions and CA-key isolation

Create group `pagepocket-certs` (gid fixed, e.g. 10002) on the host; `chown root:pagepocket-certs` + `chmod 0640` every `*-key.pem`, `0644` certs, directory `0750`. Containers that need a key get `group_add: ["10002"]` in compose (works for both root and uid-10001 processes). `ca-key.pem` is moved off the mounted directory — preferred: offline (encrypted, off-host backup) since certs are only minted at rotation; acceptable: `/root/pagepocket-ca/ca-key.pem` `0600 root`. The cert-generation script and runbook rotation section are updated to read the CA key from the new location. Narrower alternative — per-service mounts of only `ca.pem` + own key/cert: better least-privilege, more compose churn; adopt as a follow-up, the CA-key removal is the critical part.

### D11. Memory limits everywhere in prod

Add `deploy.resources.limits.memory` to `server/docker-compose.yml` `db` (e.g. 1g, sized from `docker stats`) and to `archive-maintenance` in the prod overlay (e.g. 512m), and a CI compose-render check (`docker compose ... config --format json` → every service has a memory limit). MySQL `innodb_buffer_pool_size` must fit inside the limit. Host swap (e.g. 2–4 GB swapfile, `vm.swappiness=10`) is recommended as a safety net — user/sudo decision recorded in the runbook.

## Risks / Trade-offs

- [Symlink layout changes paths nginx/pm2/nohup rely on] → nginx proxies to `127.0.0.1:3000` only (no filesystem path); only the start command's cwd changes. One-time host migration documented; first deploy under the new layout keeps the old `pagepocket/frontend` dir until verified.
- [Disk use of multiple releases with full `node_modules`] → pnpm store hard links; keep N=3; prune in the deploy script.
- [Pre-migration backup lengthens deploys] → only for DBs with pending migrations (alembic `current` ≠ `heads`); no-op deploys skip it.
- [Health probe hits a gateway path → a gateway outage fails the frontend deploy and triggers rollback] → acceptable: frontend is serialized after a healthy backend; message makes the cause explicit.
- [grpcio-tools bump changes generated stub style] → regenerate and commit in the same PR; stub-freshness guard verifies.
- [Fail-fast JWT check in shared code could break dev] → gated on `ENVIRONMENT=production`, identical to the gateway rule.

- [systemd unit cannot load nvm's node] → pin absolute node path in `ExecStart` and update it with node upgrades (runbook step), or install node via the distro/NodeSource.
- [Deploy needs sudo for `systemctl restart`] → narrowly scoped NOPASSWD sudoers rule for exactly that unit; created by the user.
- [Moving the CA key breaks the next cert rotation if the runbook is not updated] → rotation script reads the new path and fails loudly if absent.
- [Too-tight memory limits OOM-kill MySQL] → size from observed `docker stats` peak + headroom; buffer pool configured below the limit.

## Migration Plan

0. **Urgent, before anything else** — production frontend is down (502) since the 2026-12-07 reboot: the user starts it now and performs step 5 (systemd) as the first change of this rollout, independent of the other steps.
1. Land D1 + D5 + D6 + D7 + D8 (low-risk, CI-only/config) with `[skip ci]` not used — CI must pass.
2. One-time host prep for D2 (user, may need no sudo: same owner `siim`): create `frontend-releases/`, `frontend-shared/` (env, logs), seed `frontend-current` from the current build.
3. Land D2 workflow change; first deploy verifies the probe and a forced rollback in a dry-run (`workflow_dispatch` input `force_rollback=true` optional).
4. Land D3 (backup flag + previous-SHA record + runbook); run a restore drill on a `pre-deploy-*` dump.
5. (User, sudo) install + enable the D9 unit and timer, add the sudoers rule, stop the stray nohup process, `systemctl start`; reboot test (or `systemctl restart`) confirms :3000 returns. (Executed first per step 0.)
6. (User, sudo) D10 cert permissions/group + CA-key move; recreate mTLS containers with `group_add`; verify gateway↔service mTLS and monolith client cert still work.
7. D11 memory limits deploy; verify `docker stats` under load.
8. Execute D4 checklist for this release's monolith (009/010, chown) on the user's order.
   Rollback of this change itself: revert the workflow commit; the old in-place frontend dir is kept until step 3 is verified.

## Open Questions

- Automate the monolith deploy as a CI job now, or checklist-only for this release? (Design assumes checklist now, job later.) → **Resolved 2026-12-07: checklist-only; `deploy-monolith` job deferred.**
- Is `/api/session` GET the right BFF probe after `server-side-session-revocation` lands (it will verify tokens)? It still answers `authenticated:false` without cookies, so yes, but confirm.
- Fold `zip_test/` out of history together with the `dist.pem` purge? → **Resolved 2026-12-07: yes — strip `zip_test/` in the `fix-key-leak-and-key-replay` filter-repo run (one coordinated rewrite).**
- grpcio-tools version choice (D6): → **Resolved 2026-12-07: bump dev/CI pins to 1.84.0 and regenerate stubs (the service runtime pin already is 1.84.0).**
- Host swapfile (D11 / 7A.7): → **Resolved 2026-12-07: user will add a 2–4 GB swapfile with `vm.swappiness=10`; runbook documents the procedure.**
- Extension manifest version (7.5): → **Resolved 2026-12-07: ship `5.1.0.0` (already above the live store version `5.0.0.5`); release checklist records both versions.**
