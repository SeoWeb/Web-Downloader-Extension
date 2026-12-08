## ADDED Requirements

### Requirement: Refresh Single-Flight Holds Across Server Processes

The guarantee that concurrent requests presenting the same `pp_refresh` cookie trigger at most one upstream refresh SHALL hold across every server process serving the BFF, not only within one process. Production SHALL therefore run exactly one Next.js server process (no pm2 cluster mode, `instances` greater than 1, or equivalent), unless the single-flight is backed by a lock shared by all processes (e.g. a Redis `SET NX` keyed by the refresh-token hash).

#### Scenario: Process-manager config cannot fork multiple servers

- **WHEN** the repository's process-manager configuration for the frontend is inspected
- **THEN** it MUST NOT specify cluster mode or more than one instance while single-flight is process-local

#### Scenario: Concurrent refreshes do not trip reuse detection

- **WHEN** several concurrent requests with the same expired `pp_access` and valid `pp_refresh` arrive at the production frontend
- **THEN** exactly one `/auth/refresh` call MUST reach the gateway and the user MUST stay signed in (no refresh-token reuse revocation)
