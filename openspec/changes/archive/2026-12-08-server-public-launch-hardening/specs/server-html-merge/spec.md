## ADDED Requirements

### Requirement: HTML chunk page type is a closed set

The HTML chunk upload endpoint SHALL accept `pageType` only as one of `main` or `linked`. Any other value, including path segments such as `../`, MUST be rejected with 422 before any database or filesystem access. The merger service MUST receive the validated enum value, never the raw request string. It MUST itself refuse to create a job whose page type is outside the closed set.

#### Scenario: Valid page types accepted

- **WHEN** a client uploads a chunk with `pageType` `main` or `linked`
- **THEN** the chunk is processed normally

#### Scenario: Traversal page type rejected

- **WHEN** a client uploads a chunk with `pageType` `../../other-session/chunks/main`
- **THEN** the server responds 422
- **AND** no merger job, chunk row, or file is created

### Requirement: Confined recursive deletion

Every recursive directory deletion performed by the server SHALL be confined to the storage root. This covers chunk directories after merge, session directories on delete, expiry and eviction, and orphaned directories. Before deleting, the target MUST be resolved through the path-confinement helper against `storage_root`. A target that resolves outside `storage_root`, or to `storage_root` itself, MUST NOT be deleted and MUST be logged at ERROR level.

#### Scenario: Escaping target refused

- **WHEN** a deletion is requested for a path that resolves outside `storage_root`
- **THEN** nothing is deleted and an ERROR log entry records the refused path

#### Scenario: Normal chunk cleanup still works

- **WHEN** a session's main page is merged successfully
- **THEN** its `chunks/main/main` directory under the session directory is removed
