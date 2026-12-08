# Extension Cloud Toggle Specification

## Purpose

Governs the "PagePocket Cloud Storage" toggle in the extension's Configuration section: build-time visibility gating on `VITE_PAGEPOCKET_URL`, default-off state persisted in `chrome.storage.local`, authentication status display with sign-out, and a storage key independent of filter options.

## Requirements

### Requirement: Cloud storage toggle in extension settings

The extension SHALL display a "PagePocket Cloud Storage" toggle in the Configuration section of the Filter component. The toggle SHALL only be visible when the build-time environment variable `VITE_PAGEPOCKET_URL` is set to a non-empty string.

#### Scenario: Toggle hidden when PagePocket not configured

- **GIVEN** `VITE_PAGEPOCKET_URL` is not set or is empty at build time
- **WHEN** the user views the Configuration section
- **THEN** the PagePocket Cloud Storage toggle is not displayed

#### Scenario: Toggle visible when PagePocket is configured

- **GIVEN** `VITE_PAGEPOCKET_URL` is set to a non-empty string at build time
- **WHEN** the user views the Configuration section
- **THEN** the PagePocket Cloud Storage toggle is displayed at the top of the Configuration section

#### Scenario: Toggle defaults to OFF

- **GIVEN** the user has never toggled cloud storage before
- **WHEN** the Configuration section is displayed
- **THEN** the toggle is in the OFF position

#### Scenario: Toggle state persists across sessions

- **GIVEN** the user has toggled cloud storage ON
- **WHEN** the user closes and reopens the extension sidepanel
- **THEN** the toggle is in the ON position
- **AND** the setting was loaded from `chrome.storage.local`

### Requirement: Cloud toggle shows authentication status

When the cloud storage toggle is ON, the extension SHALL display the current authentication status alongside the toggle.

#### Scenario: Toggle ON with user authenticated

- **GIVEN** cloud storage is toggled ON and the user is authenticated
- **WHEN** the Configuration section is displayed
- **THEN** a green "Connected as {email}" indicator is shown next to the toggle
- **AND** a "Sign Out" link is displayed

#### Scenario: Toggle ON without authentication

- **GIVEN** cloud storage is toggled ON and the user is not authenticated
- **WHEN** the Configuration section is displayed
- **THEN** an amber "Login required" indicator is shown next to the toggle

#### Scenario: Sign out from toggle area

- **GIVEN** cloud storage is ON and the user is authenticated
- **WHEN** the user clicks "Sign Out"
- **THEN** the stored JWT tokens are cleared from `chrome.storage.local`
- **AND** the authentication status changes to "Login required"
- **AND** the login/register form is shown

### Requirement: Cloud mode stored separately from filter options

The cloud storage toggle state SHALL be stored under its own `chrome.storage.local` key (`pagepocket_cloud_enabled`), independent of the `FilterOptions` stored under `webPageDownloader_filterOptions`, so it survives browser restarts. It SHALL NOT be stored only in `chrome.storage.session`. Chrome clears `chrome.storage.session` on extension update, so no session-to-local migration is performed; when no preference is stored in `chrome.storage.local`, the toggle SHALL default ON if a persisted keep-signed-in auth record exists (and that default SHALL be persisted), otherwise OFF.

#### Scenario: Cloud toggle does not affect filter options

- **GIVEN** the user has specific filter options set (e.g., downloadImages: true)
- **WHEN** the user toggles cloud storage ON or OFF
- **THEN** all filter options remain unchanged

#### Scenario: Filter reset does not affect cloud toggle

- **GIVEN** cloud storage is toggled ON
- **WHEN** filter options are reset to defaults
- **THEN** the cloud storage toggle remains ON

#### Scenario: Toggle survives a browser restart for keep-signed-in users

- **GIVEN** the user signed in with "Keep me signed in on this device" and toggled cloud storage ON
- **WHEN** the browser is closed and reopened and the sidepanel loads
- **THEN** the cloud storage toggle is ON
- **AND** the user's next download is saved to PagePocket without re-enabling the toggle

#### Scenario: Default after an extension update

- **GIVEN** `pagepocket_cloud_enabled` is absent from `chrome.storage.local` (and `chrome.storage.session` was cleared by the update)
- **AND** a persisted keep-signed-in auth record exists
- **WHEN** the store initializes
- **THEN** the toggle is ON and `pagepocket_cloud_enabled = true` is written to `chrome.storage.local`

#### Scenario: Default without keep-signed-in

- **GIVEN** `pagepocket_cloud_enabled` is absent and no persisted keep-signed-in auth record exists
- **WHEN** the store initializes
- **THEN** the toggle is OFF
