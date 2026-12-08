# server-storage-quotas Specification

## Purpose

TBD - created by archiving change server-public-launch-hardening. Update Purpose after archive.

## Requirements

### Requirement: Per-client stored-byte quota

The server SHALL cap the total bytes stored by one API client at `max_storage_per_client_mb` (default 5120 MB). Usage MUST be the sum of `total_size` over the client's non-expired sessions, including the session being written. Session creation MUST be refused when the client is already at or above its quota. A resource or HTML chunk upload that would push the client over its quota MUST be refused before any byte is persisted. Refusals SHALL use HTTP 507 with `error: "storage_quota_exceeded"`, `used_bytes` and `quota_bytes`.

#### Scenario: Upload within quota succeeds

- **WHEN** a client using 1 GB of a 5 GB quota uploads a 10 MB resource
- **THEN** the upload is stored and the response is the normal success response

#### Scenario: Upload crossing the quota is refused

- **WHEN** a client using 5119 MB of a 5120 MB quota uploads a 2 MB resource
- **THEN** the server responds 507 with `error` `storage_quota_exceeded`, `used_bytes` and `quota_bytes`
- **AND** no file or resource row is created for that upload

#### Scenario: Session creation at quota is refused

- **WHEN** a client whose usage equals its quota calls `POST /api/v1/sessions`
- **THEN** the server responds 507 `storage_quota_exceeded` and creates no session row or directory

#### Scenario: Expired sessions do not count

- **WHEN** a client's sessions in `expired` status total 4 GB and its other sessions total 1 GB
- **THEN** the client's measured usage is 1 GB

### Requirement: Per-network registration volume caps

Registration SHALL be limited per client network per day as well as per minute. The server MUST apply a daily registration limiter keyed by client network (`registration_per_ip_daily_limit`, default 20 per 24 h) in addition to the existing per-minute limiter. All IP-keyed limiters MUST key IPv6 clients by their /64 prefix and IPv4 clients by their full address. A registration without a `client_id` MUST consume a per-instance budget keyed by the client network, so omitting the identifier grants no extra registrations.

#### Scenario: Daily cap reached

- **WHEN** a single IPv4 address has completed 20 registrations in the trailing 24 hours and sends another
- **THEN** the server responds 429 `rate_limit_exceeded` with a bounded `Retry-After`

#### Scenario: IPv6 rotation within a /64

- **WHEN** registrations arrive from `2001:db8:1:2::1`, `2001:db8:1:2::2`, … (same /64) exceeding the per-minute limit
- **THEN** they share one limiter bucket and the excess requests receive 429

#### Scenario: Omitting client_id grants no extra budget

- **WHEN** a caller exhausts its network's no-`client_id` instance budget and registers again without `client_id`
- **THEN** the server responds 429

### Requirement: Short retention for never-used clients

Client records that never created a session SHALL be removed after a short window. The server MUST delete client rows with no sessions whose last authentication (or creation, if never authenticated) is older than `orphaned_api_key_age_days`, default 7.

#### Scenario: Unused registration is reaped

- **WHEN** a client registered 8 days ago, never authenticated since, and has no sessions
- **THEN** the periodic cleanup deletes the client row

### Requirement: Global soft limit for new sessions

The server SHALL refuse new sessions before the volume reaches the hard upload-reject threshold. When storage-volume usage is at or above `disk_soft_limit_new_sessions_pct` (default 85, which MUST be lower than `disk_reject_uploads_threshold_pct`), `POST /api/v1/sessions` MUST return 507 with `error: "storage_soft_limit"` and a `Retry-After` header. Uploads to sessions that already exist MUST continue to be accepted until the hard threshold. A failed disk probe MUST NOT block requests (fail-open).

#### Scenario: Soft limit reached

- **WHEN** volume usage is 87% and a client creates a session
- **THEN** the server responds 507 `storage_soft_limit` with `Retry-After`

#### Scenario: In-flight session continues under soft limit

- **WHEN** volume usage is 87% and a client uploads a resource to its existing `scraping` session
- **THEN** the upload is accepted

#### Scenario: Misconfigured thresholds rejected at startup

- **WHEN** `disk_soft_limit_new_sessions_pct` is greater than or equal to `disk_reject_uploads_threshold_pct` (and both are non-zero)
- **THEN** the server refuses to start with a configuration error

### Requirement: Maximum active-session lifetime

Sessions SHALL NOT be kept in an active status indefinitely. The periodic cleanup MUST mark any session in `scraping` or `uploading` status whose `created_at` is older than `max_active_session_age_hours` (default 6) as `failed` with an error message stating the lifetime was exceeded. This MUST apply regardless of recent upload activity, so such sessions become eligible for failed-session eviction.

#### Scenario: Trickle-kept session expires

- **WHEN** a session was created 7 hours ago and has received an upload every 10 minutes
- **THEN** the next cleanup run marks it `failed` with a lifetime-exceeded message

#### Scenario: Young active session untouched

- **WHEN** a session in `uploading` status was created 1 hour ago
- **THEN** the lifetime rule does not change its status
