# Startup Resilience Specification

## Purpose

Governs cold-start robustness of the server deployment: a tolerant MySQL healthcheck window, an application-side wait loop on the database port before launch, and a delayed, bounded restart policy.

## Requirements

### Requirement: Database healthcheck allows full initialization

The MySQL healthcheck SHALL include a `start_period` of at least 30 seconds and a `retries` count of at least 10, so that Docker ignores transient failures while MySQL completes user setup, permission grants, and socket creation on cold starts.

#### Scenario: Fresh volume cold start

- **WHEN** MySQL starts for the first time with an empty data volume
- **THEN** Docker SHALL NOT report the db service as unhealthy until at least 30 seconds have elapsed and 10 consecutive healthcheck failures occur

#### Scenario: Warm restart with existing data

- **WHEN** MySQL restarts with an existing data volume
- **THEN** the healthcheck SHALL pass normally within the standard interval, as initialization is fast

### Requirement: Application waits for database port before starting

The app container command SHALL poll the database TCP port (db:3306) in a loop before launching the application server, ensuring MySQL is accepting connections before any migration or query is attempted.

#### Scenario: Database ready immediately

- **WHEN** the app container starts and the database port is already accepting connections
- **THEN** the wait loop SHALL exit immediately and the application SHALL start without delay

#### Scenario: Database not yet ready

- **WHEN** the app container starts and the database port is not accepting connections
- **THEN** the app SHALL retry the port check every 1 second until it succeeds, and SHALL NOT start the application server until the connection succeeds

### Requirement: Restart policy includes a delay

The app service restart policy SHALL include a delay between restart attempts to avoid rapid crash loops that can overwhelm the database during startup.

#### Scenario: Application crashes on startup

- **WHEN** the app process exits with a failure code
- **THEN** Docker SHALL wait at least 5 seconds before restarting the container, and SHALL attempt at most 3 restarts before giving up

### Requirement: Storage writability preflight

The server SHALL verify at startup, before running migrations or accepting requests, that it can create, write, flush and delete a file in `storage_root` as its effective user. If this fails, startup MUST abort with an error that names the path, the effective uid/gid, the directory's owner and mode, and the required ownership.

#### Scenario: Unwritable storage bind mount

- **WHEN** the container runs as uid 10001 and the mounted storage directory is owned by another uid with mode 0755
- **THEN** startup fails with an error naming the storage path, uid 10001, the actual owner and mode
- **AND** no HTTP listener accepts requests

#### Scenario: Writable storage

- **WHEN** the storage directory is writable by the runtime user
- **THEN** the probe file is created and removed and startup continues

### Requirement: mTLS material readability preflight

When a gRPC service address is configured, startup validation SHALL confirm that every configured CA certificate, client certificate and client private key is readable by the runtime user, not merely that the file exists. If a file exists but is unreadable, startup MUST abort with an error naming the setting, the path, the runtime uid and the file mode.

#### Scenario: Private key mode 0600 owned by another user

- **WHEN** `ARCHIVE_SERVICE_ADDR` is set and `ARCHIVE_CLIENT_KEY` points to a file with mode 0600 owned by a different uid
- **THEN** startup fails with an error naming `ARCHIVE_CLIENT_KEY`, the path, the runtime uid and mode 0600
- **AND** the failure does not wait for the first gRPC call

#### Scenario: Readable material

- **WHEN** all configured certificate and key files are readable by the runtime user
- **THEN** validation passes

### Requirement: Health reflects storage writability

The health endpoint SHALL include a storage write probe in its status determination. The probe result MAY be cached for at most 30 seconds. If the probe fails, the public health response MUST report `degraded` without disclosing the cause, consistent with the trimmed public health contract. The cause MUST be logged at WARNING. Where the authenticated diagnostics endpoint exists, it MUST expose a `storage_writable` boolean.

#### Scenario: Storage becomes read-only at runtime

- **WHEN** the storage volume becomes unwritable after startup and `GET /api/v1/health` is called
- **THEN** the response status is `degraded`
- **AND** a WARNING log entry records the probe failure

#### Scenario: Probe is cached

- **WHEN** `GET /api/v1/health` is called twice within 30 seconds
- **THEN** at most one write probe is performed
