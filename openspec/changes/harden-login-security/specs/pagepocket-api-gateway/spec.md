## MODIFIED Requirements

### Requirement: Rate Limiting

The API Gateway SHALL enforce per-route, per-identity rate limits to protect internal services, using Redis-backed counters (shared across workers, bounded by short expiries — never an unbounded in-memory structure). The identity key for authenticated routes is the authenticated `user_id`; for unauthenticated routes it is the real client IP derived per the spoof-proof rules of `client-identity-propagation` — taken from `CF-Connecting-IP`, falling back to the trusted `X-Forwarded-For` value, then the peer address — because the gateway sits behind a proxy. The login route `POST /api/v1/auth/login` SHALL additionally enforce a tighter per-IP login limit under an independent Redis key, and a per-account failed-login backoff keyed by a hash of the normalized email: failed logins are counted, a threshold of consecutive failures within the backoff window blocks further password attempts for that email with HTTP 429 + `Retry-After`, and a successful login resets the counter. The backoff state SHALL use the same Redis limiter and therefore fail open under the same conditions as all other limits. If Redis is unavailable the limiter SHALL fail open and log an error, and the gateway healthcheck SHALL report limiter state.

#### Scenario: Authenticated route limit

- **WHEN** a JWT-authenticated caller exceeds 600 requests per minute on any `/api/v1/*` route
- **THEN** the gateway MUST return HTTP 429 with a `Retry-After` header
- **AND** the request MUST NOT be forwarded to the internal service

#### Scenario: Unauthenticated route limit

- **WHEN** an unauthenticated IP exceeds 20 requests per minute on `/api/v1/auth/*`
- **THEN** the gateway MUST return HTTP 429 with a `Retry-After` header

#### Scenario: Unauthenticated route limit uses the real client IP

- **WHEN** requests arrive through Cloudflare from many different client IPs
- **THEN** each client IP (`CF-Connecting-IP`) is limited independently on `/api/v1/auth/*` at 20 requests per minute
- **AND** one abusive client cannot exhaust a shared bucket for all users behind the proxy

#### Scenario: Login-specific per-IP limit

- **WHEN** an unauthenticated IP sends more than 10 requests per minute to exactly `POST /api/v1/auth/login`
- **THEN** the gateway MUST return HTTP 429 with a `Retry-After` header
- **AND** the login-specific counter MUST use its own Redis key namespace so it does not consume or consume-from the generic 20/min `/api/v1/auth/*` bucket

#### Scenario: Per-account backoff blocks after repeated failures

- **WHEN** 5 failed login attempts (HTTP 401 responses) are recorded for the same normalized email within 15 minutes
- **THEN** any further login attempt for that email MUST be rejected with HTTP 429 and a `Retry-After` header capped at 300 seconds
- **AND** the request MUST NOT be forwarded to the auth-service

#### Scenario: Successful login resets account backoff

- **WHEN** a login attempt for an email with recorded failures succeeds (HTTP 200)
- **THEN** the failure counter for that email MUST be cleared so the next failures start from zero

#### Scenario: Blocked attempts do not extend lockout

- **WHEN** a login attempt is rejected by the per-account backoff (HTTP 429)
- **THEN** the failure counter MUST NOT be incremented
- **AND** the lockout MUST expire no later than the original 15-minute window

#### Scenario: Account backoff keys protect email privacy

- **WHEN** failed-login counters are recorded for an email
- **THEN** the Redis key MUST contain only a hash of the normalized (`strip().lower()`) email, never the raw address

#### Scenario: Login body reaches the handler through the limiter

- **WHEN** the middleware inspects the body of a login request that is within all limits
- **THEN** the login route handler MUST still receive the complete request body and authenticate normally

#### Scenario: Public share route limit

- **WHEN** an unauthenticated IP exceeds the 20-per-minute class on `/api/v1/share/public/{token}`
- **THEN** the gateway MUST return HTTP 429 with a `Retry-After` header
- **AND** the request MUST NOT reach the share-service (no upstream DB write)

#### Scenario: Counter storage is bounded

- **WHEN** the limiter runs indefinitely under arbitrary client IPs and user ids
- **THEN** Redis keys expire within the rate window
- **AND** no unbounded per-key memory growth occurs in the gateway process

#### Scenario: Redis unavailable fails open with signal

- **WHEN** Redis is unreachable and a request is rate-limited
- **THEN** the request is forwarded (fail open)
- **AND** the failure is logged and reflected in the gateway healthcheck

#### Scenario: Login backoff fails open with Redis

- **WHEN** Redis is unavailable and a login attempt arrives for an email that would be blocked
- **THEN** the attempt MUST be forwarded to the auth-service (no lockout is enforced without shared state)
