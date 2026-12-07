## 0. URGENT — frontend outage + supervision (HIGH, live since 2026-12-07 reboot)

- [ ] 0.1 (User, on the host) restore service now: start the frontend (current nohup command) and confirm `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:3000/` is 2xx/3xx and pagepocket.app no longer 502s
- [ ] 0.2 Write `scripts/prod/systemd/pagepocket-frontend.service` (User=siim, WorkingDirectory=frontend dir / later `frontend-current`, absolute node `ExecStart`, `Environment=NODE_ENV=production HOSTNAME=127.0.0.1 PORT=3000`, `Restart=always`, `RestartSec=5`, `WantedBy=multi-user.target`)
- [ ] 0.3 Write `scripts/prod/frontend-health.sh` (three-probe check from 4.3, one `systemctl restart` on failure, `logger -p err`) plus `pagepocket-frontend-health.service` + `.timer` (`OnBootSec=2min`, `OnUnitActiveSec=2min`)
- [ ] 0.4 (User, sudo) install units, `systemctl daemon-reload && systemctl enable --now pagepocket-frontend pagepocket-frontend-health.timer` after stopping the nohup process; add the scoped NOPASSWD sudoers rule for `systemctl restart|is-active pagepocket-frontend`
- [ ] 0.5 (User) reboot test or `systemctl kill` test: frontend returns without intervention; journal shows the boot health check
- [ ] 0.6 Change `deploy-frontend` start/stop to `sudo systemctl restart pagepocket-frontend` + `systemctl is-active` check; remove the `pkill`/`nohup`/pm2 branches; mark `ecosystem.config.cjs` dev-only or delete it
- [ ] 0.7 Update `scripts/prod/README.md` (host table "plain next start, no pm2" → systemd unit; §10 rollback restart command; reboot behavior)

## 1. CI gate fail-closed (HIGH)

- [ ] 1.1 In `.github/workflows/deploy.yml` `deploy-frontend.if` (lines 254-259) add `needs.ci-gate.result == 'success' &&`; keep `!cancelled()` and the backend success/skipped clause
- [ ] 1.2 Add a CI lint step (in `ci.yml`, path-filtered on `.github/workflows/**`) that parses `deploy.yml` (yq/python) and fails if any job containing an `appleboy/ssh-action` step lacks `ci-gate` in `needs`, or has an `if:` using `!cancelled()`/`always()` without `needs.ci-gate.result == 'success'`
- [ ] 1.3 Verify with a throwaway branch/`act` or by reasoning table: gate failure + backend changes → frontend skipped; gate success + frontend-only → frontend runs; gate success + backend failure → frontend skipped

## 2. Supply-chain and toolchain pins (LOW)

- [ ] 2.1 Replace `actions/checkout@v4`, `actions/setup-node@v4`, `actions/setup-python@v5`, `actions/upload-artifact@v4` in `ci.yml` (25, 71, 75, 94, 112, 116, 158, 160, 221, 223) and `deploy.yml` (30, 120, 122, 137) with full commit SHAs + `# vX.Y.Z` comments
- [ ] 2.2 Add `.github/dependabot.yml` with the `github-actions` ecosystem (weekly)
- [ ] 2.3 Extend the 1.2 lint to reject any `uses:` not pinned to a 40-hex SHA
- [ ] 2.4 Unify `grpcio-tools`: choose 1.84.0 (bump `pagepocket/requirements-dev.txt:10` and `ci.yml:170`, regenerate stubs, commit) or remove it from service runtime `requirements.txt` files and keep only the dev pin; record the choice in design
- [ ] 2.5 Add a CI check that greps all `requirements*.txt` and workflows for `grpcio-tools==` and fails on more than one distinct version; run the stub-freshness guard green

## 3. Production secret defaults (LOW)

- [ ] 3.1 `pagepocket/docker-compose.prod.yml`: add `mysql.environment.MYSQL_ROOT_PASSWORD: ${MYSQL_ROOT_PASSWORD:?...}` and `JWT_SECRET: ${JWT_SECRET:?...}` for every service that consumes it (gateway, auth-service, archive-service)
- [ ] 3.2 Move the dev-default `JWT_SECRET` rejection (now `services/api-gateway/config.py:75-95`) into `pagepocket/shared/jwt_utils.py` (or a shared config helper) so every importer fails fast under `ENVIRONMENT=production`; set `ENVIRONMENT: production` for archive-service in the prod overlay if missing
- [ ] 3.3 Tests: shared fail-fast unit test (prod + default → error; prod + real → ok; dev + default → ok); `docker compose ... config` without `MYSQL_ROOT_PASSWORD` fails (CI compose-render check)
- [ ] 3.4 Confirm on the host (user, read-only): `pagepocket/.env` sets `MYSQL_ROOT_PASSWORD` and `JWT_SECRET` before the overlay change deploys

## 4. Frontend release layout and real health probe (MEDIUM)

- [ ] 4.1 Document and (user) perform one-time host prep: `pagepocket/frontend-releases/`, `pagepocket/frontend-shared/` (`.env.production.local`, `logs/`, `next.log`), seed `frontend-current` symlink from the current live build; keep the old `pagepocket/frontend` build until 4.5 passes
- [ ] 4.2 Rewrite the `deploy-frontend` script: build into `frontend-releases/<sha>` (`pnpm install --frozen-lockfile && pnpm build`, shared files symlinked in), stop, `ln -sfn` swap `frontend-current`, start from `frontend-current`, health-check; on failure re-point to the previous release and restart; prune to the newest 3 releases
- [ ] 4.3 Replace `health_frontend` with the three-probe check: `/` 2xx/3xx, `/login` 200 containing an expected marker, `GET /api/session` 200 JSON with an `authenticated` field; run it again after rollback and report
- [ ] 4.4 Point the systemd unit's `WorkingDirectory` at `frontend-current` (user, sudo: edit unit + daemon-reload)
- [ ] 4.5 First deploy under the new layout: verify release dir, symlink, health, and a deliberate rollback (manual or `workflow_dispatch` input) restores the previous `.next` + `node_modules`
- [ ] 4.6 Update `scripts/prod/README.md` §4/§10 (frontend rollback = re-point symlink + restart; remove the "node_modules is not rolled back" caveat)

## 5. Backend pre-migration backup and rollback (MEDIUM)

- [ ] 5.1 Add `--tag <label>` (and `--db <name>` repeatable) to `scripts/prod/backup-mysql.sh`: writes `<db>_<label>_<ts>.sql.gz` with separate retention, non-zero exit on failure
- [ ] 5.2 In `deploy-backend`, before `git reset`: write `PREV_SHA` to `/var/www/Web-Downloader-Extension/.deploy/last-good-sha` (only after a successful previous health gate); before the alembic loop: for each service compare `alembic current` vs `heads` and back up the DBs with pending revisions using `--tag pre-deploy-${DEPLOY_SHA:0:12}`; abort on failure
- [ ] 5.3 Add `scripts/prod/rollback-backend.sh` (code half: reset to `last-good-sha`, build, up, gateway restart, health) and document the operator-confirmed DB restore from the `pre-deploy-*` dump in `scripts/prod/README.md` §10
- [ ] 5.4 Add expand/contract rules to `scripts/prod/README.md` (or `docs/`) and a CI lint over new `alembic/versions/*.py` (pagepocket services + `server/app/db/migrations/versions/`): `drop_column`/`drop_table`/`nullable=False` tightening/bulk `update(... values(... None))` require an `IRREVERSIBLE:` docstring marker
- [ ] 5.5 Mark monolith `009_client_api_key_hash_only.py` and (after review) `010_html_chunks_page_scroll_unique.py` with `IRREVERSIBLE:` docstrings (doc-only edit)
- [ ] 5.6 Restore drill: restore one `pre-deploy-*` dump into a scratch DB with `scripts/prod/restore-drill.sh` and record the result in the runbook log

## 6. Monolith release path (MEDIUM)

- [ ] 6.1 Add a `monolith: ['server/**']` output to the `changes` job and a small job that emits `::warning::monolith changed — manual release required (scripts/prod/README.md §Monolith release)` when true and no monolith deploy job exists
- [ ] 6.2 Write the §Monolith release checklist in `scripts/prod/README.md`: PREV_SHA; `backup-mysql.sh --db <monolith-db> --tag pre-deploy-<sha>`; (user/sudo) `chown -R 10001:10001 server/storage` (host currently `root:root 0755`; container currently runs as root) + verify client key readable by 10001; `docker compose build app`; `alembic upgrade head` (009 IRREVERSIBLE, 010 dedup — record row counts before/after); `up -d`; health + register/authenticated-write round-trip; deploy-log entry
- [ ] 6.3 (Optional, decide in Open Questions) add a `deploy-monolith` job, `workflow_dispatch`-only, CI-gated per 1.1/1.2, SSH-pinned like the others, automating all non-sudo checklist steps
- [ ] 6.4 Execute the checklist for this release on the user's explicit order (009/010 + chown) and record evidence

## 7. Repo hygiene and release checklist (LOW)

- [ ] 7.1 `git rm --cached zip_test/*.zip`; add `zip_test/` (and `*.zip` under release dirs) to `.gitignore`; decide with the user whether to also strip `zip_test/` from history in the `fix-key-leak-and-key-replay` filter-repo run (coordinate, do not run a separate rewrite)
- [ ] 7.2 `git rm pagepocket/frontend/frontend@0.1.0 pagepocket/frontend/next` (zero-byte redirect artifacts)
- [ ] 7.3 Commit (or explicitly discard) the pending `openspec/changes/*` directories and the modified `multipage-download-fixes/tasks.md`
- [ ] 7.4 Add a release checklist section (runbook or `docs/`): bump `public/manifest.json` `version` above the live CWS version (`5.0.0.5`), build, package, upload, record both versions; clean-tree checks from the release-process spec
- [ ] 7.5 Bump `public/manifest.json` version for this release (e.g. `5.0.0.6` or per the user's versioning) and run `npm run build`

## 7A. Key file protection and memory limits (MEDIUM / LOW)

- [ ] 7A.1 Runbook section + `scripts/prod/fix-cert-perms.sh` (dry-run default): create group `pagepocket-certs` (fixed gid), `chown root:pagepocket-certs`, keys `0640`, certs `0644`, dir `0750`; move `ca-key.pem` to an offline encrypted backup or `/root/pagepocket-ca/` (`0600`)
- [ ] 7A.1a Replace the runbook §10 guidance that tells operators to `chmod 0644 *.pem` for the pagepocket services' uid 999 (root cause of the world-readable keys) with the group-based `0640` scheme; coordinate with `server-runtime-reliability`, which relies on this change for the host-side fix
- [ ] 7A.2 Compose: add `group_add: ["<gid>"]` to every service mounting `certs` (`pagepocket/docker-compose.prod.yml` mTLS services + archive-maintenance; `server/docker-compose.yml` app)
- [ ] 7A.3 Update the cert generation/rotation script and runbook to read the CA key from its new location and fail loudly if absent
- [ ] 7A.4 (User, sudo) apply 7A.1, recreate containers; verify `stat` shows no world-readable key, `docker compose exec <svc> ls /certs` has no `ca-key.pem`, backend health gate passes, monolith→archive/auth mTLS works
- [ ] 7A.5 Add memory limits: `server/docker-compose.yml` `db` (size from `docker stats` peak + headroom; set `innodb_buffer_pool_size` below it) and `archive-maintenance` in `pagepocket/docker-compose.prod.yml`
- [ ] 7A.6 CI compose-render check: render both prod compose configs and fail if any service lacks a memory limit
- [ ] 7A.7 (User decision, sudo) add a host swapfile (e.g. 2–4 GB, `vm.swappiness=10`) or record the decision not to in the runbook

## 8. Verification

- [ ] 8.1 `openspec validate deploy-pipeline-hardening --strict` passes
- [ ] 8.2 Cross-check referenced changes are tracked: `harden-prod-api-surface` (prod `/docs`, `/redoc`, `/openapi.json` currently 200) and `pagepocket-edge-and-share-fixes` (origin reachable at the host IP)
- [ ] 8.3 CI green on the branch including the new lint steps; one gated production deploy (user-ordered) shows: gate-respected frontend job, three-probe health, pre-deploy backup log line, recorded PREV_SHA
