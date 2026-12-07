# server-api (MODIFIED) — Delta Spec

## MODIFIED Requirements

### Requirement: Server Health Check

The server SHALL provide a `GET /api/v1/health` endpoint that returns server status without requiring authentication and without disclosing infrastructure details. The response body SHALL contain only a `status` field with value `ok` or `degraded`; MySQL connectivity state, server version, and storage capacity MUST NOT appear in the unauthenticated response and SHALL be available only via an authenticated diagnostics endpoint requiring a valid `X-API-Key`.

#### Scenario: Server is healthy

- **WHEN** a client sends a GET request to `/api/v1/health`
- **THEN** the server returns a 200 response with body `{"status": "ok"}`
- **AND** the response contains no version, MySQL, or storage capacity fields

#### Scenario: Server is degraded

- **WHEN** a client sends a GET request to `/api/v1/health` and the server has issues (e.g., MySQL unavailable or storage nearly full)
- **THEN** the server returns a 200 response with body `{"status": "degraded"}`
- **AND** the response does not disclose which component is degraded or why
- **AND** the extension treats `degraded` as available but logs the reason internally

#### Scenario: Diagnostics require authentication

- **WHEN** a client sends a GET request to `/api/v1/health/details` without a valid `X-API-Key` header
- **THEN** the server returns a 401 response and no infrastructure details

#### Scenario: Diagnostics with a valid API key

- **WHEN** a client sends a GET request to `/api/v1/health/details` with a valid `X-API-Key` header
- **THEN** the server returns a 200 response including MySQL connectivity status, storage available and total capacity, and server version
