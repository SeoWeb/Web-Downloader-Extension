## MODIFIED Requirements

### Requirement: JWT Authentication Middleware

The API Gateway SHALL require a valid bearer JWT on every route except `/api/v1/auth/register`, `/api/v1/auth/login`, `/api/v1/auth/refresh`, `/api/v1/auth/logout`, `/api/v1/share/public/{token}`, and `/api/v1/health`. `/api/v1/auth/logout` is exempt from the bearer middleware but its own handler MUST require a credential (valid bearer or refresh token); `/api/v1/auth/password` remains authenticated as normal. A valid token additionally requires the `ver` claim to match the user's current `token_version`, resolved via the auth service behind a short-TTL cache.

#### Scenario: Valid token

- **WHEN** a request includes `Authorization: Bearer <jwt>` and the JWT is valid, unexpired, and its `ver` claim matches the user's current `token_version`
- **THEN** the gateway MUST decode the payload, attach `user_id` to the request context, and forward the request
- **AND** the `user_id` MUST be propagated as a field in the downstream protobuf message

#### Scenario: Stale or missing version claim

- **WHEN** a JWT's signature and `exp` are valid but its `ver` claim is missing or does not match the user's current `token_version`
- **THEN** the gateway MUST return HTTP 401 and the client MUST recover via the refresh flow or re-authentication

#### Scenario: Missing or malformed token

- **WHEN** a protected route is requested without an `Authorization` header, with a non-`Bearer` scheme, or with a malformed token
- **THEN** the gateway MUST return HTTP 401 with `{"detail": "Invalid token"}`

#### Scenario: Expired token

- **WHEN** the JWT signature is valid but `exp` is in the past
- **THEN** the gateway MUST return HTTP 401 and the client MUST refresh using `/api/v1/auth/refresh`

#### Scenario: Public share route bypasses auth

- **WHEN** a request to `/api/v1/share/public/{token}` arrives without `Authorization`
- **THEN** the gateway MUST forward to `ShareService.ValidateToken` without requiring a JWT

### Requirement: Logout Endpoint Contract

The gateway SHALL expose `POST /api/v1/auth/logout` as a request-bodied endpoint whose handler receives the FastAPI `Request` object (typed parameter), forwarding to `AuthService.Logout` so server-side revocation executes (all refresh rows deleted and the user's `token_version` incremented). The route SHALL be exempt from the bearer middleware but MUST require a credential: a valid bearer JWT, or a `refresh_token` field in the JSON body resolved by the auth service. It returns success even when the caller sends no JSON body alongside a valid bearer.

#### Scenario: Logout revokes refresh tokens

- **WHEN** an authenticated client sends `POST /api/v1/auth/logout` with no body (or an empty JSON body)
- **THEN** the gateway MUST call `AuthService.Logout`, which revokes all of the user's refresh tokens and increments the user's `token_version`
- **AND** return HTTP 200 (never 422/500 caused by an untyped `request` query-param binding)

#### Scenario: Logout with only a refresh credential

- **WHEN** `POST /api/v1/auth/logout` arrives without a valid bearer but with a `refresh_token` in the JSON body that resolves to a live row
- **THEN** the gateway MUST call `AuthService.Logout` with the refresh token and return HTTP 200 (revocation MUST NOT depend on an unexpired access token)

#### Scenario: Logout without any valid credential

- **WHEN** `POST /api/v1/auth/logout` is called without a valid bearer token and without a resolvable refresh token
- **THEN** the gateway MUST return HTTP 401
