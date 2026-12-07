## ADDED Requirements

### Requirement: Instance identifiers use cryptographic randomness

Extension instance identifiers sent to the server at registration SHALL be generated from a cryptographically secure source (`crypto.randomUUID()`, or `crypto.getRandomValues()` with at least 128 bits of entropy when `randomUUID` is unavailable). `Math.random()` SHALL NOT be used to mint any instance identifier, including on the initial-creation, storage-unavailable fallback, and rotation paths.

#### Scenario: Fresh instance id is unguessable

- **WHEN** the extension mints a new instance identifier (first use, rotation after a revoked key, or storage-unavailable fallback)
- **THEN** the identifier's random component comes from the Web Crypto API and carries at least 128 bits of entropy

#### Scenario: No Math.random in identifier minting

- **WHEN** an instance identifier is created on any code path
- **THEN** `Math.random` is not invoked to produce it
