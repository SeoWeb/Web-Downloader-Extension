## MODIFIED Requirements

### Requirement: User Registration

The Auth Service SHALL expose an `AuthService.Register` RPC that creates a new user with a unique email, a bcrypt-hashed password, and the default `free` plan, and SHALL respond non-enumerably: the response for an email that already exists MUST be indistinguishable from the response for a newly created account. Register MUST NOT issue access or refresh tokens in any case.

#### Scenario: Successful registration

- **WHEN** `Register` is called with a unique email, a password ≥ 8 characters, and a non-empty name
- **THEN** the service MUST create a row in `auth_db.users` with the bcrypt hash of the password, `plan='free'`, `is_verified=false`
- **AND** return a generic success response containing no tokens, identical in status and body shape to the duplicate-email response

#### Scenario: Email already in use

- **WHEN** `Register` is called with an email that already exists in `auth_db.users`
- **THEN** the service MUST return the same generic success response as a fresh registration (no `ALREADY_EXISTS` status, no distinguishing details)
- **AND** MUST NOT create a duplicate row
- **AND** MUST perform equivalent password-hashing work to the success path so response timing does not reveal account existence

#### Scenario: Invalid input

- **WHEN** `Register` is called with a malformed email or password shorter than 8 characters
- **THEN** the service MUST return `INVALID_ARGUMENT`

### Requirement: Login

The Auth Service SHALL expose an `AuthService.Login` RPC that authenticates a user by email + password and issues tokens.

#### Scenario: Successful login

- **WHEN** `Login` is called with credentials matching a stored user
- **THEN** the service MUST verify the password against the bcrypt hash in constant time
- **AND** return an `AuthResponse` with fresh `access_token` (JWT, 1-hour expiry) and a newly minted `refresh_token` persisted to `refresh_tokens` with a 30-day expiry

#### Scenario: Wrong credentials

- **WHEN** `Login` is called with a non-existent email or incorrect password
- **THEN** the service MUST return `UNAUTHENTICATED` with message `"invalid credentials"` (identical for both cases to avoid user enumeration)

#### Scenario: Unknown email timing uniformity

- **WHEN** `Login` is called with an email that has no account
- **THEN** the service MUST perform a dummy bcrypt verification against a constant dummy hash before returning `UNAUTHENTICATED` with the same details as the wrong-password case, so response timing does not reveal whether the email exists
