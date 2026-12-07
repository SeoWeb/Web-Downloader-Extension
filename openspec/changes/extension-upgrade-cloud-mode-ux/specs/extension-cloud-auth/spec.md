## MODIFIED Requirements

### Requirement: Login form when cloud mode requires authentication

When cloud storage is toggled ON and the user is known to be unauthenticated (`isAuthenticated === false`), the extension SHALL display a login/register form in place of the Filter component in the MainContent area. The form SHALL always offer a "Continue without PagePocket" action that turns cloud storage OFF and returns the user to the download form. The form SHALL NOT be shown while the authentication state is still unknown, and an unreachable PagePocket host SHALL NOT block the download form.

#### Scenario: Auth form shown when cloud ON and not authenticated

- **GIVEN** cloud storage is toggled ON and authentication has resolved to unauthenticated
- **WHEN** the sidepanel loads and no download is in progress
- **THEN** the login/register form is displayed instead of the Filter component
- **AND** the form shows a "Continue without PagePocket" action

#### Scenario: Continue without PagePocket returns to the download form

- **GIVEN** the login/register form is displayed
- **WHEN** the user clicks "Continue without PagePocket"
- **THEN** cloud storage is toggled OFF
- **AND** the Filter component with the Download button is displayed immediately

#### Scenario: Get started from the announcement never locks the user out

- **GIVEN** the user clicks "Get started" in the PagePocket announcement and is not signed in
- **WHEN** the login/register form appears
- **THEN** the user can reach the download form in one click without signing in

#### Scenario: Unknown auth state does not show the form

- **GIVEN** cloud storage is toggled ON and authentication state is still being resolved (`isAuthenticated === undefined`, e.g. a token refresh is in flight)
- **WHEN** the sidepanel renders
- **THEN** the Filter component is displayed with a "Checking sign-in…" status next to the cloud toggle
- **AND** the login/register form is not displayed

#### Scenario: Download clicked while auth is unresolved

- **GIVEN** cloud storage is ON and authentication is still resolving
- **WHEN** the user clicks Download
- **THEN** the extension waits at most 5 seconds for authentication to resolve
- **AND** if it is still unresolved, the download proceeds without the PagePocket account and the user is told the page was not saved to PagePocket

#### Scenario: PagePocket host unreachable

- **GIVEN** cloud storage is ON and the auth initialization or token refresh fails with a network error or timeout (not a 401)
- **WHEN** the sidepanel renders
- **THEN** the Filter component is displayed with a non-blocking notice that PagePocket is unreachable and downloads are saved as ZIP only
- **AND** the notice offers a Retry action that re-runs authentication initialization

#### Scenario: Filter shown when cloud ON and authenticated

- **GIVEN** cloud storage is toggled ON and valid auth tokens exist
- **WHEN** the sidepanel loads
- **THEN** the Filter component is displayed with the download button

#### Scenario: Filter shown when cloud OFF

- **GIVEN** cloud storage is toggled OFF
- **WHEN** the sidepanel loads
- **THEN** the Filter component is displayed regardless of authentication state

## ADDED Requirements

### Requirement: Concurrent Google sign-in flows are isolated

Each pending Google PKCE sign-in flow SHALL be persisted under a storage key that includes its own OAuth `state` value, so that starting, completing, failing, or clearing one flow never reads, overwrites, or deletes another flow's verifier. Expired pending-flow entries SHALL be removed by TTL.

#### Scenario: Second flow does not break the first

- **GIVEN** a Google sign-in flow A is pending
- **WHEN** a second flow B is started before A completes
- **THEN** A's stored verifier and state remain intact
- **AND** A's redirect is validated against A's own record, not B's

#### Scenario: Clearing one flow leaves others intact

- **WHEN** flow A completes or fails and clears its pending record
- **THEN** flow B's pending record is still present and B can complete

#### Scenario: Stale flows are swept

- **WHEN** a new flow starts and a pending-flow entry is older than the flow TTL
- **THEN** the stale entry is removed from `chrome.storage.session`
