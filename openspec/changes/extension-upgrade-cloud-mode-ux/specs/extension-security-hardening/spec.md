## ADDED Requirements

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
