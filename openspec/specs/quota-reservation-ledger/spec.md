# Quota Reservation Ledger Specification

## Purpose

A durable record of every in-flight quota reservation so each reserved amount is either confirmed by a `pages` row or refunded: rows are written atomically with the meter increment, removed atomically on confirm or refund, and reservations left behind by a killed or crashed process are reclaimed by the stale-reservation sweep and boot-time reclaim.

## Requirements

### Requirement: Durable Reservation Record

Every quota reservation made by `IngestPage` SHALL be recorded in `archive_db.quota_reservations`. The row's id SHALL be the ingest's `page_id`. It SHALL record `user_id`, the reserved `bytes` and `pages`, the quota window (`quota_reset_at`) in effect, the reserving process's `instance_id`, and `created_at`. The row SHALL be inserted in the same transaction, under the same quota row lock, as the counter increment. A row SHALL exist exactly while its reservation is pending.

#### Scenario: Reserve writes counter and ledger atomically

- **WHEN** `IngestPage` reserves quota for a 10 MB ingest
- **THEN** `user_quotas.total_bytes` increases by 10 MB and `pages_this_month` by 1
- **AND** a `quota_reservations` row with `bytes = 10 MB`, `pages = 1`, and `id = <page_id>` is committed in the same transaction

#### Scenario: Rejected reserve leaves no ledger row

- **WHEN** the reserve is refused with `RESOURCE_EXHAUSTED`
- **THEN** no `quota_reservations` row MUST exist for the attempt and the counters MUST be unchanged

#### Scenario: Successful confirm removes the ledger row

- **WHEN** an ingest confirms and inserts its `pages` row
- **THEN** the reservation row MUST be deleted in the same transaction as the page insert

### Requirement: Idempotent Reservation Release

Releasing a reservation SHALL delete its ledger row and decrement the counters by the amounts stored in that row, in one transaction holding the quota row lock. The counters SHALL be decremented only if the row was actually deleted. A release of an already-released or confirmed reservation SHALL be a no-op. `pages_this_month` SHALL be decremented only when the reservation's recorded quota window equals the current `quota_reset_at`. Counters SHALL be floored at zero.

#### Scenario: Double release is a no-op

- **WHEN** the same reservation is released twice (e.g. by the ingest error path and then by the sweeper)
- **THEN** the counters MUST be decremented exactly once

#### Scenario: Release after monthly rollover

- **WHEN** a reservation made before the monthly rollover is released after `quota_reset_at` has been rolled forward
- **THEN** `total_bytes` MUST be decremented by the reserved bytes
- **AND** `pages_this_month` MUST NOT be decremented

### Requirement: Confirm Detects an Expired Reservation

The confirm transaction SHALL delete the ingest's reservation row before inserting the page. If no row was deleted, the reservation was already released by the sweeper or the boot reclaim. In that case the ingest SHALL NOT insert a `pages` row and SHALL NOT decrement the counters again. It SHALL clean up its R2 prefix best-effort and return gRPC `ABORTED`.

#### Scenario: Swept reservation aborts a late confirm

- **WHEN** an ingest reaches confirm after its reservation row was released by the stale-reservation sweep
- **THEN** no `pages` row MUST be inserted
- **AND** the counters MUST be unchanged by the confirm
- **AND** the service MUST return `ABORTED`

### Requirement: Stale Reservation Sweep

The Archive Service SHALL expose an internal `ArchiveService.SweepStaleReservations(stale_after_seconds, limit)` RPC that the gateway does not proxy. The RPC SHALL release, oldest first, up to `limit` reservations older than `stale_after_seconds` (default 1800), and SHALL best-effort delete each released reservation's R2 prefix `{user_id}/{id}/`. It SHALL return and log the number released, the bytes released, and any per-row errors. A failure on one row SHALL NOT stop the sweep. The `archive-maintenance` sidecar SHALL call this RPC on a configurable interval (default 300 s).

#### Scenario: Stale reservation from a killed process is refunded

- **WHEN** a reservation row is older than the stale threshold (e.g. its process was OOM-killed mid-upload)
- **THEN** the sweep MUST release it (both counters decremented by its amounts) and delete the row
- **AND** attempt deletion of `{user_id}/{id}/` in R2

#### Scenario: Fresh reservations are untouched

- **WHEN** the sweep runs while an ingest's reservation is younger than the stale threshold
- **THEN** that reservation MUST remain pending and the counters MUST be unchanged

#### Scenario: Sidecar schedules the sweep

- **WHEN** the `archive-maintenance` sidecar runs
- **THEN** it MUST call `SweepStaleReservations` every `RESERVATION_SWEEP_INTERVAL_SECONDS`
- **AND** log and absorb RPC failures without exiting

### Requirement: Boot-Time Reservation Reclaim

On startup, before accepting RPCs, the Archive Service SHALL release every reservation whose `instance_id` differs from its own newly generated `instance_id`, deleting each released reservation's R2 prefix best-effort. Reclaim SHALL be enabled by default and SHALL be disableable via `RESERVATION_BOOT_RECLAIM=false` for multi-replica deployments.

#### Scenario: Restart after OOM kill refunds the dead ingest

- **WHEN** archive-service is OOM-killed during an ingest and the container restarts
- **THEN** the dead ingest's reservation MUST be released before the new process serves its first RPC

#### Scenario: Reclaim disabled

- **WHEN** `RESERVATION_BOOT_RECLAIM=false`
- **THEN** startup MUST NOT release any reservation, and release MUST be left to the age-based sweep
