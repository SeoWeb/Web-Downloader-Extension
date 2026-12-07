# Release Process Specification

## Purpose

Release procedure and hygiene for the PagePocket platform: a checklist-driven monolith release, extension version bumps before packaging, supply-chain pinning of CI actions and the protobuf codegen toolchain, and a clean release tree.

## Requirements

### Requirement: Monolith Release Procedure

Changes under `server/` SHALL never reach production implicitly or be forgotten. The deploy workflow SHALL detect `server/**` changes on the deploy branch and either run a CI-gated monolith deploy job or emit a visible warning that a manual monolith release is required. The operations runbook SHALL contain a monolith release checklist that covers: recording the previously deployed SHA; a pre-migration backup of the monolith database; host bind-mount ownership for the container's non-root uid/gid (`10001:10001` per `server/Dockerfile`) including storage and the read-only client-cert files; image build; `alembic upgrade head` with any `IRREVERSIBLE:` revisions called out (currently `009_client_api_key_hash_only`, and `010_html_chunks_page_scroll_unique`'s dedup); container recreation; a health check plus a register/authenticated-request round-trip; and a deploy-log entry.

#### Scenario: Monolith change is surfaced by the deploy workflow

- **WHEN** a push to `pagepocket` modifies `server/**`
- **THEN** the deploy workflow MUST either run the CI-gated monolith deploy job or emit a `::warning::` annotation stating that a manual monolith release is required

#### Scenario: Non-root container can write its storage

- **GIVEN** host `server/storage` is owned `root:root` with mode `0755` (state observed 2026-12-07)
- **WHEN** the monolith is released with the uid-10001 image for the first time
- **THEN** the checklist MUST have the operator run `chown -R 10001:10001 server/storage` and confirm the client key is readable by uid 10001 before the container is recreated
- **AND** the post-release round-trip (register → authenticated request that writes to storage) MUST succeed

#### Scenario: Irreversible monolith migration is backed up first

- **WHEN** the release applies monolith migration 009 (plaintext API keys NULLed)
- **THEN** a pre-migration backup of the monolith database MUST be recorded in the deploy log before `alembic upgrade head` runs

### Requirement: Extension Version Bump Before Packaging

Every extension release SHALL bump `public/manifest.json` `version` to a value strictly greater than the version currently published in the Chrome Web Store before the store package is built, and the release checklist SHALL record both versions.

#### Scenario: Package built with the live version is rejected

- **WHEN** a release package is prepared while `public/manifest.json` still carries the live store version (currently `5.0.0.5`)
- **THEN** the release checklist MUST NOT be signed off until the version is bumped

### Requirement: Supply-Chain Pinning of CI Actions

Every `uses:` reference in `.github/workflows/*.yml` — first-party `actions/*` included — SHALL be pinned to a full 40-character commit SHA with a trailing version comment, and an automated updater (Dependabot or Renovate) SHALL be configured for the `github-actions` ecosystem.

#### Scenario: Tag-pinned action fails review

- **WHEN** a workflow file contains `uses: actions/checkout@v4` (or any `@<tag>`/`@<branch>` reference)
- **THEN** a CI lint step MUST fail and name the offending line

### Requirement: Single Protobuf Codegen Toolchain Version

The repository SHALL declare exactly one `grpcio-tools` version across CI, `pagepocket/requirements-dev.txt` and any service requirements file that lists it, and the committed generated stubs SHALL be produced by that version (enforced by the existing stub-freshness guard).

#### Scenario: Pin drift is detected

- **WHEN** any requirements file or workflow pins a `grpcio-tools` version different from the others
- **THEN** CI MUST fail with a message naming the conflicting pins

#### Scenario: Stubs match the pinned toolchain

- **WHEN** the stub-freshness guard regenerates stubs with the pinned version
- **THEN** the output MUST be byte-identical to the committed stubs

### Requirement: Release Artifacts and Junk Are Not Tracked

Built release archives (`*.zip` packages of the extension) SHALL NOT be tracked in git in any directory and SHALL be covered by `.gitignore`; zero-byte stray files created by mistyped shell redirects (e.g. `pagepocket/frontend/frontend@0.1.0`, `pagepocket/frontend/next`) SHALL NOT be tracked. Pending OpenSpec change directories SHALL be committed (or deliberately discarded) before a release is tagged.

#### Scenario: Release zip is ignored

- **WHEN** a developer builds a release into `zip_test/` or `zip/`
- **THEN** `git status` MUST NOT list the produced archive as untracked or modified

#### Scenario: Clean tree at release time

- **WHEN** the release checklist is executed
- **THEN** `git ls-files` MUST NOT list any `*.zip` release archive or the known zero-byte junk files
- **AND** `git status --porcelain openspec/` MUST be empty
