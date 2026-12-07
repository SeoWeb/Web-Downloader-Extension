## ADDED Requirements

### Requirement: Per-User Token Version

Every user account SHALL carry a server-managed `token_version`, and every access token issued for a user (via register, login, Google sign-in, or refresh) SHALL embed that version as a `ver` claim at issuance. Incrementing a user's `token_version` SHALL invalidate every previously issued access token for that user.

#### Scenario: Token carries the current version

- **GIVEN** a user whose `token_version` is 3
- **WHEN** an access token is issued for that user by any issuance path (register, login, Google sign-in, refresh)
- **THEN** the JWT payload MUST contain `ver=3` alongside `sub`, `email`, `plan`, `iat`, and `exp`

#### Scenario: Version bump invalidates outstanding tokens

- **WHEN** a user's `token_version` is incremented after access tokens were issued
- **THEN** any previously issued access token for that user MUST fail validation from that point (within the gateway's staleness bound)
- **AND** the only path back to a valid session is presenting a live refresh token, which revocation flows delete

#### Scenario: Tokens without a version claim are rejected

- **WHEN** the gateway validates an access token whose payload has no `ver` claim (e.g., issued before this change)
- **THEN** the token MUST be treated as version-mismatched and rejected with HTTP 401

#### Scenario: Existing users migrate without lockout

- **WHEN** the `token_version` migration runs for existing rows
- **THEN** every existing user MUST receive the same default version value
- **AND** affected clients recover through the existing silent-refresh flow (401 → refresh → token with `ver`), never through user action

### Requirement: Gateway Version Enforcement

The gateway authentication middleware SHALL reject any access token whose `ver` claim does not match the issuing user's current `token_version`. Resolving the current version MUST go through the auth service (never direct database access by the gateway) behind a short-TTL in-process cache, so the per-request cost stays bounded.

#### Scenario: Matching version is accepted

- **WHEN** a request presents a JWT with valid signature, unexpired `exp`, and `ver` equal to the user's current `token_version`
- **THEN** the gateway MUST forward the request with the user context attached, exactly as for signature/expiry validity today

#### Scenario: Mismatched version is rejected

- **WHEN** a JWT's `ver` differs from the user's current `token_version`
- **THEN** the gateway MUST return HTTP 401 and the client MUST recover via the refresh flow or re-authentication

#### Scenario: Staleness is bounded

- **WHEN** a user's `token_version` is bumped
- **THEN** the gateway MUST converge to rejecting the user's old tokens within 30 seconds (the version-cache TTL), and MUST cache at most one version value per user with a bounded cache size

#### Scenario: Version lookup failure fails open with a signal

- **WHEN** the auth-service version lookup fails and no cached value exists for the user
- **THEN** the gateway MAY forward the request based on signature and expiry alone, but MUST emit a structured security-signal log
- **AND** the token's own `exp` (≤ 1 hour) remains the hard bound on any such token's usability

### Requirement: Logout Revokes Both Token Types

Logout SHALL revoke server-side session state for both token types: all of the user's `refresh_tokens` rows SHALL be deleted AND the user's `token_version` SHALL be incremented. When no valid access token is presented, the refresh token SHALL be accepted as the revocation credential, so revocation never depends on an unexpired `pp_access`.

#### Scenario: Logout with only a refresh credential

- **WHEN** logout is invoked with a refresh token but no bearer token (or an expired one)
- **THEN** the refresh token MUST be resolved to its owning user (by SHA-256 hash lookup) and that user's revocation MUST execute: all refresh rows deleted, `token_version` incremented
- **AND** the outcome MUST be success, not an authentication error

#### Scenario: Logout with a valid bearer

- **WHEN** logout is invoked with a valid access token
- **THEN** the same revocation MUST execute for the token's user

#### Scenario: Logout with no credentials

- **WHEN** logout is invoked with neither a valid bearer nor a resolvable refresh token
- **THEN** the service MUST return an authentication error (nothing to revoke)

#### Scenario: Post-logout cookie replay fails

- **GIVEN** a user who logged out while an attacker holds copies of both cookies
- **WHEN** the attacker replays the old `pp_access` against any protected route
- **THEN** the gateway MUST reject it (version mismatch, within the staleness bound of 30 seconds)
- **AND** a replayed old `pp_refresh` MUST fail the refresh lookup (row deleted) or trigger reuse defence
