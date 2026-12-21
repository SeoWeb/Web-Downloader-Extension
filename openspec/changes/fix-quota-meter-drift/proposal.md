## Why

The storage meter (`archive_db.user_quotas.total_bytes`) is drifting above the bytes users actually store, and free users near the 500 MB limit are being refused uploads for storage they don't have. `storage-usage-display` D2 chose to trust the counter and left reconciliation for later. Production evidence now shows the counter cannot be trusted.

**Verified production findings (2026-12-21)**

- **Drift:** 15 of ~430 users have `total_bytes > SUM(pages.size_bytes)`, about 1.55 GB in total. The worst case is a meter of 324.9 MB against 54.31 MB stored. Each leak is one whole reservation: `pages_this_month` exceeds the user's page count by the same number of leaks.
- **Ingest order:** since commit `a038a02` (2026-10-16), ingest runs reserve (committed) → sanitise → R2 upload → confirm+insert. Any exit between reserve and confirm that skips the refund leaks the whole reservation.
- **(A) OOM kills mid-ingest.** The kernel log shows six memory-cgroup OOM kills of `archive-service` in about 31 h, each at roughly 1 GB anon-rss, which is the container's 1G limit. Each kill matches a leak to the second. For example, 2026-12-21 00:05:29 UTC matches user `430674cd`, whose drift is exactly one page of 150.96 MB. The container has restarted 30× since 12-14 with no deploys. The server's retries after a crash get "connection refused", so each crash leaks one reservation. The service does not handle SIGTERM gracefully.
- **(B) Title too long.** pymysql `DataError 1406 "Data too long for column 'title'"` occurred 12 times; one user lost 270 MB this way. `pages.title` is `String(500)` and the title is never truncated. `DataError` is not an `IntegrityError`, so the reservation is not refunded and the uploaded R2 objects are orphaned.
- **(C) Other unrefunded exceptions.**
  - `sanitise_and_rewrite` and `_text_document_extract` run after reserve but outside the refunding `try`.
  - Any non-`IntegrityError` at confirm/insert leaks. One example is a deadlock: `DeletePage` locks page then quota, while confirm locks quota then page.
  - `_release_reservation` swallows its own failures, which makes them invisible.
- **(D) Partial refunds in `confirm_quota`.** The over-pages branch refunds only `pages_this_month`. The over-bytes branch refunds only `total_bytes`.
- **Other OOM kills in the same window:** `server-app` (uvicorn) was killed at its 2 GB limit 4× and user captures failed. A third Python container (about 350 MB, probably `api-gateway`; unconfirmed) was also killed.

## What Changes

- **Refund correctness in `IngestPage`:**
  - Truncate `title` (and any other bounded string column fed from request data) to the column limit before insert.
  - Wrap everything after the reserve in one refunding `try/except Exception`, with R2 cleanup.
  - Fix both `confirm_quota` branches so they release the whole reservation.
  - Make `DeletePage` take the quota row lock before touching the page row, the same order confirm uses.
  - Log refund failures loudly with a stable marker. A failed refund is no longer final: the reservation ledger keeps it for the sweeper to retry.
- **Crash-safe quota reservations (new):**
  - A `quota_reservations` ledger table (alembic `004`). Each reservation is written in the same transaction as the meter increment and removed atomically by confirm or refund.
  - A new internal `SweepStaleReservations` maintenance RPC, driven by the existing `archive-maintenance` sidecar, refunds stale reservations and deletes their R2 prefix.
  - On boot, the service reclaims reservations left by a previous process.
  - A confirm whose reservation was already swept aborts cleanly instead of inserting.
- **Graceful shutdown:** a SIGTERM handler stops accepting RPCs and drains in-flight ingests up to a grace period. The prod compose file gets a matching `stop_grace_period`.
- **Ingest memory reduction:**
  - A byte-budget admission limit on concurrent ingests.
  - Parse the HTML once, not three times.
  - Avoid repeated materialisation of protobuf `bytes` fields.
  - Release request payload references early.
  - Measure peak RSS with a synthetic 150 MB session before and after.
  - Profile the `server-app` 2 GB OOM (may split into a follow-up change).
- **One-off drift repair (ops):** a new `scripts/prod/repair-quota-drift.py`. It is a dry run by default. With `--apply` and a pre-run backup, it resets each user's counters to stored pages plus pending reservations. It runs only after the ledger is deployed, and only on explicit user approval.
- **Optional stopgap (user approval + host free-RAM check):** raise the `archive-service` memory limit from 1G to 2G in `pagepocket/docker-compose.prod.yml`.

## Capabilities

### New Capabilities

- `quota-reservation-ledger`: a durable record of in-flight quota reservations. It covers:
  - atomic create with the meter increment, and atomic finalise on confirm or refund;
  - the stale-reservation sweep RPC and its sidecar schedule;
  - boot-time reclaim;
  - the "reservation swept before confirm" abort path.
- `quota-drift-repair`: the operator-run reconciliation script. It covers dry-run reporting, the backup requirement, the repair formula (pages plus pending reservations), and its gating.

### Modified Capabilities

- `pagepocket-archive-service`:
  - **Quota Enforcement:** every failure path after the reserve releases the full reservation (both counters), and confirm's over-limit branches refund both counters.
  - **Page Ingestion:** over-long titles are truncated instead of failing the insert.
  - **Page Deletion:** the quota row is locked before the page row is deleted.
  - **New requirements:** graceful shutdown drain, and bounded ingest memory.

## Impact

- **Code:**
  - `pagepocket/services/archive-service/`: `servicer.py` (IngestPage, DeletePage, new RPC), `quota.py`, `models.py` (new `QuotaReservation`), `main.py` (signal handling, boot reclaim), `page_processor.py` (single parse), and a new `alembic/versions/004_quota_reservations.py`.
  - `pagepocket/proto/archive.proto`, plus regenerated stubs.
  - `scripts/prod/archive-maintenance/loop.py` (new schedule).
  - The new `scripts/prod/repair-quota-drift.py`.
  - `scripts/prod/README.md` (runbook section).
  - Optional: `pagepocket/services/admin-service/queries.py` and `scripts/prod/admin-page/app.js` (pending-reservation visibility).
- **Config:** `pagepocket/docker-compose.prod.yml` gets `stop_grace_period` for `archive-service` and new sidecar env vars; the optional memory-limit change is listed above.
- **Database:** a new `archive_db.quota_reservations` table (alembic `004`). Deploy needs `alembic upgrade head` for `archive_db`.
- **APIs:** the new internal-only RPC `ArchiveService.SweepStaleReservations`, which is not proxied by the gateway. No public API changes.
- **Ops:** a one-off production data repair of `user_quotas`, run only with explicit user approval after deploy.
- **Supersedes:** `storage-usage-display` D2's parked "reconciliation" item. The meter stays counter-based, but the counter becomes crash-safe and repaired.
