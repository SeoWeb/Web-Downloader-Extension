## MODIFIED Requirements

### Requirement: Frontend Deploys Are CI-Gated

The frontend deploy job SHALL depend on the CI gate (`needs: [changes, ci-gate]`) with a gate condition that does not require backend file changes, so no production frontend deploy can bypass CI. Whenever the job's `if:` expression uses a status-check function that disables the implicit "all needs succeeded" check (`!cancelled()`, `always()`, `failure()`), it SHALL explicitly require `needs.ci-gate.result == 'success'`. The same rule SHALL apply to every job that deploys to production (backend, frontend, monolith), and CI SHALL fail if any production-deploying job lacks it.

#### Scenario: Frontend deploy blocked on red CI

- **WHEN** the CI gate fails for the commit a frontend deploy would ship
- **THEN** the `deploy-frontend` job MUST NOT run

#### Scenario: Gate failure skips the backend and must not unblock the frontend

- **WHEN** a commit touches both `pagepocket/frontend/**` and backend paths, the CI gate fails (red, missing, or timed-out CI), and `deploy-backend` is therefore reported as `skipped`
- **THEN** `deploy-frontend` MUST NOT run, even though its `if:` accepts a `skipped` backend result

#### Scenario: Frontend-only change still gated and deployable

- **WHEN** a commit touches only `pagepocket/frontend/**`
- **THEN** the CI gate MUST evaluate it and a green run MUST allow `deploy-frontend` to proceed

#### Scenario: Ungated deploy job is rejected by CI

- **WHEN** a workflow change introduces or edits a production-deploying job whose `if:` uses `!cancelled()`/`always()` without `needs.ci-gate.result == 'success'`
- **THEN** the CI workflow-lint step MUST fail

### Requirement: Post-deploy health checks

Every deploy job SHALL verify the deployment before declaring success. The backend deploy job SHALL poll the gateway's `/api/v1/health` endpoint (with a bounded retry window) after restarting services, failing the job if the gateway does not become healthy. The frontend deploy job SHALL probe, on the loopback listener, (a) `/`, (b) at least one server-rendered dynamic route (e.g. `/login`) for a 200 with expected content, and (c) at least one BFF route that reaches the gateway (e.g. `GET /api/session` returning a well-formed JSON body); a 2xx/3xx on `/` alone SHALL NOT count as healthy. A frontend rollback SHALL restore the previous release as a unit — build output AND the dependency tree (`node_modules`) it was built against — so a dependency upgrade in the failed release cannot leak into the rolled-back one.

#### Scenario: Backend health check gates the deploy

- **WHEN** the backend deploy restarts the gateway and services
- **THEN** the job polls `/api/v1/health` until it returns 200 or the retry window expires
- **AND** an unhealthy deploy fails the workflow with the service logs surfaced

#### Scenario: Failed health check preserves rollback

- **WHEN** the post-deploy health check fails
- **THEN** the previously deployed SHA remains recorded on the host so the runbook rollback (re-deploying the previous SHA) is a single step

#### Scenario: Frontend probe catches a broken dynamic route

- **WHEN** a new frontend build serves `/` (e.g. a redirect or static shell) but a dynamic route or the BFF→gateway path returns 5xx
- **THEN** the frontend health gate MUST fail and trigger the rollback

#### Scenario: Rollback restores dependencies with the build

- **WHEN** a release that upgraded a framework dependency (e.g. Next 16.2.4 → 16.4.6) fails its health gate
- **THEN** the rolled-back frontend MUST run the previous `.next` against the previous `node_modules`, not the new lockfile's

#### Scenario: Rollback itself is verified

- **WHEN** the frontend rollback completes
- **THEN** the same health probe MUST run against the restored release and its result MUST be reported in the job log

### Requirement: One authoritative schema-migration mechanism

Schema management for the five pagepocket databases and the monolith database SHALL have exactly one authoritative mechanism in every environment: `alembic upgrade head` per service, run by the deploy step (or service entrypoint, or the documented monolith release procedure) before the service starts serving. `Base.metadata.create_all` SHALL be a dev/test-only convenience controlled by an explicit flag and SHALL NOT be coupled to the mTLS setting; production schema SHALL never be shaped implicitly. Before any production `alembic upgrade head` that has pending revisions, the deploy SHALL take a backup of each affected database and SHALL abort if the backup fails. Migrations SHALL follow expand/contract so that the previous release keeps working against the new schema; a migration that cannot (data-destructive or irreversible) SHALL be marked `IRREVERSIBLE:` in its docstring and require an explicit release-checklist sign-off. The operations runbook SHALL document a rollback procedure that combines re-deploying the previous SHA with restoring the pre-migration backup when the schema change is not backward compatible.

#### Scenario: Deploy applies pending migrations

- **WHEN** the deploy step runs and a service's migrations are behind head
- **THEN** `alembic upgrade head` applies the pending migrations before (or as) the service starts
- **AND** the deploy fails if a migration fails

#### Scenario: Prod cannot silently run create_all

- **WHEN** the services boot in an mTLS/prod configuration
- **THEN** schema creation does not depend on the mTLS flag's value
- **AND** implicit `create_all` is disabled unless an explicit dev-only flag is set

#### Scenario: Pre-migration backup is taken

- **WHEN** a production deploy finds pending alembic revisions for a database
- **THEN** a timestamped, SHA-tagged dump of that database MUST exist before the first `upgrade` runs
- **AND** a failed backup MUST abort the deploy before any schema change

#### Scenario: No pending migrations skips the backup

- **WHEN** every database is already at alembic head
- **THEN** the deploy MUST NOT take a pre-migration backup

#### Scenario: Previous release runs on the new schema

- **WHEN** a migration that is not marked `IRREVERSIBLE:` is applied and the release is then rolled back to the previous SHA without restoring the database
- **THEN** the previous release MUST start and pass its health checks

#### Scenario: Irreversible migration requires sign-off

- **WHEN** a new migration file drops a column/table, tightens nullability, or destroys data
- **THEN** CI MUST require the `IRREVERSIBLE:` marker in that file, and the release checklist MUST record the sign-off and the backup used

## ADDED Requirements

### Requirement: Production Secrets Have No Committed Defaults

Every secret consumed by a production container (database root and per-service passwords, `REDIS_PASSWORD`, `JWT_SECRET`, Google OAuth credentials, asset-token HMAC keys) SHALL be required by the production compose overlay using the `${VAR:?message}` form, so rendering the production config fails when the variable is unset. Every service that uses `JWT_SECRET` SHALL refuse to boot under `ENVIRONMENT=production` when it is unset or equal to the well-known development default — not only the gateway.

#### Scenario: Missing MySQL root password blocks prod render

- **WHEN** `docker compose -f docker-compose.yml -f docker-compose.prod.yml config` runs without `MYSQL_ROOT_PASSWORD` set
- **THEN** compose MUST fail with the overlay's error message instead of falling back to the base file's `pagepocket` default

#### Scenario: Auth service rejects the dev JWT secret in production

- **WHEN** auth-service (or any other `JWT_SECRET` consumer) starts with `ENVIRONMENT=production` and `JWT_SECRET=dev-secret-change-me`
- **THEN** it MUST exit with a configuration error before serving

#### Scenario: Development keeps working with defaults

- **WHEN** the base compose file is used without the production overlay
- **THEN** the development defaults MUST still apply and services MUST start
