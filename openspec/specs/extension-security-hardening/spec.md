# Extension Security Hardening Specification

## Purpose

Hardens the extension's security posture: no signing material in the repository, auth tokens confined to session storage, required (not optional) storage permission, minimal web-accessible resources, a declared minimum Chrome version, and enforced transport security for server URLs.

## Requirements

### Requirement: No private keys in the repository

The repository SHALL NOT contain extension signing private keys or signed CRX artifacts. `dist.pem` and `dist.crx` SHALL be removed from the working tree and ignored, and key rotation SHALL be executed per the security runbook.

#### Scenario: Fresh clone contains no signing material

- **WHEN** the repository is cloned after the change
- **THEN** no `*.pem` private key or `*.crx` file exists in the working tree and `.gitignore` prevents re-adding them

### Requirement: Auth tokens live in session storage

By default, PagePocket access/refresh tokens and the server API key SHALL be stored in `chrome.storage.session` (cleared when the browser closes), not `chrome.storage.local`. When the user explicitly opts in via "Keep me signed in on this device", only the refresh token, user record, and cloud binding MAY additionally be persisted to `chrome.storage.local`; the access token SHALL always remain in `chrome.storage.session` only, and the user's password SHALL never be persisted in either storage area.

#### Scenario: Tokens do not survive a browser restart on disk when opted out

- **GIVEN** the user did not opt in to "Keep me signed in on this device"
- **WHEN** the user closes and reopens the browser
- **THEN** no auth tokens remain in `chrome.storage.local`
- **AND** the extension transparently re-registers the API key on first server call

#### Scenario: Opted-in persistence is limited to the refresh token, user record, and cloud binding

- **GIVEN** the user opted in to "Keep me signed in on this device"
- **WHEN** authentication state is persisted for a browser restart
- **THEN** `chrome.storage.local` contains only the refresh token, user record, and cloud binding
- **AND** `chrome.storage.local` contains no access token and no password or password-derived credential

#### Scenario: Access token never touches disk

- **WHEN** any login, registration, token refresh, or Google sign-in stores authentication state
- **THEN** the access token and its expiry are written to `chrome.storage.session` only

### Requirement: Storage permission is required, not optional

The `storage` permission SHALL be declared in `permissions` (not `optional_permissions`), and all conditional permission-gating code for storage SHALL be removed. The app SHALL NOT block downloads on a storage-permission request.

#### Scenario: Download works without any permission prompt beyond install

- **WHEN** the extension is installed and the user starts a download
- **THEN** checkpoints and preferences persist via `chrome.storage` without an in-app permission gate

### Requirement: Minimal web-accessible resources

The manifest SHALL NOT expose extension resources to web pages via `web_accessible_resources` unless a page-context consumer exists. `locales/*.json` SHALL NOT be web-accessible.

#### Scenario: Locales are not probe-able by websites

- **WHEN** a website requests `chrome-extension://<id>/locales/en.json`
- **THEN** the request is denied

### Requirement: Manifest declares its runtime floor

The manifest SHALL declare `minimum_chrome_version` covering all APIs used unguarded (side panel APIs require Chrome 116).

#### Scenario: Older Chrome does not install a broken extension

- **WHEN** a user on Chrome 115 opens the listing
- **THEN** installation is blocked by the declared minimum version instead of failing at runtime

### Requirement: Server URL transport security is enforced

Server and PagePocket base URLs SHALL be rejected (not merely warned) at client construction when they are plain `http://` and not a loopback address.

#### Scenario: Plain-HTTP server URL is refused

- **WHEN** the build or runtime configuration points at `http://example.com`
- **THEN** the client fails fast with a configuration error instead of transmitting tokens in cleartext

#### Scenario: Loopback HTTP remains allowed for development

- **WHEN** the server URL is `http://localhost:8000`
- **THEN** the client starts normally

### Requirement: Runtime messages are accepted only from the extension's own pages

The background message listener SHALL reject any runtime message whose `sender.id` is not the extension's own `chrome.runtime.id`. Messages from tab contexts (`sender.tab` set, e.g. content scripts) SHALL be rejected for every action not on an explicit tab-sender allowlist (empty by default). Privileged actions, at minimum `SERVER_DELETE_SESSION`, `GOOGLE_SIGN_IN`, `RESUME_SERVER_DOWNLOAD`, `START_DOWNLOAD`, `SERVER_CREATE_SESSION`, `SERVER_FINALIZE_SESSION`, the `SERVER_UPLOAD_*` actions, `SCRAPER_RESUME_FROM_PARK`, and `DISMISS_INTERRUPTED_DOWNLOAD`, SHALL be accepted only from an extension page whose `sender.url` is within the extension's origin. A rejected message SHALL receive a `{success: false, error: "forbidden"}` response and SHALL NOT invoke its handler.

#### Scenario: Side panel message is accepted

- **WHEN** the side panel (an extension page of this extension) sends `GOOGLE_SIGN_IN`
- **THEN** the handler runs normally

#### Scenario: Foreign extension is rejected

- **WHEN** a message arrives with a `sender.id` different from `chrome.runtime.id`
- **THEN** no handler runs and the reply is `{success: false, error: "forbidden"}`

#### Scenario: Tab sender cannot invoke privileged actions

- **WHEN** a content-script context in a tab sends `SERVER_DELETE_SESSION`, `GOOGLE_SIGN_IN`, or `RESUME_SERVER_DOWNLOAD`
- **THEN** no handler runs and the reply is `{success: false, error: "forbidden"}`

#### Scenario: Tab sender denied by default

- **WHEN** a tab context sends any action not on the tab-sender allowlist
- **THEN** the message is rejected
