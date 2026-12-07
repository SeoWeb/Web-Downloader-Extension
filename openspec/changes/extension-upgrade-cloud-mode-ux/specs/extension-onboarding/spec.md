## ADDED Requirements

### Requirement: Server processing is disclosed once on install and after upgrade

Because every download is processed on the operator's server, the side panel SHALL show a one-time server-processing notice before any download on a fresh install and on the first panel open after upgrading from a version without the notice. The notice SHALL state that the page's HTML and assets are uploaded to and processed on the operator's server (naming its host), that same-site assets are fetched with the user's cookies for that site so signed-in content can be included, how long session data is retained, and SHALL link to the privacy policy. Acknowledgement SHALL be persisted per notice version in `chrome.storage.local`. The notice SHALL NOT open a browser tab on update.

#### Scenario: Upgraded user sees the notice once

- **GIVEN** the extension was updated from the offline-only store version
- **WHEN** the user opens the side panel for the first time after the update
- **THEN** the server-processing notice is displayed before the PagePocket announcement
- **AND** after the user acknowledges it, it is not shown again on later panel opens

#### Scenario: Fresh install sees the notice

- **WHEN** a newly installed extension's side panel is opened for the first time
- **THEN** the server-processing notice is displayed and must be acknowledged once

#### Scenario: No tab is opened on update

- **WHEN** the extension updates to a new version
- **THEN** no welcome or notice tab is opened; the disclosure is shown only inside the side panel

#### Scenario: Notice version bump re-shows it

- **GIVEN** the user acknowledged notice version 1
- **WHEN** a later release raises the notice version
- **THEN** the notice is shown once more
