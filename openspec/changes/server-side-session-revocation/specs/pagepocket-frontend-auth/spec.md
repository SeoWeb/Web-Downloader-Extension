## MODIFIED Requirements

### Requirement: Logout

The authenticated topbar SHALL expose a "Log out" action that calls a Next.js Route Handler (`DELETE /api/session`) to revoke the session server-side and clear session cookies. The Route Handler SHALL present the `pp_refresh` cookie as the revocation credential (with the `pp_access` bearer attached when available) so server-side revocation does not depend on an unexpired access token, MUST clear `pp_access` and `pp_refresh` cookies regardless of the revocation outcome, and MUST return a definite outcome without throwing.

#### Scenario: Successful logout

- **WHEN** the user clicks "Log out"
- **THEN** the client MUST call `DELETE /api/session`
- **AND** the Route Handler MUST call the gateway's logout endpoint with the refresh credential (and bearer when available) so all server-side refresh tokens are deleted and the user's token version is bumped
- **AND** the Route Handler MUST clear `pp_access` and `pp_refresh` cookies unconditionally
- **AND** the browser MUST be redirected to `/`

#### Scenario: Logout without a valid access token

- **WHEN** `pp_access` is missing or expired but `pp_refresh` is present and the user logs out
- **THEN** server-side revocation MUST still execute via the refresh credential (the logout call MUST NOT be skipped and MUST NOT fail as 401)

#### Scenario: Logout with no session cookies

- **WHEN** neither cookie is present
- **THEN** the Route Handler MUST return a definite success outcome without a revocation call and clear any residual cookies

#### Scenario: Gateway revocation failure never breaks logout

- **WHEN** the gateway logout call fails (network error, 5xx)
- **THEN** the Route Handler MUST still clear both cookies, return a definite 200 outcome indicating the revocation result, and MUST NOT throw or return a raw 5xx to the browser

## ADDED Requirements

### Requirement: Verified Session Status

`GET /api/session` SHALL report `authenticated` only after server-side verification of the access token — signature, expiry, and current token version — performed by the gateway (the authoritative verifier). It SHALL NOT decode the JWT payload unverified. When the access token is stale but a `pp_refresh` cookie exists, the Route Handler MAY attempt exactly one silent refresh to resolve the final status.

#### Scenario: Valid current token reports authenticated

- **WHEN** `GET /api/session` is called with an `pp_access` cookie that the gateway verifies (signature, `exp`, `ver` match)
- **THEN** the response MUST be `authenticated: true` with the verified user identity

#### Scenario: Forged or replayed token reports unauthenticated

- **WHEN** `GET /api/session` is called with an `pp_access` cookie that fails gateway verification (forged payload, wrong signature, expired, or stale version — e.g., replayed after logout)
- **THEN** the response MUST be `authenticated: false` and MUST NOT trust any unverified payload field

#### Scenario: Expired access with live refresh resolves the real state

- **WHEN** the access token is expired but a `pp_refresh` cookie is present
- **THEN** the Route Handler MUST attempt one silent refresh through the single-flight refresh primitive and report `authenticated: true` with rotated cookies on success, `authenticated: false` otherwise

#### Scenario: No cookies is a definite false

- **WHEN** neither cookie is present
- **THEN** the response MUST be `authenticated: false` without any upstream call
