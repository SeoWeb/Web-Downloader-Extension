## MODIFIED Requirements

### Requirement: Automatic token refresh

The extension SHALL automatically refresh expired access tokens using the stored refresh token when an API call returns 401. Every refresh SHALL be performed by the single refresh owner (the service worker) through its single-flight refresh mutex; no code path SHALL call the refresh endpoint outside that mutex. The extension SHALL clear stored auth only when the refresh endpoint definitively rejects the grant (HTTP `400` or `401`). On a transient failure — network error, timeout, HTTP `429`, or any `5xx` — the extension SHALL keep the stored tokens, SHALL NOT show the login form, and SHALL retry the refresh with bounded exponential backoff, honoring a `Retry-After` header capped client-side.

#### Scenario: Token refresh on expired access token

- **GIVEN** the user has valid stored tokens and the access token has expired
- **WHEN** the extension makes an authenticated API call and receives 401
- **THEN** the extension calls `POST /api/v1/auth/refresh` with the stored refresh token
- **AND** stores the new token pair
- **AND** retries the original request with the new access token

#### Scenario: Concurrent 401s share one refresh call

- **GIVEN** multiple API calls return 401 simultaneously
- **WHEN** the refresh logic executes
- **THEN** only one `POST /auth/refresh` call is made
- **AND** all waiting callers receive the new token

#### Scenario: Refresh token expired or revoked

- **GIVEN** the refresh token has expired or been revoked
- **WHEN** the extension attempts to refresh and the endpoint responds `400` or `401`
- **THEN** all stored tokens are cleared from `chrome.storage.session` and any persisted copy from `chrome.storage.local`
- **AND** the authentication state is set to unauthenticated
- **AND** the login/register form is shown

#### Scenario: Server error during refresh keeps the session

- **GIVEN** the user is signed in and the access token has expired
- **WHEN** the refresh endpoint responds `503` (e.g. during a deploy), `500`, or `429`, or the request fails at the network level
- **THEN** the stored refresh token, user record, and keep-signed-in copy remain unchanged
- **AND** the authentication state stays authenticated and the login form is not shown
- **AND** the refresh is retried with bounded backoff, waiting at least the `Retry-After` value (capped) when present
- **AND** once the endpoint recovers, the next refresh succeeds with the original refresh token

#### Scenario: Former direct refresh call sites use the mutex

- **WHEN** the cloud-binding link flow or sidepanel initialization finds an expired access token
- **THEN** the token is obtained through the refresh owner's single-flight mutex, never by calling the refresh endpoint directly

## ADDED Requirements

### Requirement: Single refresh owner across extension contexts

The service worker SHALL be the only extension context that presents a refresh token to `POST /api/v1/auth/refresh`. The side panel and other extension pages SHALL obtain access tokens by messaging the service worker (a dedicated message action subject to the extension's message sender validation) and SHALL NOT hold their own refresh capability. Every context SHALL observe token rotations performed by another context: the PagePocket client SHALL update its in-memory auth state from `chrome.storage.session` changes, and immediately before presenting a refresh token it SHALL re-read the stored auth state and adopt it when the stored refresh token differs from the in-memory one or the stored access token is still valid. Restoring a keep-signed-in session SHALL NOT overwrite an in-memory or session-stored auth state that holds a newer (already rotated) refresh token.

#### Scenario: Panel and worker need a token at the same time

- **GIVEN** the access token has expired and both the side panel and the service worker need an authenticated call
- **WHEN** both request a token concurrently
- **THEN** exactly one `POST /api/v1/auth/refresh` request is sent, by the service worker
- **AND** both contexts receive the same new access token
- **AND** the backend never sees the same refresh token presented twice

#### Scenario: Rotation by one context is visible to the other

- **GIVEN** the service worker has rotated the refresh token and written the new pair to `chrome.storage.session`
- **WHEN** another context subsequently needs a token
- **THEN** it uses the rotated token pair and does not present the pre-rotation refresh token

#### Scenario: Restore does not reinstate a rotated-away token

- **GIVEN** a keep-signed-in restore is in progress while a refresh has already rotated the refresh token
- **WHEN** `restorePersistedSession` runs
- **THEN** the in-memory auth state keeps the newer refresh token
- **AND** no refresh is attempted with the stale persisted token

### Requirement: Undecryptable keep-signed-in record is cleaned up

When a keep-signed-in record exists in `chrome.storage.local` but its refresh token cannot be decrypted (for example the token-vault key was lost) or the record is malformed, the extension SHALL remove that record and its mirrored cloud binding once, log a single warning, and treat the user as signed out. It SHALL NOT retain the undecryptable record and silently re-attempt the restore on every start.

#### Scenario: Lost vault key leads to one clean sign-out

- **GIVEN** `chrome.storage.local` holds an encrypted keep-signed-in record whose key is no longer available
- **WHEN** the side panel initializes and attempts to restore the session
- **THEN** the record and the mirrored cloud binding are removed from `chrome.storage.local`
- **AND** the login/register form is shown
- **AND** on the next start no restore is attempted because no persisted record remains
