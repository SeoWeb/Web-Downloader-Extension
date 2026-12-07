## ADDED Requirements

### Requirement: Compose-explicit proxy trust

The monolith deployment configuration SHALL set `TRUST_PROXY` explicitly in `server/docker-compose.yml`'s `environment:` block with a default of `true`, so a fresh checkout boots with proxy trust enabled without relying on the untracked host `server/.env`. An explicit `TRUST_PROXY` value in the compose project's `.env` (host override) SHALL still take precedence via variable interpolation.

#### Scenario: Fresh checkout defaults to trusting the proxy

- **WHEN** the monolith container is started from a clean checkout with no `TRUST_PROXY` in the host environment or `.env`
- **THEN** `TRUST_PROXY` inside the app container MUST be `true`
- **AND** the registration limiter keys derive the client IP from the rightmost `X-Forwarded-For` entry set by nginx

#### Scenario: Host override remains authoritative

- **WHEN** the compose project `.env` explicitly sets `TRUST_PROXY=false`
- **THEN** the app container MUST receive `TRUST_PROXY=false` (the host value wins over the compose default)

### Requirement: Production fail-fast on untrusted proxy

The monolith SHALL refuse to boot when it runs with `ENVIRONMENT=production` and `TRUST_PROXY` is disabled: startup validation (in the existing application lifespan) MUST raise a fatal configuration error naming the fix, before the server accepts requests. This is deliberately stricter than the gateway's `gateway-proxy-trust` drift alarm, which fails open: an undetected monolith proxy-trust regression silently collapses all rate-limit buckets into one, so it must block startup instead of alarming.

#### Scenario: Production boot with proxy trust disabled fails

- **WHEN** the monolith starts with `ENVIRONMENT=production` and `TRUST_PROXY=false`
- **THEN** startup MUST fail with a configuration error that names `TRUST_PROXY` and the remediation
- **AND** no HTTP endpoints are served

#### Scenario: Development boot without proxy trust is unaffected

- **WHEN** the monolith starts with `ENVIRONMENT` unset or `development` and `TRUST_PROXY=false` (or unset, defaulting to false)
- **THEN** the server MUST start normally using the peer address for client IP resolution

### Requirement: Mechanically verifiable proxy trust in the runbook

The production runbook (`scripts/prod/README.md`) SHALL document a single concrete command that verifies the effective `TRUST_PROXY` value inside the running monolith container, so the manual checklist step does not depend on prose interpretation.

#### Scenario: Operator verifies with one command

- **WHEN** an operator follows the runbook's proxy-trust verification step
- **THEN** the runbook MUST provide a `docker exec` command that prints the effective `TRUST_PROXY` value from the running app container
- **AND** the expected output (`true`) is stated next to the command
