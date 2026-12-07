## ADDED Requirements

### Requirement: Monolith migrations exercised in CI

CI SHALL run the monolith's Alembic migrations (`server/app/db/migrations`) against MySQL 8 whenever monolith paths change. Two runs are required. The first upgrades an empty database to head and verifies the resulting schema matches the ORM models. The second upgrades a database at revision 008 that is populated with representative data to head and asserts the data transforms of later revisions. Those assertions are: API keys stored only as SHA-256 hashes that match the original keys (009); duplicate HTML chunk rows collapsed and the unique `(session, page, scroll index)` index present (010). A migration failure or schema mismatch MUST fail the CI run.

#### Scenario: Upgrade from empty

- **WHEN** CI runs `alembic upgrade head` against an empty MySQL 8 database
- **THEN** the migration succeeds and a model-vs-database schema comparison reports no differences

#### Scenario: Upgrade from populated revision 008

- **WHEN** CI loads the revision-008 fixture (clients with plaintext keys, duplicate html_chunks rows) and runs `alembic upgrade head`
- **THEN** every client's stored hash equals the SHA-256 of its fixture key and no plaintext key column remains
- **AND** no duplicate `(session, page, scroll index)` html_chunks rows remain and the unique index exists

#### Scenario: Broken migration fails CI

- **WHEN** a change introduces a migration that errors on MySQL 8
- **THEN** the CI job fails
