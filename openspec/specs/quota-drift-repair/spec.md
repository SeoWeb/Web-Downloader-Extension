# Quota Drift Repair Specification

## Purpose

An operator-run reconciliation script that compares the `user_quotas` counters against expected values derived from stored pages plus pending reservations. It reports drift by default and repairs it only under explicit gating: `--apply`, evidence of a recent backup, a pre-change JSON snapshot, and lowering-only semantics unless `--allow-increase` is given.

## Requirements

### Requirement: Drift Report (Dry Run by Default)

An operator script `scripts/prod/repair-quota-drift.py` SHALL compute the expected value of each user's quota counters:

- `expected_bytes = SUM(pages.size_bytes) + SUM(quota_reservations.bytes)`
- `expected_pages = COUNT(pages archived in the current quota window) + COUNT(pending reservations in the current window)`

The current quota window is `archived_at >= quota_reset_at - 30 days`.

Without explicit flags the script SHALL only report. For each drifting user it SHALL print an 8-character user-id prefix, the meter value, the expected value, and the delta for both counters. It SHALL also print totals. It SHALL make no writes.

#### Scenario: Dry run reports and writes nothing

- **WHEN** the script runs without `--apply`
- **THEN** it MUST print every user whose counters differ from the expected values, plus totals
- **AND** `user_quotas` MUST be unchanged

#### Scenario: Refuses to run without the ledger

- **WHEN** `archive_db.quota_reservations` does not exist
- **THEN** the script MUST exit non-zero without reporting or writing, stating that the reservation ledger must be deployed first

### Requirement: Guarded Repair Apply

With `--apply`, the script SHALL first require evidence of a recent database backup and SHALL write a JSON snapshot of every `user_quotas` row it is about to change. It SHALL then, per user in its own transaction, lock the quota row `FOR UPDATE`, recompute the expected values under the lock, and set the counters. By default it SHALL only lower counters. Raising a counter SHALL require `--allow-increase`. The script SHALL be idempotent. Running it against production SHALL require explicit user approval.

#### Scenario: Apply lowers leaked counters

- **WHEN** the script runs with `--apply` and a user's `total_bytes` exceeds the stored bytes plus pending reservation bytes
- **THEN** that user's `total_bytes` MUST be set to the expected value, and `pages_this_month` likewise when it exceeds its expected value
- **AND** the pre-change row MUST appear in the JSON snapshot

#### Scenario: Pending reservations are preserved

- **WHEN** a user has an in-flight reservation while the repair runs
- **THEN** the repaired `total_bytes` MUST still include that reservation's bytes

#### Scenario: Under-counted rows are not raised by default

- **WHEN** a user's counter is below its expected value and `--allow-increase` is not given
- **THEN** the row MUST be reported and left unchanged

#### Scenario: Second run is a no-op

- **WHEN** the script runs with `--apply` a second time with no ingest activity in between
- **THEN** it MUST report zero drifting users and make no writes

#### Scenario: Missing backup blocks apply

- **WHEN** `--apply` is given without a backup file younger than one hour (or explicit operator confirmation)
- **THEN** the script MUST exit non-zero without writing
