## MODIFIED Requirements

### Requirement: Resume message action

The system SHALL provide a `RESUME_SERVER_DOWNLOAD` message action that reads the checkpoint, validates the server session status, and calls `resumeServerDownload()`. When no stored checkpoint exists and the checkpoint is reconstructed from the message payload, every message-supplied `resourceUrls` entry SHALL be filtered through the asset fetch security policy (http(s) only; private/internal hosts only when the checkpoint's `tabUrl` is on that host or a private host) before it is placed in the checkpoint; rejected entries SHALL be dropped and logged.

#### Scenario: Sidepanel requests resume

- **WHEN** the sidepanel sends a `RESUME_SERVER_DOWNLOAD` message
- **THEN** the background reads the checkpoint and queries server session status
- **AND** calls `resumeServerDownload()` if a valid session exists
- **AND** falls back to a full restart if the session is not recoverable

#### Scenario: Message-supplied resource URLs are policy-filtered

- **GIVEN** no checkpoint is stored and the resume message carries `resourceUrls` including `file:///etc/passwd`, `chrome-extension://…`, and `http://127.0.0.1:8080/x` for a public `tabUrl`
- **WHEN** the background reconstructs the checkpoint from the message
- **THEN** those entries are dropped and only policy-allowed http(s) URLs remain

### Requirement: Resource re-fetch for resume

The system SHALL re-fetch resource blobs directly from their original URLs using the checkpoint's `resourceUrls` list. Direct fetching is used instead of the content script because the content script may not be available after a service worker restart. For each URL in the list, the system SHALL fetch the resource with a 60-second timeout and create a blob for upload. Every resume re-fetch SHALL apply the same fetch security policy as the `RequestQueue`: non-http(s) URLs and disallowed private/internal hosts SHALL be skipped without a request, credentials SHALL be attached only when the policy permits them for the checkpoint's document URL, and redirect hops SHALL be validated before being requested.

#### Scenario: Resource re-fetch succeeds

- **WHEN** `resumeServerDownload()` processes the checkpoint's `resourceUrls`
- **THEN** each resource is fetched directly from its original URL (not via content script) and enqueued in the upload queue
- **AND** the content type and path from the checkpoint metadata are used

#### Scenario: Some resources fail to fetch during re-fetch

- **WHEN** a resource URL in the checkpoint is no longer available (404, network error, timeout)
- **THEN** the failed resource is skipped and the upload continues with remaining resources
- **AND** the failure is logged but does not abort the resume process

#### Scenario: Policy-violating resume URL is never fetched

- **GIVEN** a checkpoint for a public page whose `resourceUrls` contains a private-network or non-http(s) URL
- **WHEN** the resume loop reaches that entry
- **THEN** no request is sent to it, the entry is skipped and logged, and the remaining resources continue

#### Scenario: Resume re-fetch uses the credential policy

- **WHEN** a resume re-fetch targets a third-party host relative to the checkpoint's `tabUrl`
- **THEN** the request is sent without cookies
