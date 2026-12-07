# Storage Specification

## Purpose

Server-side storage for the Website Downloader extension. Covers the server storage adapter that uploads files to the server microservice and post-download cleanup of client-side state.

## Requirements

### Requirement: Storage Adapter Abstraction

The system SHALL provide a storage adapter interface (`IStorageAdapter`) used by the download pipeline. The only adapter SHALL be `ServerStorageAdapter`, which uploads files to the server microservice instead of storing locally.

#### Scenario: File upload to server

- WHEN a file is added via the storage adapter
- THEN the adapter enqueues the file for upload to the server session's resource endpoint

#### Scenario: Storage adapter is read-only for retrieval

- WHEN a file is requested via `getFile()`
- THEN the server adapter returns null (files are not stored locally)

#### Scenario: Resource count from server storage

- GIVEN the ServerStorageAdapter is used
- WHEN `getResourceCount()` is called
- THEN the method returns the current count of resources that have been submitted to the UploadQueue (including queued, in-progress, and completed uploads)
- AND this count is used by the UI for upload progress display ("X/Y resources uploaded")

#### Scenario: Clearing server storage

- GIVEN the ServerStorageAdapter is used
- WHEN `clear()` is called
- THEN a DELETE request is sent to the session endpoint
- AND the server removes all session data
- AND no local cleanup is needed

### Requirement: Post-Download Storage Cleanup

The system SHALL clean up per-tab download state (abort controllers, keepalive ports, force-local flags) after a download completes or fails.

#### Scenario: Cleanup after download completes

- WHEN a download completes (success or failure)
- THEN the system resets per-tab download state, disconnects keepalive port, and clears the download checkpoint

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
