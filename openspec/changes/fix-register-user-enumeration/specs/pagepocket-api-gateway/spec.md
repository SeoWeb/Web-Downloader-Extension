## MODIFIED Requirements

### Requirement: Auth REST Routes

The API Gateway SHALL expose REST routes that map 1:1 to `AuthService` RPCs.

#### Scenario: Register

- **WHEN** a client sends `POST /api/v1/auth/register` with JSON `{ email, password, name }`
- **THEN** the gateway MUST call `AuthService.Register` and return HTTP 202 with a constant generic message body for both new and existing emails
- **AND** MUST NOT return HTTP 409 for duplicate emails
- **AND** MUST NOT include access/refresh tokens in the response

#### Scenario: Login

- **WHEN** a client sends `POST /api/v1/auth/login` with JSON `{ email, password }`
- **THEN** the gateway MUST call `AuthService.Login` and return `{ access_token, refresh_token, expires_at, user }`
- **AND** return HTTP 401 if `AuthService` reports invalid credentials

#### Scenario: Refresh

- **WHEN** a client sends `POST /api/v1/auth/refresh` with JSON `{ refresh_token }`
- **THEN** the gateway MUST call `AuthService.Refresh` and return a new `{ access_token, refresh_token, expires_at }` pair
