## Context

The monolith runs one uvicorn worker. The production compose project lives in `/var/www/Web-Downloader-Extension/server`, attaches to the pagepocket stack's `pagepocket-monolith` network, and is rebuilt by hand per `scripts/prod/README.md` §3b. It is not deployed by `deploy.yml` (repo `README.md:107`). Since the rootless-image work, the container runs as uid 10001. The host directories it mounts were created by the operator user. A separate production check of actual ownership is in progress; this design is written generically and does not assume its result.

`harden-prod-api-surface` trims the public `/health` body to `{"status": ok|degraded}` and adds an authenticated `/health/details`. This change only adds a signal feeding `status` (and a field in details if that change has landed). `server-public-launch-hardening` removes `oom_kill_disable`. Restarts then become the expected OOM outcome, which makes the restart-recovery fix here more important.

## Goals / Non-Goals

**Goals:**

- A misconfigured host (unwritable storage, unreadable key) fails at boot with an actionable message, not on the first user request.
- `docker compose up` in `server/` works on a clean checkout with no pagepocket stack. Production keeps cloud features through an explicit overlay.
- A capture that spans a server restart produces the same archive as one that does not, for all chunks persisted before and after the restart.
- Assembly never stalls other requests for the duration of compression.
- Every migration that production runs is exercised in CI against MySQL 8, including data transforms.

**Non-Goals:**

- Persisting in-flight _assembly_ across restart (assemblies already fail and are retried per `server-session-storage` › Server Restart Recovery).
- Moving the monolith into `deploy.yml`.
- Changing the uid or switching to named volumes.

## Decisions

### D1: Startup filesystem preflight (fail fast)

In `lifespan`, after `os.makedirs(storage_root)` and before `init_db`:

- Create, fsync and unlink `storage_root/.write-probe-<pid>`. On `OSError`, raise `RuntimeError` naming the path, the effective uid/gid (`os.geteuid()`), the directory owner/mode, and the remedy (`chown -R 10001:10001 server/storage`).
- Make `validate_tls_config` also `open(path, "rb").read(1)` each configured file and report `"<VAR>=<path> is not readable by uid <n> (mode <oct>)"`. This closes the gap between the `isfile` check (`grpc_tls.py:46`) and the lazy `PermissionError` (`grpc_tls.py:57-62`).
- _Alternative_: an entrypoint `chown` as root. Rejected, because it would reintroduce root at runtime and contradicts the rootless image.

### D2: Health write probe

`/health` performs the same create/unlink probe, rate-limited to one probe per 30 s (the result is cached, so health stays cheap). Failure sets `status="degraded"`. Once `harden-prod-api-surface` lands, `/health/details` gains `storage_writable: bool`. The deploy gate checks HTTP status, so a degraded state remains visible to operators through the details endpoint and logs (WARNING).

### D3: Host ownership is owned by `deploy-pipeline-hardening`

The host-side remedy is specified by the untracked change `deploy-pipeline-hardening`:

- `release-process`: a monolith release checklist with `chown -R 10001:10001 server/storage` and a check that the client key is readable by 10001.
- `production-runtime`: keys `0640` under a dedicated `pagepocket-certs` group, granted to containers via `group_add`.

This change does not restate those steps. D1's error messages point the operator to that checklist. The compose split (D4) must carry `deploy-pipeline-hardening`'s `group_add` and narrowed cert mount on the **overlay** (where the cert mount now lives), not on the base file. Whichever change lands second rebases onto the other.

### D4: Compose split — standalone base + pagepocket overlay

- `server/docker-compose.yml` (base) keeps the app and db services, the `./storage` mount, credentials and the loopback port. It removes the hard-coded `ARCHIVE_*`/`AUTH_*` env (it passes `${ARCHIVE_SERVICE_ADDR:-}` etc. only from `.env`), the `../pagepocket` mounts, and the external network. A bare `docker compose up` gives a self-contained monolith with cloud features disabled.
- `server/docker-compose.pagepocket.yml` (overlay) adds the service addresses, cert paths, `PROTO_DIR`, the two `../pagepocket` mounts and the `pagepocket-monolith` external network.
- Production invocation becomes `docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml …`. To prevent a forgotten overlay, set `COMPOSE_FILE=docker-compose.yml:docker-compose.pagepocket.yml` in the production `server/.env`. Compose reads it from the project `.env`, so existing bare `docker compose` commands in the runbook and scripts keep production semantics. The runbook documents this as REQUIRED.
- _Alternative_: compose `profiles`. Rejected, because profiles gate services, not env/volumes/networks on the same service.

### D5: Merger rebuild on in-memory miss

- New `HtmlMergerService.ensure_job(session_id, page_url_hash, page_type, page_url)`: if the key is not in `_jobs`, it first tries `_load_job_from_disk(session_id, page_type, page_url_hash)`. This is a per-page refactor of the existing `_load_jobs_from_disk` (`html_merger.py:1020-…`). It restores `skeleton_path`/`initialized`/`skeleton_source_scroll_index` and registers the persisted chunks (dedup via the existing scroll-0 skeleton check). It falls back to a blank job only if nothing is on disk.
- `html.py` calls `ensure_job` instead of `get_or_create_job`. The `not job.initialized` → skeleton branch then fires only for a genuinely first chunk.
- `merge_session` changes from "disk only if no in-memory jobs" to per-page union. It enumerates on-disk page directories and rebuilds any page missing from `_jobs`. A partially repopulated memory (one page rebuilt, another not yet touched) can therefore no longer hide disk-only pages.
- The skeleton is already persisted to `skeletons/<hash>.html` on initialization (`html_merger.py:264-269`), so the disk loader has everything it needs. No new persistence format is required.

### D6: Threaded archive writer

- Split `_assemble_zip` into an async shell that gathers inputs (DB reads, resource list, already-converted HTML strings) and a pure sync `_write_zip(plan, progress_cb)` run via `asyncio.to_thread`.
- Progress: the sync writer calls `progress_cb(steps_done)`, which stores the value in a thread-safe counter. The async shell polls that counter every `Batched Assembly Progress Updates` interval and does the DB update on the loop. The sync thread never touches the DB session.
- The same treatment applies to `_assemble_single_file` if its write phase is synchronous (task 4.3 checks).

### D7: Migration CI job

- New `server-migrations` job in `.github/workflows/ci.yml`, gated by the existing `server` path filter, with a `mysql:8.0` service container.
- Steps: (a) empty DB → `alembic upgrade head` → assert `alembic current` == head and that the reflected schema matches the models (`alembic check` / compare_metadata has no diffs). (b) A fresh DB → `alembic upgrade 008` → load `server/tests/migrations/fixtures/rev008.sql`. This fixture holds clients with plaintext keys, duplicate `(session, page, scroll)` html_chunks, and sessions/resources. Then `alembic upgrade head` → assert key hashes match `sha256(plaintext)` and plaintext columns are gone (009), and that duplicates are collapsed and the unique index exists (010). (c) `alembic downgrade 008` then `upgrade head` again, asserting only that the schema round-trips. 009's downgrade mints new random keys, so it is irreversible for data (see `deploy-pipeline-hardening`). Migrations 009 and 010 define `downgrade()` (`009_client_api_key_hash_only.py:67`, `010_html_chunks_page_scroll_unique.py:62`).
- The same MySQL service runs the concurrency tests that need real row locks (the session-quota race test from `server-public-launch-hardening`).

## Risks / Trade-offs

- [`COMPOSE_FILE` in `.env` is invisible magic] → Documented in the runbook and at the top of both compose files. The overlay is also named explicitly in runbook commands.
- [Fail-fast storage check turns a degraded-but-serving prod into a crash loop on a bad deploy] → Intended: the deploy is verified by health, and the error message carries the exact remedy. The restart policy caps attempts (`startup-resilience` › Restart policy).
- [Rebuild-on-miss reads chunk files on the request path] → Happens once per page per process lifetime; the cost is bounded by the page's chunk count.
- [Threaded zip writer races with concurrent uploads] → Membership is already frozen before writing (`server-zip-assembly` › Deterministic archive membership); the thread receives an immutable plan.
- [rev008 fixture drifts from real legacy data] → Build it from a sanitized production schema dump at revision 008 (schema only plus synthetic rows). No production data is committed.

## Migration Plan

1. Land the code, compose split and runbook together. Before the next monolith rebuild, the operator (user, sudo) completes the `deploy-pipeline-hardening` monolith release checklist (ownership/permissions) and adds `COMPOSE_FILE=…` to the production `server/.env`.
2. Rebuild per runbook §3b, only on the user's explicit order. Verify: the container starts (preflight passed), `/health` 200 `ok`, and a cloud link round-trip works (the overlay is active).
3. Rollback: revert the commit. The old single compose file works as before; the `COMPOSE_FILE` line must be removed from `.env` on rollback (runbook note).

## Open Questions

- Result of the separate production ownership check. `deploy-pipeline-hardening` records the host as `root:root 0755`. The D1 preflight is needed either way, as the guard against regressions.
- Is a full 001→head downgrade round-trip worth covering, or only 010→008? (Proposed: only 008↔head.)
