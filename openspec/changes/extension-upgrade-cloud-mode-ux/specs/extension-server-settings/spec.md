## MODIFIED Requirements

### Requirement: Server URL from Build Configuration

The extension SHALL read the server URL from the build environment configuration (Vite env variable or manifest), not from user input. The server URL is set in the `.env` file and injected at build time. Production builds SHALL fail when `VITE_SERVER_URL` is empty, because the extension has no local download pipeline.

#### Scenario: Server URL available at runtime

- **WHEN** the extension is built with `VITE_SERVER_URL` set in the `.env` file
- **THEN** the server URL is available at runtime via `import.meta.env.VITE_SERVER_URL`
- **AND** no user-facing configuration is needed for the server URL

#### Scenario: Production build without a server URL fails

- **WHEN** a production build runs with `VITE_SERVER_URL` empty or unset
- **THEN** the build fails with an error naming `VITE_SERVER_URL`

#### Scenario: Non-production build without a server URL

- **WHEN** a development or test build without `VITE_SERVER_URL` is loaded
- **THEN** the side panel shows a "Download service not configured" state with the Download action disabled
- **AND** no download is started and no server communication is attempted

### Requirement: Server Mode Determined by Configuration

All downloads SHALL use the server-side pipeline. There is no local mode and no user-facing mode switch. The PagePocket cloud toggle only controls whether the server additionally stores the archive in the user's PagePocket account.

#### Scenario: Server mode active

- **WHEN** the extension is built with a valid `VITE_SERVER_URL`
- **THEN** all downloads use the server-side pipeline

#### Scenario: No local mode exists

- **WHEN** the user views any panel state
- **THEN** no option, warning, or action refers to a local or offline download mode

### Requirement: Server Unavailable Error Handling

When the server is configured but unreachable, the extension SHALL display a clear error state with a Retry action. The extension SHALL NOT offer a local-mode fallback. A pre-flight health check SHALL run when the panel opens, so the user learns the service is unreachable before starting a download.

#### Scenario: Server unreachable when the panel opens

- **WHEN** the side panel opens and the server health check fails
- **THEN** a non-blocking notice states that the download service is unreachable and offers Retry
- **AND** the Download action remains available

#### Scenario: Server unreachable at download start

- **WHEN** the user initiates a download and the server is unreachable
- **THEN** the extension displays a server-unavailable error state with a Retry action
- **AND** no local-mode option or warning is shown

#### Scenario: Server becomes unreachable during download

- **WHEN** the server becomes unreachable during an active download
- **THEN** the download is stopped and the extension displays a "Server connection lost" error state
- **AND** the user can retry when the server is available again

#### Scenario: Server unreachable during registration

- **WHEN** the extension attempts to register with the server and the server is unreachable
- **THEN** the extension displays "Cannot connect to server. Please check your network connection."
- **AND** retries registration automatically when the extension is next used
