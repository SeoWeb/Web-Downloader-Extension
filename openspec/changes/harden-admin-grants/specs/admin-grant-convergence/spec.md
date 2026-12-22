## ADDED Requirements

### Requirement: Canonical Admin Grant Set Single Source of Truth

The file `scripts/prod/lib-admin-grants.sh` SHALL be the single source of truth for the `pagepocket_admin`@`'%'` privilege set, which is exactly:

- `SELECT` on `auth_db.users`
- `SELECT` on `auth_db.refresh_tokens`
- `SELECT` on `archive_db.pages`
- `SELECT` on `archive_db.user_quotas`
- `SELECT` on `archive_db.quota_reservations`
- `SELECT,INSERT,UPDATE` on `auth_db.migration_tokens`
- `SELECT,INSERT,UPDATE` on `auth_db.pro_grant_tokens`
- `SELECT,INSERT,UPDATE` on `mail_db.*` (schema-level)
- `DELETE` on `mail_db.email_templates`

The lib SHALL represent the set as exported schema-level entries (`schema:PRIVS`) and table-level entries (`schema.table:PRIVS`), and SHALL provide the one implementation that emits the corresponding `GRANT` statements — schema-level grants as `` ON `<schema>`.* `` with the wildcard NEVER backtick-quoted, table-level grants as `` ON `<schema>`.`<table>` ``. The lib SHALL be sourceable under `set -u` with no side effects (assignments and function definitions only — no grants executed at source time), and its header SHALL document that a privilege for a new DB feature table is added here in the same change as the feature, and that the REVOKE-first provisioning scripts converge to this set.

#### Scenario: Lib exposes the canonical set

- **WHEN** `lib-admin-grants.sh` is sourced and its exported entries are dumped
- **THEN** they MUST describe exactly the 9 grants above and nothing else

#### Scenario: Sourcing the lib has no side effects

- **WHEN** `bash -u -c 'source scripts/prod/lib-admin-grants.sh'` runs on a host without the mysql container or env file present
- **THEN** it MUST exit 0 and MUST NOT execute any docker, mysql, or grant command

### Requirement: Grant Scripts Converge Via the Shared Lib

`create-admin-db-user.sh`, `rotate-db-users.sh` (admin block only) and `create-mail-db.sh` SHALL source `lib-admin-grants.sh` and SHALL emit the canonical set from it; they SHALL NOT carry their own `pagepocket_admin` grant lists (no per-script grant arrays or inline `GRANT ... TO 'pagepocket_admin'` SQL). Each script SHALL keep its REVOKE-first convergence (`REVOKE ALL PRIVILEGES, GRANT OPTION` before re-granting), logging, and probe steps, so every run converges the user onto exactly the canonical set. Script-specific behavior outside the `pagepocket_admin` set (rotate's service-user grants, create-mail-db's schema/DDL and seed templates) SHALL be unchanged.

#### Scenario: Admin user re-run preserves mail grants

- **WHEN** `create-admin-db-user.sh --yes` runs against a converged user that holds the canonical set
- **THEN** the user MUST afterwards hold exactly the canonical set, including the `mail_db` schema-level grant and the `DELETE` on `mail_db.email_templates`

#### Scenario: Rotation converges to the same set

- **WHEN** `rotate-db-users.sh --yes` runs its admin block against a converged user
- **THEN** the user MUST afterwards hold exactly the canonical set, and the five service-user grants MUST be unchanged

#### Scenario: Mail DB provisioning converges to the same set

- **WHEN** `create-mail-db.sh --yes` runs against a converged user
- **THEN** the user MUST afterwards hold exactly the canonical set, with no duplicated or widened mail privilege (no per-table re-grant of what the schema-level grant covers)

#### Scenario: No quoted wildcard is ever emitted

- **WHEN** any of the three scripts emits its `mail_db` schema-level grant
- **THEN** the statement MUST be `` GRANT SELECT,INSERT,UPDATE ON `mail_db`.* ... `` — never a backtick-quoted `` `mail_db`.`*` `` (a literal table named `*`)

### Requirement: CI Static Grant Drift Test

A pytest suite `pagepocket/tests/test_admin_grant_scripts.py` SHALL run in CI via `make test` and SHALL assert: the canonical set pinned in the test equals the set exported by the sourced lib; each of the three scripts sources the lib and declares no `pagepocket_admin` grant list of its own; no other script under `scripts/prod/` re-grants `pagepocket_admin` (grep sweep with an explicit allowlist of the three scripts and the lib); and each of the three scripts plus the lib passes `bash -n` via subprocess (shellcheck is not installed). A grant-list divergence between the scripts and the lib SHALL fail the suite.

#### Scenario: Diverging per-script grant list fails CI

- **WHEN** any of the three scripts declares or emits a `pagepocket_admin` grant set that differs from the lib's
- **THEN** `make test` MUST fail, naming the offending script

#### Scenario: New grant added only to the lib fails CI

- **WHEN** a privilege is added to the lib's canonical set without updating the set pinned in the test
- **THEN** `make test` MUST fail, stating that the canonical set changed and the change spec must be updated

#### Scenario: Non-allowlisted script re-granting the admin user fails CI

- **WHEN** a script under `scripts/prod/` outside the allowlist contains a `GRANT ... TO 'pagepocket_admin'` statement
- **THEN** `make test` MUST fail, naming the script

#### Scenario: Bash syntax error fails CI

- **WHEN** any of the three scripts or the lib fails `bash -n`
- **THEN** `make test` MUST fail with the compiler error output

### Requirement: Live Grant Drift Verifier

The script `scripts/prod/verify-admin-grants.sh` SHALL be read-only. It SHALL run `SHOW GRANTS FOR 'pagepocket_admin'@'%'` inside the running mysql container using the same credential access pattern as `create-admin-db-user.sh` (root password from `pagepocket/.env`, short-lived 0600 defaults file, credentials never in argv), normalize the output into the lib's entry form (ignoring the `GRANT USAGE ON *.*` baseline line, comparing per privilege per object), and diff it against the canonical set from the sourced lib. It SHALL print any missing or extra grant and SHALL exit non-zero on any drift. If the user does not exist it SHALL exit non-zero with a clear message. It MUST NOT print a password or password hash. It SHALL be documented in `scripts/prod/README.md` as a deploy-checklist step and as the check to run after any grant-script run.

#### Scenario: Converged database passes

- **WHEN** the verifier runs against a database where `pagepocket_admin` holds exactly the canonical set
- **THEN** it MUST print a pass summary and exit 0

#### Scenario: Missing grant fails

- **WHEN** the live grants lack any grant of the canonical set
- **THEN** the verifier MUST print the missing grant(s) and exit non-zero

#### Scenario: Extra grant fails

- **WHEN** the live grants include any grant outside the canonical set
- **THEN** the verifier MUST print the extra grant(s) and exit non-zero

#### Scenario: Missing user fails clearly

- **WHEN** `pagepocket_admin`@`'%'` does not exist in the database
- **THEN** the verifier MUST exit non-zero stating the user is missing, not a parse error

#### Scenario: Verifier writes nothing

- **WHEN** the verifier runs in any state
- **THEN** the user's grants MUST be unchanged (SHOW statements only)

### Requirement: Runbook Grant Convergence Rules

`scripts/prod/README.md` SHALL contain an "Admin DB grant convergence" section stating: the canonical `pagepocket_admin` grant set lives in `scripts/prod/lib-admin-grants.sh`; a privilege for a new DB table SHALL be added to the lib in the same change as the feature that needs it; per-script grant lists MUST NOT be edited (each REVOKE-converging run re-grants from the lib only); and the deploy checklist SHALL include running `verify-admin-grants.sh` followed by `smoke-admin.sh` after any run of a REVOKE-converging grant script. The section SHALL reference the 2026-12-21 incident (a `create-admin-db-user.sh --yes` re-run stripping the `mail_db` grants and 500ing every admin mail endpoint) as rationale.

#### Scenario: New feature needs a grant

- **WHEN** an operator follows the runbook to give the admin dashboard access to a new DB table
- **THEN** the runbook MUST direct them to add the privilege to `lib-admin-grants.sh` in the feature's change, and to never edit the three scripts' grant handling

#### Scenario: After a grant-script run

- **WHEN** the runbook's checklist step for a REVOKE-converging script is followed
- **THEN** it MUST instruct running `verify-admin-grants.sh` (expect zero drift) and `smoke-admin.sh` (expect all surfaces 200) before considering the operation done
