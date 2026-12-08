# Client Identity Propagation Specification

## Purpose

How a trustworthy client identity (IP) is derived behind reverse proxies and propagated end-to-end: spoof-proof right-to-left XFF walking with a narrowed trusted-proxy default, forwarding of the real client IP from the frontend, and rate limiting of unauthenticated public share routes.

## Requirements

### Requirement: Spoof-Proof Client IP Derivation

The API Gateway SHALL derive the client IP by walking `X-Forwarded-For` right-to-left and taking the first entry not matching `TRUSTED_PROXIES`, and SHALL honor `CF-Connecting-IP` only when the immediate peer is a trusted proxy AND no untrusted entry exists beyond it in `X-Forwarded-For` (mirroring the monolith's implementation in `server/app/api/routes/auth.py`).

#### Scenario: Leftmost spoofed entry ignored

- **WHEN** a request arrives via a trusted proxy with `X-Forwarded-For: 1.2.3.4, 203.0.113.7` where `203.0.113.7` is the real client appended by the trusted proxy
- **THEN** the limiter MUST use `203.0.113.7` as the client identity and MUST NOT use the attacker-supplied leftmost `1.2.3.4`

#### Scenario: CF-Connecting-IP from an untrusted peer is ignored

- **WHEN** a request with `CF-Connecting-IP: 6.6.6.6` originates from a peer not in `TRUSTED_PROXIES`
- **THEN** the limiter MUST ignore the header and derive identity from the connection peer / untrusted XFF walk

#### Scenario: Trusted proxy chain resolves to the real client

- **WHEN** only trusted proxies appear in `X-Forwarded-For` and the immediate peer is trusted
- **THEN** the limiter MUST use the `CF-Connecting-IP` value (or the rightmost untrusted entry) as the client identity

### Requirement: Narrowed Trusted Proxy Default

The compose configuration SHALL default `TRUSTED_PROXIES` to the specific reverse-proxy and Next.js hop addresses only (not the whole docker bridge network), overridable via environment, with the chosen values documented in the operations runbook.

#### Scenario: Default no longer trusts the whole bridge

- **WHEN** the production compose configuration is rendered
- **THEN** `TRUSTED_PROXIES` MUST list only the specific nginx/host and Next.js hop addresses (e.g. not `172.16.0.0/12`)

#### Scenario: Env override supported

- **WHEN** an operator sets `TRUSTED_PROXIES` explicitly
- **THEN** the gateway MUST use the provided list verbatim

### Requirement: Frontend Forwards the Real Client IP

The Next.js server SHALL forward the inbound client IP as an outbound `X-Forwarded-For` header on every server-to-gateway fetch, so the gateway's per-identity buckets reflect real end users instead of collapsing all web traffic into one identity. The forwarded value SHALL be derived from headers set by the edge nginx: `X-Real-IP` first (nginx-set, real-IP-restored), then the last `X-Forwarded-For` hop; `CF-Connecting-IP` SHALL be used only when it equals the nginx-set address or when an explicit configuration flag asserts that the origin is Cloudflare-only (`origin-access-control`). Values that are not valid IP addresses SHALL never be forwarded.

#### Scenario: Proxied request carries per-client identity

- **WHEN** user A (IP `203.0.113.7`) logs in through the Next.js `/api/session` route and user B (IP `198.51.100.9`) does the same
- **THEN** each outbound fetch to the gateway MUST carry that user's own IP in `X-Forwarded-For`
- **AND** the gateway MUST bucket them separately (no shared 20/min bucket across all users)

#### Scenario: All fetch sites forward the header

- **WHEN** the frontend makes any server-side gateway call — including `app/api/session/route.ts`, `app/api/session/register/route.ts`, `app/api/pp/[...path]/route.ts`, `app/api/v1/auth/[...path]/route.ts`, `app/api/auth/google/callback/route.ts`, `lib/api/http.ts`, and both fetches in `app/api/sc/[token]/[...path]/route.ts` (file and `images` listing)
- **THEN** each call MUST pass through the shared forwarding helper (no fetch site bypasses it), enforced by a test that scans every server-side `fetch(` to the gateway

#### Scenario: No inbound header to forward

- **WHEN** the frontend receives a request without `X-Real-IP` or `X-Forwarded-For`
- **THEN** the outbound call MUST omit the header (never synthesize a fixed shared value)

#### Scenario: Spoofed CF-Connecting-IP is not trusted by default

- **WHEN** a request reaches the frontend with `CF-Connecting-IP: 6.6.6.6` and nginx-set `X-Real-IP: 203.0.113.7`, and the Cloudflare-only flag is not set
- **THEN** the forwarded `X-Forwarded-For` MUST be `203.0.113.7`

### Requirement: Public Share Routes Are Rate Limited

The gateway SHALL apply per-IP rate buckets to the unauthenticated `/api/v1/share/public/*` routes in two classes: a **viewer** class for share resolution/validation (`/api/v1/share/public/{token}` and other non-file routes; 20/min, the same strictness as auth routes) and an **asset** class for archived file and image-listing reads (`/api/v1/share/public/{token}/f/**`, `/api/v1/share/public/{token}/images`) with a separately configurable, higher limit (default 300/min). Each class — and the auth class — SHALL use its own Redis key namespace so traffic in one class never consumes another class's budget. Exceeding a limit SHALL return HTTP 429 with `Retry-After`.

#### Scenario: Anonymous share traffic is throttled

- **WHEN** an unauthenticated client exceeds the viewer-class rate on `/api/v1/share/public/{token}`
- **THEN** the gateway MUST return HTTP 429 with a `Retry-After` header and MUST NOT forward the request upstream

#### Scenario: Legitimate share viewers are unaffected

- **WHEN** a client loads a shared page with 100 assets within one minute
- **THEN** all asset requests MUST be forwarded normally (asset class not exceeded)

#### Scenario: Viewers are bucketed individually behind the frontend

- **WHEN** two anonymous viewers with different client IPs load assets through `/api/sc/*`
- **THEN** the gateway MUST count them in separate buckets (not one bucket keyed by the frontend server's address)

#### Scenario: Share traffic does not consume the auth budget

- **WHEN** a client exhausts its share asset budget
- **THEN** its `/api/v1/auth/*` requests MUST still be admitted until the auth class's own limit is reached
