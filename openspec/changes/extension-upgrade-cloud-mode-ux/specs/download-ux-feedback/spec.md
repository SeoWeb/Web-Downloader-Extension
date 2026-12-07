## REMOVED Requirements

### Requirement: Local fallback on server failure

**Reason**: The local download pipeline was removed (commit `144375e`, product-confirmed). The "Download locally" action could not produce a deliverable: it finalized a server session that the background had already cleared, polled by the focused tab, and ignored failure replies. It also showed a warning about a local mode that no longer exists.

**Migration**: Server failures show a single honest error state with Retry (see _Server failure is never a silent retry loop_). If a stopped download produced a partial deliverable, it is retrieved through _Partial-archive retrieval on stopped downloads_. The `status.downloadLocally`, `status.localFallbackWarning` and `status.serverFallbackOffer` locale keys, the `canFallback`/`fallbackUrl` message options, and the `onDownloadLocally` panel action are deleted.

## MODIFIED Requirements

### Requirement: Server failure is never a silent retry loop

If every retry of session finalization fails, the panel SHALL surface a distinct failure explanation (with server-unavailable wording) rather than looping generic "Download failed" states. The failure state SHALL offer Retry as its only recovery action and SHALL NOT offer or mention any local or offline download mode.

#### Scenario: Finalization retries exhaust into a distinct server state

- **WHEN** every retry of session finalization fails with `ServerUnavailableError`
- **THEN** the panel shows the dedicated server-unavailable explanation (`status.serverUnavailable`), not the generic failure state
- **AND** the panel offers a Retry action instead of looping

#### Scenario: Each terminal server failure class reports its own reason

- **WHEN** the terminal error is an assembly timeout, assembly failure, or authentication failure
- **THEN** the failure message carries the matching reason (`assembly_timeout`, `assembly_failed`, `auth_failed`) so the panel wording is specific, never the generic loop

#### Scenario: No local fallback is offered

- **WHEN** any server error state is displayed
- **THEN** no "Download locally" action and no "Falling back to local mode" text is rendered
- **AND** server error messages carry no `canFallback` flag
