## Context

`ArchiveServicer.IngestPage` (`pagepocket/services/archive-service/servicer.py`, about :451–707) implements the reserve-then-confirm protocol in `quota.py`:

1. **Reserve** (:506–527). One `db_session` runs the replay check and then `reserve_quota`, which locks the `user_quotas` row `FOR UPDATE`, checks the limits, and increments `pages_this_month += 1` and `total_bytes += total_size`. The session commits when the `with` block exits.
2. **Sanitise** (:529–539). `sanitise_and_rewrite` or `_text_document_extract` runs **outside any try**.
3. **Upload** (:550–632). The R2 upload sits inside `try … except Exception`, which calls `_release_reservation` and `_cleanup_failed_ingest(prefix)`.
4. **Confirm** (:637–667). `confirm_quota` plus `session.add(Page(...))`. Only `IntegrityError` is caught, and it goes to `_handle_ingest_race`, which refunds and cleans up. Any other exception (`DataError 1406` on `title String(500)`, `OperationalError 1213` deadlock, a connection loss) propagates with the reservation kept and the R2 prefix orphaned.
5. Indexing and cache invalidation run after the page row commits and cannot leak.

Other relevant facts from the code:

- **`confirm_quota`** (`quota.py` :102–123). The `over_pages` branch decrements only `pages_this_month`. The `over_bytes` branch decrements only `total_bytes`. Either way, half of the reservation leaks.
- **`DeletePage`** (:1119–1150):
  - It runs `SELECT page` (no lock), then `session.delete(page)`.
  - Autoflush emits the `DELETE` (page row X-lock plus index locks) before the `SELECT … FROM user_quotas … FOR UPDATE`.
  - Confirm runs in the opposite order: quota lock, then `INSERT pages`, which takes insert-intention/gap locks on `ix_pages_user_job` and the `user_id` index.
  - Two sessions of the same user can therefore deadlock. The ingest side then surfaces a non-`IntegrityError` and leaks.
- **`_release_reservation`** (:402–411) logs and swallows. Once a refund fails, the leak is permanent and invisible.
- **`main.py`** builds `grpc.server(ThreadPoolExecutor(max_workers=10), max_receive_message_length=256 MiB)` and calls `wait_for_termination()`. There is no signal handling, so Docker's SIGTERM, and after 10 s SIGKILL, interrupts in-flight ingests.
- **Production limit** (`pagepocket/docker-compose.prod.yml` :146): `archive-service` has `memory: 1G` and no `stop_grace_period`.
- **Memory profile of one ingest:**
  - the raw gRPC payload (up to about 256 MiB) plus the parsed `IngestPageRequest`;
  - up to **three** full lxml parses of the HTML: a title fallback at :487 and two inside `sanitise_and_rewrite`, which builds the rewrite soup plus a second `text_soup`;
  - `str(soup).encode()`;
  - eight uploader threads each holding an asset `bytes`.
- **Concurrency:** ten worker threads can run ten such ingests at once. The OOM kills match this profile: 1 GB anon-rss, timed to the second with leaks.
- **Schema:**
  - `pages`: `title String(500)` (`models.py` :36), `url Text`, `preview_text Text`, `r2_key String(500)`, and `extension_job_id String(36)`, which is already guarded by regex.
  - Alembic head is `003`.
- **Existing tooling:**
  - The `archive-maintenance` sidecar (`scripts/prod/archive-maintenance/loop.py`) already schedules the internal RPCs `RetryPendingIndexing` and `SweepOrphanR2Objects` over mTLS.
  - `SweepOrphanR2Objects` deletes R2 page prefixes with no `pages` row after a 7-day grace period.
  - There is no metrics stack (no Prometheus or StatsD in `pagepocket/`). Observability is structured logs plus the admin dashboard, which already flags meter/actual drift (`scripts/prod/admin-page/app.js` :313, :468–490, fed by `admin-service/queries.py`).
- **`server/app/services/archive_client.py`** calls `IngestPage` with a 600 s deadline, up to 3 attempts, 1 s/2 s backoff, and one push at a time per session. A retry that lands during an archive-service restart gets `UNAVAILABLE`.

## Goals / Non-Goals

**Goals:**

- Every reservation ends in exactly one of two states: confirmed (it backs a `pages` row) or released (both counters decremented by exactly its amounts). This must hold even if the process is SIGKILLed, OOM-killed, or crashes between reserve and confirm.
- Fix the deterministic leak sources: the over-long title, exceptions outside the `try`, partial refunds in `confirm_quota`, and the lock-order deadlock.
- Bring `archive-service` peak memory for one large (about 150 MB) ingest well under its container limit, and stop concurrent large ingests from multiplying it.
- Repair existing drift once, safely, with a backup and explicit approval.
- Keep the counter as the meter's source of truth (`storage-usage-display` D2 still holds). Make the counter deserve that trust.

**Non-Goals:**

- Streaming ingest (a client-streaming RPC or chunked asset upload protocol). This would change the proto contract with `server-app` and the gateway. It is a follow-up if measurement shows the unary payload alone is too big.
- Switching the meter read path to `SUM(pages.size_bytes)`.
- Fixing the `server-app` 2 GB OOM in this change. Only profiling is in scope; the fix may become a follow-up change.
- Adding a metrics stack.
- Changing plan limits or the `pages_this_month` semantics. Deletes still do not give back monthly page credits.

## Decisions

### D1 — One refunding envelope around everything after the reserve

Restructure `IngestPage` so the code after the reserve commit sits inside a single `try`:

- sanitise/extract, upload, meta.json, and confirm+insert;
- `except IntegrityError` keeps its current race-convergence path;
- `except Exception` calls `_abort_ingest(reservation_id, prefix)`, which refunds and cleans R2, then re-raises.

A `finalised` flag is set only after the confirm transaction commits, so post-commit indexing errors never trigger a refund. `BaseException` subclasses (`KeyboardInterrupt`, `SystemExit` during shutdown) are covered by the ledger (D3), not by the `except`.

_Alternative:_ add more narrow `except` clauses. Rejected: this is how the current code ended up missing `DataError`.

### D2 — Truncate bounded columns from request data before the insert

Truncate `title` to 500 **characters**. The column is `String(500)` on utf8mb4, so the limit counts characters. Do this in one place via a helper `_fit_title(title) -> str` that strips whitespace and appends `…` only if it was cut. Store the same truncated title in the row, in meta.json, and in the search `IndexPage` call, so all three agree.

`url` is `Text`, which holds at most 65,535 **bytes**. A pathological `data:` or very long URL is rejected up front with `INVALID_ARGUMENT`, before the reserve, when `len(url.encode()) > 65535`. It is not truncated, because the URL is identity data.

`preview_text` is already at most 500 characters, which is at most 2,000 bytes. `r2_key` is built by the server. `extension_job_id` is already guarded.

A model-level constant `TITLE_MAX_CHARS = 500` ties the helper to the column definition.

### D3 — Crash-safe reservation ledger (`quota_reservations`)

Add table `quota_reservations` (alembic `004`, with a `QuotaReservation` model):

| column                  | type                     | notes                                                                                        |
| ----------------------- | ------------------------ | -------------------------------------------------------------------------------------------- |
| `id`                    | String(36) PK            | **= the ingest's `page_id`**, so the R2 prefix `{user_id}/{id}/` can be derived from the row |
| `user_id`               | String(36), indexed      |                                                                                              |
| `extension_job_id`      | String(36), nullable     | diagnostics/correlation only                                                                 |
| `bytes`                 | BigInteger               | exact amount added to `total_bytes`                                                          |
| `pages`                 | Integer (always 1 today) | exact amount added to `pages_this_month`                                                     |
| `quota_window_reset_at` | DateTime                 | the `quota_reset_at` in effect when reserved (see D5)                                        |
| `instance_id`           | String(36)               | random UUID minted at process start                                                          |
| `created_at`            | DateTime, indexed        | naive UTC                                                                                    |

Each transition is atomic:

- **Reserve:** in the same transaction (and under the same `FOR UPDATE` lock) as the counter increment, `INSERT` the row. Both commit together or not at all.
- **Confirm:**
  1. Lock the quota row `FOR UPDATE`.
  2. `DELETE FROM quota_reservations WHERE id = :id`.
  3. If `rowcount == 0`, the reservation was already released by the sweeper or the boot reclaim. Abort without inserting and without refunding (the counters were already decremented). Clean up R2 and return `ABORTED` with the detail `reservation expired`. `server-app` will retry, and the retry is a fresh ingest.
  4. Otherwise run the limit re-check (D4) and either insert the `Page` or refund.
  5. All of this is one transaction.
- **Refund** (`release_reservation(session, reservation_id)`):
  1. Lock the quota row.
  2. `DELETE` the reservation row.
  3. Only when `rowcount == 1`, decrement **by the amounts stored in the row** (floored at 0). This makes refunds idempotent: a second refund, a sweeper refund, or a refund racing a confirm can never double-decrement.
  4. `refund_quota(user_id, request_size)` is replaced by this function.

The reservation is keyed by `page_id`, not by job id. A `server-app` retry of the same job after a crash is a new ingest with a new `page_id` and a new reservation, while the dead attempt's row is reclaimed by D6. Replay convergence keeps relying on the `pages` `(user_id, extension_job_id)` unique index, as today. Keying on job id would need a unique `(user_id, job_id)` index, which breaks job-less gateway ingests. It would also make a retry that overlaps a live attempt fail at reserve.

There is no `state` column. A row exists exactly while the reservation is pending, which keeps the table tiny and every query trivial. Released or confirmed history goes to logs, not to the table.

_Alternative:_ periodic reconciliation (`total_bytes := SUM(pages.size_bytes)`) as the only mechanism. Rejected as the primary fix, because it cannot tell in-flight bytes from leaked bytes without a ledger. It is kept as the one-off repair (D10), which uses the ledger.

### D4 — `confirm_quota` releases the full reservation

The over-limit check stays as it is: `pages_this_month > limit` or `total_bytes > limit`, evaluated **including** this reservation. Both branches then decrement **both** counters by the reservation's stored amounts, through `release_reservation`. Only the returned `exhausted:<kind>|` detail differs (`quota` vs `size`, pages first, which keeps the current precedence).

### D5 — Monthly rollover vs pending reservations

`_locked_quota` resets `pages_this_month` to 0 when the window rolls. If a reservation made in the old window is refunded after the rollover, it would decrement the new window's count. The refund therefore decrements `pages_this_month` only when `reservation.quota_window_reset_at == quota.quota_reset_at`, meaning the window has not rolled since the reserve. `total_bytes` is not windowed and is always decremented.

### D6 — Stale-reservation sweeper and boot reclaim

**New internal RPC** `SweepStaleReservations(stale_after_seconds, limit) → {released, bytes_released, errors}` on `ArchiveService`. It is not proxied by the gateway, like the other maintenance RPCs.

- It selects rows with `created_at < now - stale_after` (default **1800 s**), oldest first, up to `limit` (default 200).
- For each row, `release_reservation` runs in its own transaction, then `_cleanup_failed_ingest("{user_id}/{id}")` runs best-effort. The R2 delete is safe: no `pages` row can exist for that id, because confirm deletes the reservation in the page-insert transaction.
- Each release is logged at WARNING with the marker `quota_reservation_swept`, the user prefix (8 chars), bytes, and age.

The default threshold of 1800 s is three times the 600 s ingest deadline. It covers a slow ingest that keeps running server-side after the client's deadline passes, and the admission wait in D8. A live ingest whose row was swept anyway hits the `rowcount == 0` abort in D3. That costs the user one retry but never corrupts the counters.

**Scheduling:** `archive-maintenance/loop.py` gains a third job with `RESERVATION_SWEEP_INTERVAL_SECONDS` (default 300) and `RESERVATION_STALE_SECONDS` (default 1800), following the existing pattern: log and absorb errors, re-dial the channel. An in-process thread inside archive-service was rejected: the sidecar already owns scheduling and survives archive-service restarts, and the RPC itself runs inside archive-service as requested.

**Boot reclaim:** before `server.start()`, `main.py` calls `reclaim_orphaned_reservations(instance_id)`. This releases (with R2 cleanup) every row whose `instance_id` differs from the new process's id. It is gated by `RESERVATION_BOOT_RECLAIM` (default `true`). This assumes a **single archive-service replica**, which is true in both compose files (no `replicas:`/`scale`). Under multiple replicas, set the flag to `false` and rely on the age-based sweep. Boot reclaim turns an OOM leak into about a 10 s window instead of up to 30 minutes. It runs at most `limit` rows per pass and logs a summary.

### D7 — Lock ordering: quota row first, everywhere

Every transaction that touches both `user_quotas` and `pages` or `quota_reservations` takes the `user_quotas … FOR UPDATE` lock **first**.

- `DeletePage` is reordered: `SELECT page` (plain, for the ownership check), then `SELECT user_quotas FOR UPDATE`, then `session.delete(page)` and the decrement.
- The quota lock is taken with `session.no_autoflush` or before the delete is staged, so autoflush cannot reorder the statements.
- Confirm, refund, and the sweeper already lock quota first.

Deadlocks are still possible in theory, for example from gap locks with other users' inserts. Because of D1, a deadlock at confirm is now refunded instead of leaked.

### D8 — Ingest memory: admission budget, single parse, fewer copies

1. **Byte-budget admission.** A process-wide `IngestBudget`, a condition-variable semaphore over bytes, with `INGEST_MEMORY_BUDGET_BYTES` defaulting to 384 MiB.
   - `IngestPage` acquires `min(total_size, budget)` **before the reserve** and releases it in `finally`. A single over-budget ingest therefore still runs, but alone.
   - The wait is capped by `INGEST_ADMISSION_WAIT_SECONDS` (default 300, within the 600 s client deadline) and by `context.time_remaining()`. On timeout it returns `UNAVAILABLE`, which `server-app` treats as retryable.
   - No reservation is held while waiting.
   - This bounds the _processing_ amplification (lxml trees, rewritten copies, uploader buffers), which is the multiplier behind the 1 GB peaks.
2. **Parse HTML once.** `sanitise_and_rewrite` takes the title fallback as an output. It builds one soup and extracts `body_text` from that soup **before** mutating it: script, style, and noscript text are skipped during extraction instead of being decomposed in a second soup. The separate title `BeautifulSoup` at :487 goes away.
   - _Constraint:_ the text must equal today's output for the existing `TestPageProcessor` cases. Today's text soup is parsed from the _original_ HTML, so extraction must happen pre-rewrite, which is equivalent.
   - The soup is `decompose()`d and dropped right after `rewritten` is produced.
3. **No repeated materialisation of protobuf `bytes`.** Bind each `asset.data` and `doc.data` once into a local list of `(key, data, content_type)` tuples. Today `len(asset.data)` and the uploader each access the field, and upb may materialise a fresh `bytes` per access; to be confirmed by measurement.
4. **Lower the upload pool** from 8 to `R2_UPLOAD_CONCURRENCY` (default 4). Drop references as each future completes.
5. **Release early.** Once uploads finish, drop `documents`, `pages`, `rewritten_html`, and the local tuples, so the confirm and indexing phases do not keep the payload alive. `body_text` is the only large value still needed, and it is truncated for search anyway.
6. **Measure.** A benchmark script, `tests/bench_ingest_memory.py` (not collected by pytest), builds a synthetic about 150 MB request: 5 MB of HTML with many asset refs plus about 145 MB across about 300 assets. It runs `IngestPage` against a stub R2 and sqlite and reports peak RSS (`resource.getrusage` / `tracemalloc`) before and after the change. Target: peak RSS for one 150 MB ingest under 600 MB, and two concurrent ingests under the 1G limit.

_Alternative:_ a client-streaming ingest RPC. Deferred as a Non-Goal because it is a cross-service contract change. If D8 measurements cannot meet the target, it becomes the follow-up.

### D9 — Graceful shutdown

`main.py` installs SIGTERM and SIGINT handlers that call `server.stop(grace=SHUTDOWN_GRACE_SECONDS)` (default **120**). The server stops accepting new RPCs, and in-flight RPCs get up to the grace period to finish. The process then exits. Before exiting it releases its own remaining reservations, using the same function as boot reclaim scoped to `instance_id == self`, plus R2 cleanup.

`pagepocket/docker-compose.prod.yml` sets `stop_grace_period: 150s` on `archive-service`, which is above the in-process grace. A 600 s grace was rejected because it would stall every deploy by up to 10 minutes. Ingests cut off at 120 s are refunded by the shutdown release or boot reclaim, and `server-app` retries them.

### D10 — One-off drift repair script

`scripts/prod/repair-quota-drift.py` runs inside the archive-service container, using its `DB_URL` and the alembic-capable archive user:

```
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T archive-service python - [--apply] < scripts/prod/repair-quota-drift.py
```

- **Default dry run.** For each user, it computes:
  - `expected_bytes = SUM(pages.size_bytes) + SUM(quota_reservations.bytes)`;
  - `expected_pages = COUNT(pages archived in the current window) + COUNT(reservations in the current window)`, where the current window is `archived_at >= quota_reset_at - 30 days`.

  It prints a table with the user id prefix (8 chars), meter vs expected for both counters, and the delta, plus totals. Pages deleted earlier in the window are not counted, which errs in the user's favour; this is documented in the output.

- **`--apply`:**
  1. Requires a fresh `backup-mysql.sh` run (the script checks `--backup-file` exists and is under 1 h old, or prompts) and writes a JSON snapshot of every `user_quotas` row it will change to stdout/`--snapshot` before any write.
  2. Per user, in its own transaction: lock the quota row `FOR UPDATE`, **recompute under the lock**, and set both counters.
  3. Only **lowers** counters. Rows where expected > meter are reported but not raised unless `--allow-increase` is given.
  4. Is idempotent. A second run reports zero deltas.
- It must not run before the ledger (D3) and the D1/D2 fixes are deployed. Otherwise ongoing leaks resume immediately, and in-flight reservations are invisible to the formula. The script refuses to run if the `quota_reservations` table does not exist.

The admin UI's existing drift warning becomes the ongoing check. Optionally, `admin-service/queries.py` adds `pending_reservations` (count and bytes) per user, which `app.js` shows in the detail view, so "meter > stored" can be read as in-flight vs leaked.

### D11 — Refund failure visibility

There is no metrics stack. A failed release is logged at ERROR with the marker `quota_refund_failed`, the user prefix, the reservation id, and bytes. Because the ledger row survives a failed release, the sweeper retries it, so a refund failure is now **self-healing** rather than permanent. The sweep summary log line and the RPC response report `released`/`errors` counts.

## Risks / Trade-offs

- **[Risk] The sweeper releases a reservation for an ingest that is still alive (slower than 30 min).** → Confirm's `rowcount == 0` check aborts that ingest cleanly, with no double refund and no orphan row. The user sees one failed push, which `server-app` retries. The threshold is configurable.
- **[Risk] Boot reclaim with more than one replica would release live reservations.** → Single replica today. The flag `RESERVATION_BOOT_RECLAIM=false` is documented, and the runbook notes it.
- **[Risk] The admission budget serialises large ingests, so a user's push waits behind another user's.** → The wait is bounded, returns retryable `UNAVAILABLE`, and logs the wait time. This trades latency for not crashing everyone's ingests via OOM.
- **[Risk] The single-parse refactor changes extracted text or sanitisation output.** → Pin current outputs with golden tests before refactoring. The `TestPageProcessor` and `TestSanitisation` suites must pass unchanged.
- **[Risk] The repair script lowers a counter that was "correct" because of an untracked in-flight ingest.** → The formula includes ledger rows, and the script refuses to run without the ledger table. Applying it after deploy means every in-flight ingest has a ledger row. Pre-deploy reservations, whose process was replaced by the deploy, are dead by definition.
- **[Risk] The repair is a production data mutation.** → Dry run by default, backup and snapshot first, lower-only by default, per-user transactions, and explicit user approval required.
- **[Trade-off] A 120 s shutdown grace can cut very long ingests during a deploy.** → They are refunded at shutdown or at boot, and `server-app` retries them. This is better than a 10-minute deploy stall.
- **[Trade-off] Raising the memory limit to 2G (stopgap) consumes host RAM shared with `server-app` (2 GB) and MySQL.** → Optional, gated on a `free -m` check on the host and on user approval. D8 is the real fix.
- **[Risk] The new RPC needs regenerated proto stubs in every consumer image.** → Only `archive-service` and `archive-maintenance` (same image) call it. The gateway does not expose it. The CI proto-contract checks cover generation.

## Migration Plan

1. Merge the code. Alembic `004` creates `quota_reservations`. It is additive and reversible: downgrade drops the table.
2. Deploy through the normal CI-gated `pagepocket` push. This **requires explicit user approval**. The deploy runs `alembic upgrade head` for `archive_db` and recreates `archive-service` and `archive-maintenance`. Pending pre-deploy reservations from the old process have no ledger rows. They are among the drift the repair handles.
3. Verify in production with read-only checks:
   - `SELECT COUNT(*) FROM quota_reservations` stays small and drains;
   - sweep log lines appear;
   - no `DataError 1406` in the logs;
   - OOM kills stop (`journalctl -k | grep -i oom`).
4. Run `repair-quota-drift.py` as a dry run, show the report to the user, then use `--apply` **only on explicit user approval**, after `backup-mysql.sh`.
5. Optional stopgap: raise the `archive-service` memory limit to 2G **only on explicit user approval** after a host free-RAM check. If the user wants immediate relief, it can ship before steps 1–4 as its own compose-only deploy.

**Rollback:** redeploy the previous image. Alembic downgrade `004` is safe because the old code ignores the table; leaving the table in place is also harmless. The repair is reversed from the JSON snapshot or the mysqldump.

## Open Questions

- **Admission budget default (384 MiB) and the 600 MB per-ingest target.** To be finalised from the D8 benchmark. The answer depends on whether raw gRPC receive buffers (allocated before the handler runs) dominate. If they do, follow-up work is needed: a separate ingest server with fewer workers, or streaming.
- **Should `pages_this_month` repair use "pages archived in window" (lenient, ignores deleted pages) or leave the page counter alone and only fix leaked reservations?** The design picks the lenient recount. The user may prefer to only lower by the leak count.
- **Identity of the third OOM-killed container (about 350 MB).** Likely `api-gateway`; confirm from the `docker inspect` cgroup id before deciding whether it needs work.
- **`server-app` 2 GB OOM root cause.** Unknown. The task produces a profile and a recommendation. A separate change may follow.

## Results (recorded during implementation)

### 0.1 — Host RAM headroom (2026-12-21, read-only SSH)

- Host: 11.96 GB RAM, 4 GB swap; `free -m`: 7.4 GB used, 2.97 GB free, 4.53 GB available, **1.77 GB swap in use**.
- `docker stats --no-stream`: `archive-service` 987 MiB / 1 GiB (96.4%), `server-app` 1.88 GiB / 2 GiB (94.1%), `api-gateway` 452 MiB / 512 MiB (88.3%), `search-service` 355 MiB / 512 MiB, `mysql` 847 MiB / 2 GiB. Container total ≈ 6.04 GiB.
- Sum of all container limits today: 9.25 GiB → with archive-service at 2G it becomes 10.25 GiB, under the 11.66 GiB physical. Worst case (all at limit + daemon overhead) ≈ 11.9 GiB with 2.3 GB swap absorbing the peak.
- **Verdict: 2G for `archive-service` fits** (headroom drops to ~3.5 GiB). Caveat: the container hit 96% again ~4 h after its last restart (RestartCount 30 in ~6.6 days ≈ one OOM every ~5.3 h) — looks like accumulation, so 2G is relief, not a cure; D8 is the real fix.
- Needs sudo (user): `sudo journalctl -k --no-pager | grep -iE "oom|killed process"` for definitive kernel-log OOM lines.

### 3.8 — Third OOM-killed container identified

- **`pagepocket-api-gateway-1`** — confirmed docker-side: the only running container with `"OOMKilled": true` (512 MiB limit, killed 2026-12-14 18:03:29 Z at deploy time, auto-restarted 0.33 s later).
- Process tree shows a worker-leak pattern: master plus two `spawn_main` workers from Dec 17 and Dec 20 still alive, explaining growth toward 512 MiB.
- Definitive kernel-log cgroup mapping requires sudo (see above). `server-app` (single uvicorn process) and `search-service` (up 6 days, no restarts) are ruled out.
- Follow-up candidate outside this change: api-gateway worker leak / 512 MiB limit is tight (88% at rest).

### 3.1 — Ingest memory benchmark BASELINE (pre-single-parse)

Synthetic request: 150 MB = 5.0 MB HTML (300 asset refs) + 300 incompressible assets ≈ 145 MB; empty title so the `<title>` fallback parse runs (worst case); direct handler call, file-backed sqlite, fake R2 recording lengths only. Python 3.12.3 / bs4 4.12.3 / lxml 5.2.1, 12-core dev box. Measured on top of the section-1 quota-drift changes (page_processor.py unmodified vs HEAD `fff61e6`).

| Metric                                          | concurrency 1 | concurrency 2 |
| ----------------------------------------------- | ------------- | ------------- |
| PEAK_RSS_MB (ru_maxrss, container-OOM-relevant) | 296–303       | 490–491       |
| INGEST_WINDOW_PEAK_RSS_MB (sampler)             | 296.5–303.4   | 490.4–491.6   |
| handler-only Δ RSS                              | 57–64         | 103–104       |
| DURATION_S                                      | 0.17          | 0.27          |

- Direct-handler path is already far under the 600 MB / 1 GB targets; the production risk is the raw wire buffer (~150 MB/in-flight request) + C++→Python deserialization of the 256 MiB-capped message: estimated ~450–460 MB for one, ~760–830 MB for two — close to the 1G limit before boto3 upload-thread copies.
- **`request.ByteSize()` on a 150 MB upb message transiently allocates ~300 MB** (RSS 241.6 → HWM 541.6 MB measured). The admission gate (3.5) must compute request size from the payload fields (sum of `len(asset.data)` etc.), never via `ByteSize()`.
- lxml C-side allocations are invisible to tracemalloc (42 MB traced vs ~60 MB RSS delta); don't rely on Python-level profiling alone.
- Three full parses confirmed in current code: title fallback in `IngestPage`, rewrite soup, `text_soup` — rewrite soup still alive while text_soup is built. Text extraction skips only script/style/noscript; `<title>` text leaks into body/preview (golden-pinned).

### 3.2 — Golden tests

`test_page_processor_golden.py`: 28 corpus cases pin exact `(rewritten_html: bytes, preview_text, body_text)` from `sanitise_and_rewrite` (signature `(html_bytes, asset_map) -> tuple[bytes, str, str]`), plus `preview == body[:500]` invariant, plus `TestIngestTitleFallbackGolden` pinning the IngestPage title chain (row title, preview, meta.json title, stored index.html bytes) for `<title>`/empty-`<title>`/request-title cases. 4 tests, 60 subtests, all pass. Pinned lxml serialization quirks: bare `<source>` becomes a container, attribute reordering, self-closing `<img/>`. Rewriter touches only img/script/link/source/video/audio × src/href/data-src (`<a href>`/`<iframe src>` never rewritten).

### 3.3–3.6 — Benchmark AFTER figures (post single-parse + admission gate)

|                             | concurrency 1   | concurrency 2   |
| --------------------------- | --------------- | --------------- |
| PEAK_RSS_MB after           | **292.8–293.6** | **480.5–481.5** |
| PEAK_RSS_MB baseline        | 296–303         | 490–491         |
| DURATION_S after / baseline | 0.11 / 0.17     | 0.19 / 0.27     |

**Targets met**: 293 MB < 600 MB (one), 481 MB < 1G (two), both at or slightly below baseline. Admit-wait path verified (budget 50–100 MB, 2 concurrent): strict serialisation, both succeed, peak 486–487 MB. The ~99 MB two-ingest residual is glibc allocator retention (freed pages not returned to the OS between ingests), not live payload. Production wire-buffer risk unchanged (~150 MB/in-flight request, gRPC-transport scope) — headroom covers it.

Implementation notes:

- `sanitise_and_rewrite` now returns `(rewritten_html, title_fallback: str | None, preview_text, body_text)`; the separate IngestPage title parse is gone; golden tests pass byte-identical.
- **Bind-once deviation (measured):** the literal "bind every payload into local tuples up front" regressed +115 MB — upb materialises a fresh `bytes` per `.data` access but does not cache them, so the eager list is a second full copy. Replaced with per-upload binding (one materialisation per payload at upload time, ≤ pool-size copies alive). Documented in code with the measurement.
- `IngestBudget` (`ingest_budget.py`): process-wide condition-variable semaphore over bytes; `INGEST_MEMORY_BUDGET_BYTES` default 384 MiB, `INGEST_ADMISSION_WAIT_SECONDS` default 300; acquire `min(total_size, budget)` computed from field sums (never `ByteSize()`) before the reserve; released in `finally`; `UNAVAILABLE` on deadline-capped timeout; waits >1 s logged at WARNING. Upload pool default 4 (`R2_UPLOAD_CONCURRENCY`).

### 3.7 — `server-app` OOM root cause (profiling report)

Single uvicorn process (no `--workers`), 2 GB limit, mem_swappiness 0; assemblies bounded to 2 concurrent; push single-flight is per-session only — two sessions can push concurrently.

The push path materialises the full payload ~5–6×: all assets read into RAM → protobuf `Asset` arena copy → `IngestPageRequest` deep copy → per-attempt `SerializeToString` → gRPC C-core send buffers, and holds ~3× for the entire RPC (up to 3 × 600 s on retry) while the caller frame retains all merged/converted HTML. Measured with a 252 MiB synthetic (just under the 254 MiB cap):

| Stage                       | RSS                                          |
| --------------------------- | -------------------------------------------- |
| payload built               | 291 MB                                       |
| + `asset_msgs` (upb arena)  | 545 MB                                       |
| + request built (deep copy) | 797 MB                                       |
| + serialized                | 1062 MB                                      |
| RPC in flight               | **peak 1579 MB (~6× payload)**               |
| two concurrent pushes       | **peak 3060 MB → deterministic OOM at 2 GB** |

Root cause: payload size × concurrency multiplier, not a leak. Matches production kill pattern; a stuck RPC pins 0.8–1.6 GB for up to 30 min.

Recommendation:

1. In this change (trivial, contained in `archive_client.py`): process-wide push budget — only one in-flight `push_to_archive` above ~64 MB payload; drop `request_kwargs`/`asset_msgs` after request build; release `merge_results` before push where the ZIP-fallback path allows. Lowers the floor for stuck RPCs; peak (arena+serialize moment) is irreducible with unary whole-message API.
2. Follow-up change: client-streaming ingest RPC (proto pattern exists: `ExportPage` server-streaming) — drops client to ~1× payload and also fixes archive-service's own exposure.
3. Optional stopgap: lower the 254 MB payload cap (peak scales linearly). User-visible trade-off — user's call.

### 6.1–6.5 — Production rollout record (2026-12-21)

- Deploy: commit `87db4ca` (cherry-pick of local `56ba2b1` onto origin/pagepocket), CI + deploy green; alembic `003 -> 004` ran on archive_db; archive-service recreated at 2G, 0 restarts; admin grant re-run (`pagepocket_admin` + SELECT on archive_db.quota_reservations); ledger empty and draining; sweep job active (released=0); no title DataErrors; no kernel OOM lines post-deploy.
- Repair: backup `archive_db_pre-repair_20261221_161130.sql.gz` (sha256 `231a5bac…`) + snapshot `quota-snapshot-20261221_161227.json` (62 rows) under `/home/siim/backups/mysql/`; apply changed 62 rows, reclaimed 1.5 GB bytes + 173 pages, 0 raised; post-apply dry run: 0 drift across 419 rows; admin dashboard drift warnings gone; ledger 0 rows.
- Known pre-existing issue (not this change): search-service rejects >4 MiB index payloads while ingest caps body text at 16 MiB − 4096 → some pages stay `search_indexed=False`; follow-up candidate.
- Follow-up candidates from profiling: server-app push-path payload multiplier (~6×, streaming ingest recommended); api-gateway 512 MiB worker leak.
