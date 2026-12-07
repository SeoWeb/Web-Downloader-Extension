## ADDED Requirements

### Requirement: Unguessable instance identifiers with conflict rotation

The extension SHALL mint server instance identifiers using a CSPRNG (`crypto.randomUUID()`), not timestamp-plus-`Math.random()` composition, so identifiers cannot be predicted or enumerated. When registration returns `409 Conflict` for the instance identifier, the extension SHALL treat the identity as superseded: rotate to a fresh instance identifier and re-register exactly once, inside the existing single-flight registration mutex. The flow SHALL terminate in a definitive state (registered, or a surfaced authentication error) and SHALL NOT retry the same superseded identifier.

#### Scenario: Instance identifier is minted from a CSPRNG

- **WHEN** the extension needs a new instance identifier (first use or rotation)
- **THEN** the identifier has the form `ext-<UUID v4>` generated via `crypto.randomUUID()`
- **AND** `Math.random()` and `Date.now()` are not used as entropy sources for it

#### Scenario: Registration conflict rotates identity once

- **WHEN** the register endpoint responds 409 for the current instance identifier
- **THEN** the extension mints a fresh identifier, persists it to `chrome.storage.session`, and re-registers once
- **AND** a second consecutive 409 (or any other terminal failure) surfaces an `AuthenticationError` instead of looping

#### Scenario: Other register failures keep existing behavior

- **WHEN** registration fails with a transient error (network, 5xx) or 429
- **THEN** the existing bounded retry with backoff applies unchanged, retrying the current identifier
