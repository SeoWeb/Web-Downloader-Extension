## MODIFIED Requirements

### Requirement: Cloud mode stored separately from filter options

The cloud storage toggle state SHALL be stored under its own `chrome.storage.local` key (`pagepocket_cloud_enabled`), independent of the `FilterOptions` stored under `webPageDownloader_filterOptions`, so it survives browser restarts. It SHALL NOT be stored only in `chrome.storage.session`. A value previously written to `chrome.storage.session` SHALL be migrated to `chrome.storage.local` once.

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

#### Scenario: Session-stored toggle is migrated

- **GIVEN** `pagepocket_cloud_enabled` exists in `chrome.storage.session` but not in `chrome.storage.local`
- **WHEN** the store initializes
- **THEN** the value is written to `chrome.storage.local` and removed from `chrome.storage.session`
