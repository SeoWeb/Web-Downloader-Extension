## ADDED Requirements

### Requirement: ChangePassword RPC

The Auth Service SHALL expose an `AuthService.ChangePassword` RPC that, in one transaction: verifies the caller's current password against the stored hash, enforces the same password policy as registration for the new password, stores the new hash, increments the user's `token_version`, deletes all of the user's `refresh_tokens` rows, and issues a fresh access+refresh pair carrying the new version — so the current device stays signed in while every other device is logged out.

#### Scenario: Successful password change

- **WHEN** `ChangePassword` is called with the correct current password and a policy-compliant new password
- **THEN** the service MUST persist the new password hash, increment `token_version`, and delete every `refresh_tokens` row for the user
- **AND** it MUST return a new `AuthResponse` whose access token carries the incremented `ver` and whose refresh token is a fresh live row

#### Scenario: Wrong current password changes nothing

- **WHEN** `ChangePassword` is called with an incorrect current password
- **THEN** the service MUST return an authentication error and MUST NOT modify the password hash, `token_version`, or refresh tokens

#### Scenario: Weak new password rejected

- **WHEN** the new password fails the registration password policy
- **THEN** the service MUST return an invalid-argument error naming the reason, with no state change

#### Scenario: Account without a local password

- **WHEN** `ChangePassword` is called for a user with no local password hash (Google-only account)
- **THEN** the service MUST return a definite failed-precondition error and MUST NOT change any state

#### Scenario: Other devices are logged out

- **WHEN** a password change succeeds
- **THEN** any other device's refresh token MUST be rejected by the refresh flow (rows deleted)
- **AND** any other device's access token MUST fail the gateway's version check within the staleness bound

### Requirement: Change-Password REST Route

The gateway SHALL expose an authenticated `POST /api/v1/auth/password` route that forwards to `AuthService.ChangePassword` and maps gRPC errors to HTTP. A wrong current password MUST map to HTTP 400 (never 401), so the frontend's global 401 sign-out handler cannot destroy the caller's session for a simple form mistake.

#### Scenario: Authenticated change succeeds

- **WHEN** an authenticated client POSTs current and new passwords to `/api/v1/auth/password`
- **THEN** the gateway MUST forward to `ChangePassword` and return HTTP 200 with the fresh token pair payload

#### Scenario: Unauthenticated request is rejected

- **WHEN** `/api/v1/auth/password` is called without a valid bearer token
- **THEN** the gateway MUST return HTTP 401 per the JWT middleware rules

#### Scenario: Wrong current password returns 400

- **WHEN** the RPC rejects the current password
- **THEN** the gateway MUST return HTTP 400 with a structured error body and MUST NOT clear or invalidate the caller's session

### Requirement: Settings Password Form

The authenticated frontend SHALL provide a change-password form (current password, new password, confirmation) reachable from the authenticated UI, shown only for accounts with a local password. On success the current device's session MUST continue seamlessly (rotated cookies), and failures MUST be shown inline without triggering the global sign-out path.

#### Scenario: Successful change via the UI

- **WHEN** the user submits matching, policy-compliant new credentials with the correct current password
- **THEN** the frontend MUST call the change-password route, persist the returned cookies, and show a success confirmation with the user still signed in

#### Scenario: Confirmation mismatch is caught client-side

- **WHEN** the new password and its confirmation differ
- **THEN** the form MUST show an inline validation error and MUST NOT send a request

#### Scenario: Wrong current password keeps the session

- **WHEN** the gateway responds 400 for an incorrect current password
- **THEN** the form MUST show the error inline and the user MUST remain signed in with an untouched session
