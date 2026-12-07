## 1. Startup and health preflight

- [ ] 1.1 Add a storage write-probe helper (create, write, fsync, unlink) and call it in `server/app/main.py` lifespan right after `os.makedirs(settings.storage_root)` and before `init_db()`; on failure raise `RuntimeError` with path, euid/egid, owner, mode and a pointer to the monolith release checklist (`deploy-pipeline-hardening`)
- [ ] 1.2 Extend `validate_tls_config` (`server/app/services/grpc_tls.py:39-48`) to open and read each configured file and report unreadable ones with setting name, path, uid and mode
- [ ] 1.3 Add the cached (30 s) write probe to `server/app/api/routes/health.py`; a failure makes the status `degraded` and logs at WARNING; if `harden-prod-api-surface` has landed, add `storage_writable` to `/health/details`
- [ ] 1.4 Tests: unwritable storage aborts startup, unreadable key fails validation, health degraded on probe failure, probe caching

## 2. Compose split and runbook

- [ ] 2.1 Reduce `server/docker-compose.yml` to the standalone base: remove the hard-coded `ARCHIVE_*`/`AUTH_*`/`PROTO_DIR` env (lines 22-30), the `../pagepocket` mounts (33-34) and the `pagepocket-monolith` network (47, 96-102)
- [ ] 2.2 Create `server/docker-compose.pagepocket.yml` with those env vars, mounts and the external network
- [ ] 2.3 Verify `docker compose config` renders correctly for base-only and base+overlay; smoke-test base-only `docker compose up` locally with no pagepocket network
- [ ] 2.4 Update `scripts/prod/README.md`: REQUIRED `COMPOSE_FILE=docker-compose.yml:docker-compose.pagepocket.yml` in production `server/.env`, overlay-aware commands in §3b and the network-confinement section, rollback note
- [ ] 2.5 Coordinate with `deploy-pipeline-hardening` (owner of the monolith release checklist, chown and cert `group_add`): put its `group_add`/narrowed cert mount on the overlay file, and make the D1 preflight error messages reference its checklist section
- [ ] 2.6 Audit `scripts/prod/*.sh` for monolith compose invocations and make them overlay-safe
- [ ] 2.7 Document standalone vs pagepocket mode in `server/README.md` (or the existing server docs section)

## 3. Merger restart recovery

- [ ] 3.1 Refactor `_load_jobs_from_disk` (`server/app/services/html_merger.py:1020+`) into a per-page `_load_job_from_disk(session_id, page_type, page_url_hash)` that the session-wide loader reuses
- [ ] 3.2 Add `ensure_job(...)`: when the page has no in-memory job, rebuild it from disk before creating a blank one; switch `server/app/api/routes/html.py:362-367` to use it
- [ ] 3.3 Change `merge_session` (`html_merger.py:373-398`) to union in-memory jobs with on-disk pages, rebuilding every missing page
- [ ] 3.4 Tests: restart (clear `_jobs`) between main-page chunks → the next chunk is not used as the skeleton and the merged output holds all chunks; a linked page only on disk plus a main page only in memory → both merged; a genuine first chunk still initializes the skeleton

## 4. Off-loop archive writing

- [ ] 4.1 Split `_assemble_zip` (`server/app/services/zip_assembler.py:868-1030`) into an async gather phase and a sync `_write_zip(plan, progress_cb)` run via `asyncio.to_thread`
- [ ] 4.2 Bridge progress through a thread-safe counter polled by the async shell, which keeps the existing batched DB progress updates
- [ ] 4.3 Check `_assemble_single_file` for synchronous heavy writes and apply the same pattern if present
- [ ] 4.4 Tests: event-loop responsiveness during a large assembly, progress advances, a worker exception marks the session failed and removes the partial file; existing zip assembly tests stay green

## 5. Migration CI

- [ ] 5.1 Create `server/tests/migrations/fixtures/rev008.sql` (synthetic rows: clients with plaintext keys, duplicate html_chunks, sessions/resources) from the revision-008 schema
- [ ] 5.2 Add `server/tests/migrations/test_alembic_mysql.py` (skipped unless `MIGRATION_TEST_MYSQL_URL` is set): empty→head plus a schema comparison; 008 fixture→head with the 009/010 assertions; downgrade to 008 and upgrade to head again
- [ ] 5.3 Add a `server-migrations` job to `.github/workflows/ci.yml` with a `mysql:8.0` service, gated by the `server` path filter; also run the MySQL-only concurrency tests there
- [ ] 5.4 Confirm the job fails on an intentionally broken migration (local or throwaway branch check)

## 6. Hygiene

- [ ] 6.1 Replace `status.HTTP_413_REQUEST_ENTITY_TOO_LARGE` with `status.HTTP_413_CONTENT_TOO_LARGE` in `server/app/api/routes/{resources,sessions,html}.py` (17 sites) and any tests that reference it; confirm no Starlette deprecation warnings in the pytest output
- [ ] 6.2 Run the full server test suite (`cd server && pytest`) and confirm it passes
