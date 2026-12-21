> Steps marked **⚠ PROD — explicit user approval required** touch production: a deploy, a data repair, or a compose limit change. Do not do them without a direct order from the user. Sudo steps on the host go to the user.

## 0. Optional stopgap (independent of the code changes)

- [x] 0.1 Read-only: in an SSH session on 185.213.25.5, record `free -m`, `docker stats --no-stream`, and the current `archive-service` limit. Report to the user whether 2G fits next to `server-app` (2 GB) and MySQL.
- [x] 0.2 **⚠ PROD — explicit user approval required.** If the user approves after 0.1, raise the `archive-service` `deploy.resources.limits.memory` from `1G` to `2G` in `pagepocket/docker-compose.prod.yml`. Keep the CI memory-limit contract green, then deploy following `deploy-to-production`.

## 1. Refund correctness in IngestPage (design D1, D2, D4, D7, D11)

- [x] 1.1 Add `TITLE_MAX_CHARS = 500` in `models.py` and use it for `Page.title`. Add `_fit_title()` in `servicer.py`, which strips whitespace, truncates to 500 chars, and appends an ellipsis when cut. Use the fitted title for the `pages` row, `meta.json`, and `IndexPage`.
- [x] 1.2 Reject `url` with UTF-8 length > 65,535 bytes as `INVALID_ARGUMENT`, before the reserve, next to the existing `extension_job_id` guard.
- [x] 1.3 Restructure `IngestPage` so everything after the reserve commit sits in one `try`:
  - the `try` covers sanitise/`_text_document_extract`, uploads, `meta.json`, and confirm+insert;
  - `except IntegrityError` keeps the race path;
  - `except Exception` releases the reservation, calls `_cleanup_failed_ingest(prefix)`, and re-raises;
  - a `finalised` flag means post-commit indexing errors never refund.
- [x] 1.4 Fix `quota.confirm_quota`: both over-limit branches decrement both counters by the reservation's amounts. Keep the `exhausted:quota` / `exhausted:size` precedence.
- [x] 1.5 Reorder `DeletePage`: ownership `SELECT`, then `user_quotas … FOR UPDATE`, then `session.delete(page)` and the decrement. Use `no_autoflush` or a pre-staging lock so the quota lock is issued first.
- [x] 1.6 Make `_release_reservation` failures log at ERROR with the marker `quota_refund_failed`, the reservation id, the user prefix, and bytes.
- [x] 1.7 Tests in `pagepocket/services/archive-service/tests/test_quota_drift.py` (sqlite engine + mocked R2, following the conventions of `TestPerUserIdempotency` / `TestFailedIngestCleanup`):
  - a 600-char title ingests successfully with a 500-char title stored, and the counters equal the page size;
  - an oversize URL returns `INVALID_ARGUMENT` and leaves the counters untouched;
  - `sanitise_and_rewrite` raising leaves the counters at pre-reserve values and R2 cleanup called;
  - a `DataError`/`OperationalError` raised at confirm is refunded with cleanup called;
  - an exception in indexing after commit does not refund;
  - confirm over pages and confirm over bytes each restore both counters;
  - `DeletePage` issues the quota `FOR UPDATE` before the page `DELETE` (statement-order capture via a SQLAlchemy `before_cursor_execute` event).

## 2. Crash-safe reservation ledger (design D3, D5, D6, D9)

- [x] 2.1 Add the `QuotaReservation` model (`quota_reservations`: `id` = page_id PK, `user_id` idx, `extension_job_id`, `bytes`, `pages`, `quota_window_reset_at`, `instance_id`, `created_at` idx).
- [x] 2.2 Add alembic `pagepocket/services/archive-service/alembic/versions/004_quota_reservations.py` (`down_revision = "003"`) with upgrade (create table + indexes) and downgrade (drop). Check that it passes the CI migration lint.
- [x] 2.3 `quota.py`:
  - `reserve_quota(session, user_id, plan, size, reservation_id, job_id, instance_id)` inserts the ledger row in the same transaction;
  - add `release_reservation(session, reservation_id)`, which locks quota first, deletes the row, decrements only when `rowcount == 1` (the pages decrement only in the same window), and floors at zero;
  - `confirm_quota` deletes the row first, returns a distinct "expired" result when `rowcount == 0`, and otherwise re-checks and inserts or releases;
  - remove `refund_quota` and update all callers, including `_handle_ingest_race`.
- [x] 2.4 `IngestPage`:
  - pass `page_id` as the reservation id;
  - on the "expired" confirm result, clean up R2 and return `ABORTED` with detail `reservation expired`, with no page row and no second decrement.
- [x] 2.5 Generate a process `INSTANCE_ID` (uuid4) at servicer construction. Add `reclaim_reservations(predicate, limit)`, which releases rows and does best-effort R2 prefix cleanup per row.
- [x] 2.6 Add `SweepStaleReservations(stale_after_seconds, limit)` RPC + messages to `pagepocket/proto/archive.proto`, regenerate `shared/proto_generated` stubs, and implement it in `servicer.py`:
  - defaults: 1800 s and 200 rows, oldest first;
  - each row in its own transaction, with errors collected;
  - logs `quota_reservation_swept` per row and a summary.
- [x] 2.7 `scripts/prod/archive-maintenance/loop.py`: add a sweep job with `RESERVATION_SWEEP_INTERVAL_SECONDS` (300) and `RESERVATION_STALE_SECONDS` (1800), following the existing log/absorb/re-dial pattern. Document the env vars in the module docstring and in the `archive-maintenance` env in `pagepocket/docker-compose.prod.yml`.
- [x] 2.8 `main.py`:
  - on boot, before `server.start()`, reclaim rows with `instance_id != INSTANCE_ID` when `RESERVATION_BOOT_RECLAIM` (default true) is set;
  - install SIGTERM/SIGINT handlers that call `server.stop(grace=SHUTDOWN_GRACE_SECONDS)` (default 120), wait for it, then release this instance's remaining reservations before exit.
- [x] 2.9 `pagepocket/docker-compose.prod.yml`: add `stop_grace_period: 150s` to `archive-service`. Extend `pagepocket/tests/test_compose_contract.py` to assert `stop_grace_period` > `SHUTDOWN_GRACE_SECONDS`.
- [x] 2.10 Tests:
  - reserve writes the counter + ledger row atomically, and a refused reserve writes no row;
  - confirm deletes the row with the page insert;
  - a double release decrements once;
  - a release after rollover does not decrement pages;
  - the sweeper releases a stale row (counters restored, R2 prefix delete called) and leaves a fresh row alone;
  - a confirm after the sweep returns `ABORTED` with no page row and counters unchanged;
  - boot reclaim releases foreign-instance rows and none when disabled;
  - SIGTERM drain: a running ingest completes within the grace period, and a reservation still pending after the grace period is released (simulate with a fake server/threading event);
  - the sidecar job calls the RPC and absorbs errors.

## 3. Ingest memory reduction (design D8)

- [x] 3.1 Write a benchmark `pagepocket/services/archive-service/tests/bench_ingest_memory.py` (not collected by pytest). It builds a synthetic about 150 MB `IngestPageRequest` (about 5 MB HTML with many asset refs plus about 300 assets totalling about 145 MB) and runs `IngestPage` against a stub R2 and sqlite, reporting peak RSS. Record the **baseline** figures in this change (append to design.md Open Questions/Results) before any refactor.
- [x] 3.2 Pin the current page-processor outputs as golden tests (rewritten HTML, preview, body text for the existing corpus plus a `<title>` fallback case) before refactoring.
- [x] 3.3 Refactor `page_processor.sanitise_and_rewrite` to a single parse that also returns the `<title>` fallback, extracting text from the same soup before mutation and skipping script/style/noscript. Remove the separate title parse in `IngestPage`. The golden tests must pass unchanged.
- [x] 3.4 Bind each protobuf `bytes` field once into local `(key, data, content_type)` tuples. Lower the upload pool to `R2_UPLOAD_CONCURRENCY` (default 4). Drop payload references (`documents`, `pages`, `rewritten_html`, tuples) once uploads finish.
- [x] 3.5 Add the `IngestBudget` byte-budget admission gate:
  - settings `INGEST_MEMORY_BUDGET_BYTES` (default 384 MiB) and `INGEST_ADMISSION_WAIT_SECONDS` (default 300, capped by `context.time_remaining()`);
  - acquire before the reserve, release in `finally`;
  - an over-budget single ingest runs alone;
  - timeout returns `UNAVAILABLE` with the quota untouched.

  Tests: concurrent admission serialises, timeout is `UNAVAILABLE` with counters unchanged, and no reservation is held while waiting.

- [x] 3.6 Re-run the benchmark and record the **after** figures for one ingest and two concurrent ingests. Target: under 600 MB for one, under 1G for two. If the target is missed because of raw gRPC receive buffers, write that down and propose a follow-up (separate ingest server or streaming RPC) instead of expanding this change.
- [x] 3.7 `server-app` OOM investigation (read-only analysis plus local profiling only):
  - profile the monolith's capture/push path (`server/app/...`, uvicorn workers, ZIP/HTML assembly, `archive_client.push_to_archive` request build) with a large synthetic session;
  - identify the peak-memory cause and write findings + a recommendation;
  - if the fix is non-trivial, open a separate follow-up change instead of growing this one.
- [x] 3.8 Read-only: identify the third OOM-killed container (about 350 MB, suspected `api-gateway`) from the kernel log cgroup ids vs `docker inspect`, and report.

## 4. Drift repair tooling (design D10)

- [x] 4.1 Write `scripts/prod/repair-quota-drift.py`:
  - runs inside the archive-service container and uses `DB_URL`;
  - dry run by default, refusing to run if `quota_reservations` is missing;
  - computes `expected_bytes` / `expected_pages` including pending reservations;
  - prints per-user rows (8-char id prefix) plus totals.
- [x] 4.2 Add `--apply`:
  - requires `--backup-file` under 1 h old (or explicit confirmation);
  - writes a JSON snapshot of the rows to change before writing;
  - repairs per user under `FOR UPDATE`, recomputing under the lock;
  - lowers counters only unless `--allow-increase` is given;
  - is idempotent.
- [x] 4.3 Tests for the script's pure logic and an sqlite end-to-end run: dry run makes no writes, apply lowers leaked counters, pending reservations are preserved, under-counted rows are not raised by default, a second run is a no-op, and a missing ledger or backup exits non-zero.
- [x] 4.4 Add a `scripts/prod/README.md` runbook section, "Quota drift repair (fix-quota-meter-drift)", covering: preconditions (the ledger deployed), the `backup-mysql.sh` step, the dry-run command, the apply command, verification queries, and rollback from the snapshot or dump.
- [x] 4.5 Optional: show per-user pending reservations (count and bytes) in `pagepocket/services/admin-service/queries.py` and show them next to the existing drift warning in `scripts/prod/admin-page/app.js`, with admin-service tests.

## 5. Verification (local)

- [x] 5.1 Run the archive-service test suite, `pagepocket/tests/test_compose_contract.py`, and the admin-service tests if 4.5 was done. Lint (ruff), check `alembic upgrade head`/`downgrade -1` against a local MySQL, and render the prod compose config.
- [x] 5.2 `openspec validate fix-quota-meter-drift` passes, and every scenario in the delta specs maps to a test or a documented manual check.

## 6. Production rollout (each step needs a separate explicit user approval)

- [ ] 6.1 **⚠ PROD — explicit user approval required.** Deploy via the `deploy-to-production` skill (push to `pagepocket` triggers the CI-gated deploy; the deploy runs `alembic upgrade head` for `archive_db` → `004`).
- [ ] 6.2 Read-only post-deploy checks:
  - `quota_reservations` row count stays small and drains;
  - `quota_reservation_swept` / boot-reclaim log lines;
  - no `Data too long for column 'title'` in the logs;
  - archive-service restart count and `journalctl -k | grep -i oom` over 24 h.
- [ ] 6.3 Read-only: run `repair-quota-drift.py` as a dry run in production and present the report to the user (8-char prefixes only).
- [x] 6.4 **⚠ PROD — explicit user approval required.** Run `scripts/prod/backup-mysql.sh`, then `repair-quota-drift.py --apply --backup-file <dump>`. Keep the JSON snapshot.
- [x] 6.5 Read-only verification: re-run the dry run (expect zero drift), and check the admin dashboard drift warnings are gone for the repaired users.
