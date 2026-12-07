## MODIFIED Requirements

### Requirement: Login

The Auth Service SHALL expose an `AuthService.Login` RPC that authenticates a user by email + password and issues tokens. Every failed login SHALL perform a bcrypt-comparable verification operation so that response timing does not reveal whether an email is registered: unknown emails (and accounts whose `password_hash` is `NULL`, e.g. Google-only accounts) SHALL run exactly one bcrypt verify against an internal dummy hash whose result is discarded, matching the work done on the wrong-password path.

#### Scenario: Successful login

- **WHEN** `Login` is called with credentials matching a stored user
- **THEN** the service MUST verify the password against the bcrypt hash in constant time
- **AND** return an `AuthResponse` with fresh `access_token` (JWT, 1-hour expiry) and a newly minted `refresh_token` persisted to `refresh_tokens` with a 30-day expiry

#### Scenario: Wrong credentials

- **WHEN** `Login` is called with a non-existent email or incorrect password
- **THEN** the service MUST return `UNAUTHENTICATED` with message `"invalid credentials"` (identical for both cases to avoid user enumeration)

#### Scenario: Unknown email performs a dummy bcrypt compare

- **WHEN** `Login` is called with an email that has no stored user
- **THEN** the service MUST execute exactly one bcrypt verify operation (same configured cost as real verification) against an internal dummy hash, discarding the result
- **AND** return `UNAUTHENTICATED` with message `"invalid credentials"`

#### Scenario: Google-only account performs a dummy bcrypt compare

- **WHEN** `Login` is called for a stored user whose `password_hash` is `NULL`
- **THEN** the service MUST execute exactly one bcrypt verify operation against the internal dummy hash, discarding the result
- **AND** return `UNAUTHENTICATED` with message `"invalid credentials"`
