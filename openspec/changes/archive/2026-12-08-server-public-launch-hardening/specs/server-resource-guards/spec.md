## MODIFIED Requirements

### Requirement: Docker memory limit enforcement

The server container SHALL be configured with a memory limit to prevent unbounded RAM consumption from crashing the host system. When the limit is exceeded, the container SHALL be terminated by the OOM killer and restarted automatically. It MUST NOT be left hung, so the compose configuration MUST NOT set `oom_kill_disable`.

#### Scenario: Container memory is capped

- **WHEN** the Docker Compose configuration is applied
- **THEN** the app service has a memory limit set (default 2 GB)

#### Scenario: OOM results in restart, not a hang

- **WHEN** the container exceeds its memory limit
- **THEN** the kernel OOM killer terminates the process
- **AND** the container restart policy brings the service back without operator action
- **AND** the compose file contains no `oom_kill_disable` setting

#### Scenario: Swap is disabled

- **WHEN** the Docker Compose configuration is applied
- **THEN** the app service has `mem_swappiness` set to 0 to prevent masking memory issues with swap

### Requirement: Disk-space-aware cleanup

The cleanup service SHALL monitor disk usage and trigger aggressive cleanup when usage exceeds a configurable threshold. Eviction order MUST be fair across tenants. Being the largest legitimate consumer MUST NOT by itself cause a client's data to be evicted first.

#### Scenario: Normal cleanup when disk usage is below threshold

- **WHEN** disk usage is below the cleanup threshold (default 80%)
- **THEN** the cleanup service performs its normal time-based cleanup only

#### Scenario: Aggressive cleanup eviction order

- **WHEN** disk usage exceeds the cleanup threshold
- **THEN** the aggressive pass evicts, until usage falls below the threshold, in this order: fully expired sessions (oldest expiry first); `failed` sessions (oldest first); `ready` sessions of clients whose stored bytes exceed `max_storage_per_client_mb` (oldest first); then all remaining `ready` sessions by nearest `expires_at` first
- **AND** sessions in `scraping`, `uploading` or `assembling` status are never evicted by this pass

#### Scenario: Heavy client within quota is not singled out

- **WHEN** aggressive cleanup reaches the final pass, client A stores 4 GB (within quota) in sessions expiring in 20 days, and client B stores 100 MB in a session expiring in 2 days
- **THEN** client B's session is evicted before client A's sessions

#### Scenario: Cleanup threshold is configurable

- **WHEN** the `disk_cleanup_threshold_pct` config value is set to `90`
- **THEN** aggressive cleanup triggers when disk usage exceeds 90%

#### Scenario: Disk usage is logged after cleanup

- **WHEN** the cleanup service completes a run
- **THEN** the current disk usage percentage and bytes freed are logged at INFO level

## ADDED Requirements

### Requirement: Race-free session quota admission

The per-client session-creation quotas (active-session cap and rolling daily cap) SHALL hold under concurrent requests. The server MUST serialize the count-and-insert for a given client (for example by locking the client row for the duration of the transaction), so N concurrent creates can never produce more sessions than the cap allows. Requests from different clients MUST NOT serialize against each other.

#### Scenario: Concurrent creates at the boundary

- **WHEN** a client with 19 active sessions (cap 20) sends 5 concurrent `POST /api/v1/sessions` requests
- **THEN** exactly one succeeds and the other four receive 429 `session_limit_exceeded`
- **AND** the client has exactly 20 active sessions afterwards

### Requirement: Secure configuration defaults

The server configuration SHALL NOT ship credential or origin defaults that are insecure or misleading. The MySQL connection string MUST have no built-in default containing credentials, and startup MUST fail with a clear configuration error when it is unset. The example environment file MUST use placeholder credentials and MUST NOT list wildcard `CORS_ALLOWED_ORIGINS` entries that the exact-match origin list cannot honor. Extension origins are governed by `CORS_EXTENSION_ORIGIN_REGEX`. Production enforcement of `TRUST_PROXY` is specified by the `monolith-proxy-trust` capability (change `harden-login-security`) and is not restated here.

#### Scenario: Missing DSN fails fast

- **WHEN** the server starts without `MYSQL_CONNECTION_STRING`
- **THEN** startup fails with an error naming the missing setting
- **AND** no connection is attempted with a default `root:password` credential

#### Scenario: Example env file is safe to copy

- **WHEN** an operator copies `server/.env.example` without editing it
- **THEN** it contains no working credential and `CORS_ALLOWED_ORIGINS` is an empty list
