## MODIFIED Requirements

### Requirement: JWT Issuance

Access tokens SHALL be signed HS256 JWTs whose payload includes `user_id`, `email`, `plan`, `ver` (the user's current `token_version` at issuance), `iat`, and `exp`, with a short lifetime of one hour. Multi-day access-token lifetimes (e.g., the previous 7-day default) SHALL NOT be used; clients obtain new tokens via the existing refresh flow. The `ver` claim is what makes a server-side version bump invalidate outstanding tokens.

#### Scenario: Token contents

- **WHEN** an access token is issued
- **THEN** the JWT payload MUST contain `sub=<user_id>`, `email=<email>`, `plan=<plan>`, `ver=<user's current token_version>`, `iat=<now>`, `exp=<now + 3600>`
- **AND** the token MUST be signed with the shared `JWT_SECRET` using HS256

#### Scenario: Access tokens are short-lived

- **WHEN** the access-token TTL is configured
- **THEN** it MUST NOT exceed one hour
- **AND** an expired access token is replaced via `/api/v1/auth/refresh`, not by a longer-lived token

#### Scenario: Plan claim is authoritative

- **WHEN** a user's plan changes and a new access token is issued
- **THEN** the `plan` claim reflects the current plan
- **AND** downstream quota enforcement uses this claim over any client-supplied value

### Requirement: Logout

The Auth Service SHALL expose an `AuthService.Logout` RPC that revokes all refresh tokens for a given user and increments that user's `token_version`, so previously issued access tokens stop validating at the gateway within the staleness bound. The RPC SHALL accept the user identity either from a `user_id` or, when absent, by resolving a provided refresh token (SHA-256 hash lookup) — supporting credential-only logout.

#### Scenario: Logout all sessions

- **WHEN** `Logout` is called with a `user_id`
- **THEN** the service MUST delete every row in `refresh_tokens` for that user
- **AND** MUST increment that user's `token_version`
- **AND** return `StatusResponse{success=true}`

#### Scenario: Logout resolved from a refresh token

- **WHEN** `Logout` is called with a refresh token (no `user_id`) whose hash matches a live, unexpired row
- **THEN** the service MUST resolve the owning user and perform the same revocation: delete all of that user's refresh rows and increment `token_version`

#### Scenario: Logout with nothing to revoke

- **WHEN** `Logout` is called with neither a `user_id` nor a refresh token that resolves to a live row
- **THEN** the service MUST return an authentication error and MUST NOT change any state
