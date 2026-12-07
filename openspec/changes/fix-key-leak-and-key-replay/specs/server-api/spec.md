## MODIFIED Requirements

### Requirement: Client Registration

The server SHALL provide a `POST /api/v1/auth/register` endpoint that allows extensions to register and obtain an API key automatically. The user never sees or manages API keys. The API key SHALL be disclosed exactly once, in the `201` response of the registration that created it. The server SHALL NOT disclose the API key of an already-registered client identifier to any caller, because the identifier is not a secret. Malformed client identifiers SHALL be rejected before touching rate-limiter buckets or the database. A race between two concurrent registrations of the same identifier SHALL resolve to a single owner and `409 Conflict` for the loser, never a `500`.

#### Scenario: Successful registration

- **WHEN** a client sends a POST request to `/api/v1/auth/register` with a unique client identifier (e.g., extension instance ID)
- **THEN** the server creates a new user record with a generated API key
- **AND** returns a 201 response with the API key

#### Scenario: Re-registration with an existing client identifier does not disclose the key

- **WHEN** a client sends a POST request to `/api/v1/auth/register` with a client identifier that already exists
- **THEN** the server returns a 409 response with an error body (e.g., `{"error": "client_id_taken"}`) and no API key material
- **AND** no new user record is created
- **AND** the existing client's API key, sessions, and cloud binding remain unchanged

#### Scenario: Concurrent registration of the same identifier

- **WHEN** two registration requests with the same new client identifier race past the existence check
- **THEN** exactly one returns 201 with its API key
- **AND** the other returns 409 (unique-constraint violation mapped to 409, not 500)

#### Scenario: Malformed client identifier is rejected

- **WHEN** a client sends a registration request whose client identifier is empty, longer than 255 characters, or contains control characters
- **THEN** the server returns a 422 validation response
- **AND** no rate-limiter bucket is created for the malformed value and no database query for it is executed

#### Scenario: Registration rate limiting

- **WHEN** a client sends more than 5 registration requests per minute from the same IP address
- **THEN** the server returns a 429 response with a retry-after header
- **AND** no new user records are created until the rate limit expires
