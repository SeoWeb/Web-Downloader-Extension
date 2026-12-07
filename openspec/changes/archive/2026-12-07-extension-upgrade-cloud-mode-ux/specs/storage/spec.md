## ADDED Requirements

### Requirement: Legacy local-mode data is cleaned up on update

When the extension is updated (`chrome.runtime.onInstalled` with reason `update`), it SHALL delete the IndexedDB databases left by the removed local pipeline (`WebsiteDownloaderDB` and `StreamingDownloadsDB`) using an explicit name allowlist, and SHALL NOT delete any other database (in particular `pagepocket-token-vault`). It SHALL normalize a stored legacy `downloadLinks: true` filter preference to `false` and flag a one-time user notice when the user had not also enabled full-site scraping. The cleanup SHALL be idempotent and failure-tolerant.

#### Scenario: Orphaned databases are deleted on update

- **GIVEN** `WebsiteDownloaderDB` and `StreamingDownloadsDB` exist from the offline-only version
- **WHEN** the extension is updated
- **THEN** both databases are deleted
- **AND** `pagepocket-token-vault` is untouched

#### Scenario: Cleanup failure does not break startup

- **WHEN** a database deletion fails or is blocked
- **THEN** the error is logged, other cleanup steps still run, and the deletion is retried on the next startup

#### Scenario: Legacy simple-links preference is normalized and announced

- **GIVEN** stored filter options contain `downloadLinks: true` and `downloadLinksFullScraping: false`
- **WHEN** the extension is updated
- **THEN** `downloadLinks` is stored as `false`
- **AND** the next panel open tells the user once that the simple linked-pages option was retired and full-site download replaces it

#### Scenario: Fresh install performs no cleanup

- **WHEN** the extension is installed (reason `install`)
- **THEN** no legacy cleanup runs
