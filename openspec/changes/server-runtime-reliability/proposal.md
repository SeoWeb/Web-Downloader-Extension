## Why

The monolith (`server/`) has several runtime and deploy-ability defects. Each can silently break production or block a clean redeploy:

- The rootless image cannot write its bind-mounted storage or read its mTLS key unless the host is prepared by hand, and nothing checks this at startup.
- The compose file cannot start without the sibling pagepocket stack.
- A restart in the middle of a capture produces truncated archives.
- Zip assembly freezes the single event loop.
- The Alembic migrations that run in production have never been run in CI.

## What Changes

**Non-root runtime vs host bind mounts (HIGH)** — verified:

- `server/Dockerfile:21-31` runs as fixed uid/gid 10001. `server/docker-compose.yml:32,34` bind-mounts `./storage` (rw) and `../pagepocket/certs` (ro). Private keys there are mode 0600 owned by the host user.
- The runbook rebuild step (`scripts/prod/README.md:100-118`) has no `chown 10001:10001 server/storage` or key-readability step. §10 (`README.md:393-398`) documents only the pagepocket services' uid 999 and `chmod 0644 *.pem`.
- Startup only `os.makedirs` the storage root (`server/app/main.py:44`) and never tests writability. `/api/v1/health` only calls `shutil.disk_usage` (`server/app/api/routes/health.py:51`).
- `validate_tls_config` checks `os.path.isfile` only (`server/app/services/grpc_tls.py:46`). An unreadable key passes validation and then raises `PermissionError` lazily in `build_credentials` (`grpc_tls.py:57-62`), on the first gRPC call.
- Adds: fail-fast startup checks (storage writable, every configured cert/key readable) and a write probe that makes `/health` report `degraded`.
- The host-side fix is **owned by the untracked change `deploy-pipeline-hardening`** and is not duplicated here. That covers the monolith release checklist with `chown -R 10001:10001 server/storage` and client-key readability (`release-process`), plus key `0640` with a dedicated group and `group_add` (`production-runtime`). This change only adds the in-process checks that make a missed step fail loudly.

**Standalone compose impossible (HIGH)** — verified:

- `server/docker-compose.yml:22-29` hard-codes `ARCHIVE_SERVICE_ADDR`/`AUTH_SERVICE_ADDR` and cert paths, `:33-34` mounts `../pagepocket/...`, and `:101-102` declares the `pagepocket-monolith` network `external: true`. A bare `docker compose up` in `server/` therefore fails without the pagepocket stack.
- The code already supports an empty `ARCHIVE_SERVICE_ADDR`/`AUTH_SERVICE_ADDR` (cloud features disabled; `grpc_tls.py:26-27`).
- Adds: split into a standalone base compose plus a pagepocket overlay, with documentation.

**Restart mid-capture (MEDIUM)** — verified:

- Merger state lives only in memory (`server/app/services/html_merger.py:151`). After a restart, the next chunk calls `get_or_create_job`, which creates a blank job (`html_merger.py:169-184`). Because `job.initialized` is false, that mid-capture chunk becomes the **skeleton** (`server/app/api/routes/html.py:373-376`).
- `merge_session` falls back to `_load_jobs_from_disk` only when no in-memory job exists (`html_merger.py:383-389`). The disk chunks from before the restart are therefore ignored. Result: a truncated archive, or "No main page HTML found" for linked pages.
- Adds: rebuild a job from disk (skeleton + registered chunks) whenever a job is missing from memory, before applying a new chunk.

**Zip assembly blocks the event loop (MEDIUM)** — verified:

- `_assemble_zip` (`server/app/services/zip_assembler.py:868-1030`) runs a synchronous `zipfile.ZipFile` with `ZIP_DEFLATED` (`zf.writestr`/`zf.write` at `:923,932,944,987,1009,1021`) inside the coroutine. Every request stalls for the whole compression.
- Adds: run archive writing in a worker thread, with progress reported back to the loop.

**Migrations never tested (MEDIUM)** — verified:

- Tests build the schema with `Base.metadata.create_all` on SQLite (`server/tests/conftest.py:31-32`).
- Production runs `alembic upgrade head` at startup (`server/app/db/database.py:95-112`) and via the runbook. Migrations 009 (hash-only API keys) and 010 (dedupe + unique index on html_chunks) contain data transforms.
- Adds: a CI job running `alembic upgrade head` on MySQL 8 from an empty DB and from a populated revision-008 fixture.

**Starlette deprecation (LOW)**: `status.HTTP_413_REQUEST_ENTITY_TOO_LARGE` is deprecated in Starlette 0.52 (installed: 0.52.1) and is used 17 times (`resources.py` ×11, `sessions.py` ×4, `html.py` ×2). Replace it with `HTTP_413_CONTENT_TOO_LARGE`. This is implementation hygiene with no spec change.

**Referenced, not duplicated**: public `/health` payload trimming → `harden-prod-api-surface`; `TRUST_PROXY` → `harden-login-security`; monolith release checklist, chown, cert modes/`group_add`, pre-migration backup and the `IRREVERSIBLE:` marking of 009/010 → `deploy-pipeline-hardening`; abuse/resource limits and `oom_kill_disable` removal → sibling change `server-public-launch-hardening`.

## Capabilities

### New Capabilities

- `server-compose-topology`: The monolith's compose files support standalone operation (no pagepocket dependency) and an opt-in pagepocket overlay for cloud features.

### Modified Capabilities

- `startup-resilience`: Adds fail-fast checks for storage writability and readability of configured mTLS material, and a health write probe.
- `server-html-merge`: Adds rebuilding of merger state from disk after a restart, so uploads that continue mid-capture extend the existing capture instead of replacing it.
- `server-zip-assembly`: Adds the rule that archive compression runs off the event loop.
- `deployment-routing`: Adds that the monolith's Alembic migrations run in CI against MySQL 8, from empty and from populated pre-009 data.

## Impact

- **Code**:
  - `server/app/main.py` (startup checks, temp/storage probe)
  - `server/app/services/grpc_tls.py` (readability validation)
  - `server/app/api/routes/health.py` (write probe; coordinate with `harden-prod-api-surface`, which trims the public payload: the probe only influences `status`)
  - `server/app/services/html_merger.py`, `server/app/api/routes/html.py` (rebuild on miss)
  - `server/app/services/zip_assembler.py` (threaded writer)
  - `server/app/api/routes/{resources,sessions,html}.py` (413 constant)
- **Deployment**:
  - `server/docker-compose.yml` → standalone base
  - new `server/docker-compose.pagepocket.yml` overlay
  - `scripts/prod/README.md` (overlay `-f` flags / `COMPOSE_FILE` in every monolith command; the ownership/permission steps come from `deploy-pipeline-hardening`)
  - any script invoking monolith compose (`scripts/prod/rotate-credentials.sh`, etc.)
- **CI**: `.github/workflows/ci.yml` gains a MySQL-service migration job; new fixture `server/tests/migrations/fixtures/rev008.sql`.
- **No API change.** Production must switch to the `-f docker-compose.yml -f docker-compose.pagepocket.yml` invocation. A deploy that forgets the overlay silently disables cloud features, so the runbook and scripts must be updated in the same change.
