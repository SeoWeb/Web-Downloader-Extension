## MODIFIED Requirements

### Requirement: Login Page

The frontend SHALL expose a `/login` route that authenticates users against the gateway's `POST /api/v1/auth/login`.

#### Scenario: Successful login

- **WHEN** the user submits valid `email` + `password`
- **THEN** the client MUST POST to the Next.js Route Handler `/api/session`, which proxies to the gateway `POST /api/v1/auth/login`
- **AND** on 200, the Route Handler MUST set `__Host-pp_access` and `__Host-pp_refresh` as HttpOnly, Secure, SameSite=Lax, Path=/ host-only cookies with no `Domain` attribute
- **AND** the page MUST redirect to the `redirect` query param (validated as same-origin) or `/app`

#### Scenario: Invalid credentials

- **WHEN** the gateway returns 401
- **THEN** the login form MUST display an inline "Invalid email or password" error in the appropriate language
- **AND** MUST NOT distinguish wrong-email from wrong-password

#### Scenario: Rate-limited

- **WHEN** the gateway returns 429 with `Retry-After`
- **THEN** the form MUST show "Too many attempts — try again in N seconds" and disable submit until the countdown ends

### Requirement: Logout

The authenticated topbar SHALL expose a "Log out" action that calls a Next.js Route Handler to clear session cookies and call the gateway's `POST /api/v1/auth/logout`.

#### Scenario: Successful logout

- **WHEN** the user clicks "Log out"
- **THEN** the client MUST POST to `/api/session/logout`
- **AND** the Route Handler MUST call the gateway's logout RPC then clear `__Host-pp_access` and `__Host-pp_refresh` cookies
- **AND** the browser MUST be redirected to `/`

#### Scenario: Legacy cookies are cleared on logout

- **WHEN** a browser still holds pre-migration non-prefixed `pp_access` / `pp_refresh` cookies when logout runs
- **THEN** the Route Handler MUST delete the legacy cookie names in addition to the `__Host-`-prefixed cookies, repeating the legacy cookies' `Domain` attribute so the browser actually removes the Domain-scoped cookies

### Requirement: Silent Token Refresh

The frontend SHALL automatically refresh expired access tokens using the stored refresh token through a single refresh primitive — the `/api/pp` route handler's single-flight refresh block — with full error handling, and SHALL globally handle 401 responses so the UI never continues in a broken authenticated state.

#### Scenario: 401 on authenticated request

- **WHEN** any authenticated API request returns 401
- **THEN** the API client MUST acquire a module-level single-flight lock and trigger the refresh primitive
- **AND** the `/api/pp` refresh block MUST call the gateway's `POST /api/v1/auth/refresh` with the `__Host-pp_refresh` cookie
- **AND** on success, new tokens MUST be written back to cookies and the original request MUST be retried exactly once
- **AND** if refresh returns 401, the user MUST be signed out (cookies cleared) and redirected to `/login`

#### Scenario: Refresh failures are handled, never raw-500

- **WHEN** the gateway refresh call throws a network error, returns a non-JSON body, or fails with 503
- **THEN** the `/api/pp` refresh block MUST catch the error and return a definite 503/401 to the caller (single-flight waiters are never poisoned by an unhandled exception)

#### Scenario: Empty refresh cookie never persisted

- **WHEN** the gateway returns a payload whose refresh token is missing or empty
- **THEN** the route handler MUST NOT write an empty `__Host-pp_refresh` cookie (no `?? ""` fallback) and MUST treat the session as refresh-failed

#### Scenario: Concurrent 401s collapse into one refresh

- **WHEN** N concurrent API requests receive 401 within the same tick
- **THEN** exactly one refresh request MUST be in flight; the remaining N-1 requests MUST await the same promise and retry with the refreshed token once it resolves

#### Scenario: Global 401 handling clears the session

- **WHEN** any query/mutation receives a definitive 401 (refresh failed or absent)
- **THEN** a global handler (e.g. `QueryCache.onError`) MUST clear the session state and redirect to `/login` (the dashboard never remains mounted as a zombie)

### Requirement: Cookie-Only Token Storage

Access and refresh tokens SHALL be stored only in httpOnly cookies; the browser JavaScript MUST NOT have access to raw token values.

#### Scenario: No client-side storage

- **WHEN** the frontend is loaded
- **THEN** `localStorage`, `sessionStorage`, and non-httpOnly cookies MUST NOT contain `__Host-pp_access` or `__Host-pp_refresh` values
- **AND** component state MUST NOT hold token strings beyond the immediate request scope

#### Scenario: Same-origin API proxy

- **WHEN** the browser needs to call the gateway
- **THEN** requests MUST go through Next.js Route Handlers at `/api/pp/*` that attach the cookie's access token on the server side and forward to the gateway
- **AND** the gateway's base URL MUST NOT be directly callable from the browser for authenticated routes

### Requirement: Session Cookie Lifetime Outlives the Access Token

The `__Host-pp_access` cookie SHALL be issued with a 30-day lifetime (transport only — the gateway still enforces the 1 h value TTL on every use), and the request proxy SHALL treat the presence of `__Host-pp_refresh` as pass-worthy so a valid refresh token prevents hard logouts and RSC deep-link 404s.

#### Scenario: Expired access token with live refresh stays signed in

- **WHEN** a user returns after 2 hours (access token expired, `__Host-pp_refresh` still present and valid) and requests an authenticated page
- **THEN** the proxy guard MUST NOT hard-redirect to `/login`; it must allow the request so the refresh primitive can rotate the access token

#### Scenario: Deep-link RSC render works

- **WHEN** a user opens `/app/pages/<id>` directly with an expired `__Host-pp_access` but a valid `__Host-pp_refresh`
- **THEN** the server render MUST complete after refresh (never a `notFound()` 404 caused solely by cookie expiry)

#### Scenario: Cookie expiry removed

- **WHEN** `__Host-pp_access` is set by any auth route handler
- **THEN** its `maxAge` MUST be ~30 days (matching `__Host-pp_refresh`), not the 1 h access-token TTL

## ADDED Requirements

### Requirement: Host-Only Session Cookies

Session cookies SHALL be `__Host-`-prefixed, host-only cookies (`__Host-pp_access`, `__Host-pp_refresh`) that browsers never deliver to any subdomain. Domain-scoping of authentication cookies MUST be impossible, and pre-migration non-prefixed cookies MUST NOT be accepted as authentication.

#### Scenario: Set-Cookie satisfies \_\_Host- requirements

- **WHEN** a `Set-Cookie` header for `__Host-pp_access` or `__Host-pp_refresh` is inspected
- **THEN** it MUST contain `Secure`, `Path=/`, `HttpOnly`, and `SameSite=Lax` and MUST NOT contain a `Domain` attribute
- **AND** the cookie MUST NOT be name-scoped or path-scoped anywhere other than `Path=/`

#### Scenario: Secure attribute is unconditional

- **WHEN** session cookies are emitted with `NODE_ENV=development` (or any other environment)
- **THEN** the `Secure` attribute MUST still be present (no environment-conditional attribute logic may exist)

#### Scenario: Subdomains never receive session cookies

- **WHEN** the browser makes a request to any subdomain of the site origin (e.g. `server.pagepocket.app`)
- **THEN** `__Host-pp_access` and `__Host-pp_refresh` MUST NOT be attached to the request (host-only cookies match the exact host only)

#### Scenario: No Domain-scoping mechanism remains

- **WHEN** the frontend source tree, env schema (`src/lib/env.ts`), `.env.example`, and cookie-serialization code are searched
- **THEN** `COOKIE_DOMAIN` MUST NOT exist and no code path MAY emit a `Domain` attribute on any authentication cookie

#### Scenario: Legacy cookies are not accepted as authentication

- **WHEN** a browser presents only pre-migration non-prefixed `pp_access` / `pp_refresh` cookies after deploy
- **THEN** the session MUST be treated as absent (the user is signed out and prompted to log in again)
- **AND** the legacy cookies MUST be deleted by the next logout or other cookie-clearing path
