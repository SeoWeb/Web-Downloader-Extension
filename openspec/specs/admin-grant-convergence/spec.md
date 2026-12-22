# admin-grant-convergence Specification

## Purpose

The admin dashboard DB user `pagepocket_admin` has one canonical privilege set, defined once in `scripts/prod/lib-admin-grants.sh`; every grant script converges onto it, CI fails on divergence, and a read-only live verifier plus a GET-only admin smoke prove production matches it after every deploy and grant-script run.

## Requirements

### Requirement: Canonical Admin Grant Set Single Source of Truth

The file `scripts/prod/lib-admin-grants.sh` SHALL be the single source of truth for the `pagepocket_admin`@`'%'` privilege set. The set is exactly these 9 grants:

- `SELECT` on `auth_db.users`
- `SELECT` on `auth_db.refresh_tokens`
- `SELECT` on `archive_db.pages`
- `SELECT` on `archive_db.user_quotas`
- `SELECT` on `archive_db.quota_reservations`
- `SELECT,INSERT,UPDATE` on `auth_db.migration_tokens`
- `SELECT,INSERT,UPDATE` on `auth_db.pro_grant_tokens`
- `SELECT,INSERT,UPDATE` on `mail_db.*` (schema-level)
- `DELETE` on `mail_db.email_templates`

The canonical form of the `mail_db.email_templates` grant SHALL be table-level `DELETE` only. admin-service uses SELECT/INSERT/UPDATE/DELETE on that table, and the schema-level `mail_db.*` grant already supplies SELECT/INSERT/UPDATE. No script SHALL emit a table-level `SELECT`, `INSERT` or `UPDATE` on `mail_db.email_templates`.

The lib SHALL represent the set as schema-level entries (`schema:PRIVS`) and table-level entries (`schema.table:PRIVS`). It SHALL also provide the one function that emits the corresponding `GRANT` statements:

- Schema-level grants are emitted as ``ON `<schema>`.*``, with the wildcard NEVER backtick-quoted.
- Table-level grants are emitted as `` ON `<schema>`.`<table>` ``.

The lib SHALL be sourceable under `set -u` with no side effects: assignments and function definitions only, and no grant executed at source time. Its header SHALL document two things: a privilege for a new DB feature table is added here, in the same change as the feature; and the REVOKE-first provisioning scripts converge to this set.

#### Scenario: Lib exposes the canonical set

- **WHEN** `lib-admin-grants.sh` is sourced and its entries and emitted `GRANT` statements are dumped
- **THEN** they MUST describe exactly the 9 grants above and nothing else

#### Scenario: email_templates has one canonical form

- **WHEN** the lib's emitted statements for `mail_db.email_templates` are inspected
- **THEN** there MUST be exactly one statement for that table, granting `DELETE` only

#### Scenario: Sourcing the lib has no side effects

- **WHEN** `bash -u -c 'source scripts/prod/lib-admin-grants.sh'` runs on a host without the mysql container or the env file
- **THEN** it MUST exit 0 and MUST NOT execute any docker, mysql or grant command

### Requirement: Grant Scripts Converge Via the Shared Lib

`create-admin-db-user.sh`, `rotate-db-users.sh` (admin block only) and `create-mail-db.sh` SHALL source `lib-admin-grants.sh` and SHALL build every `pagepocket_admin` `GRANT` statement they send from the lib's emitter.

They SHALL NOT carry their own `pagepocket_admin` grant lists: no per-script grant arrays and no inline `GRANT ... TO` admin-user SQL.

Each script SHALL keep its REVOKE-first convergence (`REVOKE ALL PRIVILEGES, GRANT OPTION` before re-granting), its logging and its probe steps, so every run converges the user onto exactly the canonical set.

Each script SHALL accept a `--print-grants` mode. That mode prints exactly the admin `GRANT` statements the grant step would send, with no password or `IDENTIFIED BY` text, and exits 0 before any env-file read, docker or mysql call, or file write.

Each script's `--yes` summary SHALL end by naming the required next step: `verify-admin-grants.sh` followed by `smoke-admin.sh`.

Script behavior outside the `pagepocket_admin` set SHALL be unchanged: rotate's service-user grants, and create-mail-db's schema, DDL and seed templates.

#### Scenario: Admin user re-run preserves mail grants

- **WHEN** `create-admin-db-user.sh --yes` runs against a user that holds the canonical set
- **THEN** the user MUST afterwards hold exactly the canonical set, including the `mail_db` schema-level grant and the `DELETE` on `mail_db.email_templates`

#### Scenario: Rotation converges to the same set

- **WHEN** `rotate-db-users.sh --yes` runs its admin block
- **THEN** the user MUST afterwards hold exactly the canonical set, and the five service-user grants MUST be unchanged

#### Scenario: Mail DB provisioning converges to the same set

- **WHEN** `create-mail-db.sh --yes` runs, including against a user still holding the old table-level `SELECT,INSERT,UPDATE,DELETE` on `mail_db.email_templates`
- **THEN** the user MUST afterwards hold exactly the canonical set, with `DELETE` as the only table-level privilege on `mail_db.email_templates`

#### Scenario: No quoted wildcard is ever emitted

- **WHEN** any of the three scripts emits its `mail_db` schema-level grant
- **THEN** the statement MUST be ``GRANT SELECT,INSERT,UPDATE ON `mail_db`.* ...`` and never a backtick-quoted `` `mail_db`.`*` `` (a literal table named `*`)

#### Scenario: Print mode is side-effect free

- **WHEN** any of the three scripts runs with `--print-grants` and no docker, mysql or env file is available
- **THEN** it MUST print only the admin `GRANT` statements and exit 0 without invoking docker or mysql or writing any file

#### Scenario: Grant run names the verification step

- **WHEN** any of the three scripts completes a `--yes` run
- **THEN** its final output MUST instruct the operator to run `verify-admin-grants.sh` and then `smoke-admin.sh`

### Requirement: CI Static Grant Drift Test

A pytest suite `pagepocket/tests/test_admin_grant_scripts.py` SHALL run in CI via `make test`, listed explicitly on the `make test` pytest line. It SHALL assert:

- **Emitted sets agree.** It runs each of the three scripts with `--print-grants` and parses each output into a normalized set of (object, privilege) pairs. These sets SHALL be identical to each other and equal to both the set emitted by the sourced lib and the canonical set pinned in the test.
- **No private lists.** Each script sources the lib and contains no `pagepocket_admin` grant list or inline admin `GRANT` SQL of its own.
- **No other re-grant sites.** No other script under `scripts/prod/` re-grants `pagepocket_admin`. This is a grep sweep matching both `'pagepocket_admin'` and the `'${ADMIN_USER}'` / `'${ADMIN_GRANT_USER}'` variable forms, with only the lib allowed to hold the emit template.
- **Syntax.** The three scripts, the lib, `verify-admin-grants.sh` and `smoke-admin.sh` pass `bash -n` via subprocess.

#### Scenario: One script's emitted set diverges

- **WHEN** any one of the three scripts emits a `pagepocket_admin` grant set that differs from the other two or from the lib
- **THEN** `make test` MUST fail, naming the offending script and listing its missing and extra grants

#### Scenario: All emitted sets agree

- **WHEN** the three scripts' `--print-grants` outputs and the lib's emitted set are the same 9 grants as the pinned canonical set
- **THEN** the drift test MUST pass

#### Scenario: New grant added only to the lib fails CI

- **WHEN** a privilege is added to the lib's canonical set without updating the set pinned in the test
- **THEN** `make test` MUST fail, stating that the canonical set changed and that the pinned set and the spec must be updated in the same change

#### Scenario: Non-allowlisted script re-granting the admin user fails CI

- **WHEN** a script under `scripts/prod/` other than the lib contains a `GRANT ... TO` statement targeting `'pagepocket_admin'` or `'${ADMIN_USER}'`
- **THEN** `make test` MUST fail, naming the script

#### Scenario: Bash syntax error fails CI

- **WHEN** any of the gated shell files fails `bash -n`
- **THEN** `make test` MUST fail with the `bash -n` error output

### Requirement: Live Grant Drift Verifier

The script `scripts/prod/verify-admin-grants.sh` SHALL be read-only and SHALL issue only `SHOW` statements. It SHALL work as follows:

- **Access.** It runs `SHOW GRANTS FOR 'pagepocket_admin'@'%'` inside the running mysql container, using the same credential access pattern as `create-admin-db-user.sh`: root password from `pagepocket/.env`, a short-lived 0600 defaults file, and credentials never on argv.
- **Comparison.** It normalizes the output into per-privilege-per-object pairs and diffs them order-insensitively against the canonical set from the sourced lib. It ignores the `GRANT USAGE ON *.*` baseline line and treats any other global privilege as extra.
- **Output and exit code.** It prints every missing and every extra grant and exits non-zero on any drift. It exits non-zero with a clear message when the user does not exist or the output cannot be parsed.
- **Secrecy.** It MUST NOT print a password or password hash.

It SHALL be wired into:

- every grant-script run, as the next step printed by the three scripts and required by the runbook;
- the runbook's post-deploy steps in `scripts/prod/README.md` §4;
- the §18 and §19 grant steps;
- `docs/RELEASE_CHECKLIST.md`, as an "Admin DB grants" checklist section.

#### Scenario: Converged database passes

- **WHEN** the verifier runs against a database where `pagepocket_admin` holds exactly the canonical set
- **THEN** it MUST print a pass summary and exit 0

#### Scenario: Missing grant fails

- **WHEN** the live grants lack any grant of the canonical set (e.g. the `mail_db` schema grant, as in the 2026-12-21 incident)
- **THEN** the verifier MUST list each missing grant and exit non-zero

#### Scenario: Extra grant fails

- **WHEN** the live grants include any grant outside the canonical set (e.g. a table-level `SELECT` on `mail_db.email_templates`)
- **THEN** the verifier MUST list each extra grant and exit non-zero

#### Scenario: Usage baseline is not drift

- **WHEN** SHOW GRANTS contains the `GRANT USAGE ON *.* TO 'pagepocket_admin'@'%'` line alongside exactly the canonical set
- **THEN** the verifier MUST NOT report that line as extra or unparseable

#### Scenario: Missing user fails clearly

- **WHEN** `pagepocket_admin`@`'%'` does not exist in the database
- **THEN** the verifier MUST exit non-zero stating that the user is missing, not reporting a parse error

#### Scenario: Verifier writes nothing

- **WHEN** the verifier runs in any state
- **THEN** the user's grants MUST be unchanged, because only SHOW statements are issued

#### Scenario: Release checklist requires the verifier

- **WHEN** an operator works through `docs/RELEASE_CHECKLIST.md` or the runbook's §4 post-deploy steps
- **THEN** there MUST be a step to run `verify-admin-grants.sh` that expects zero drift

### Requirement: Runbook Grant Convergence Rules

`scripts/prod/README.md` SHALL contain an "Admin DB grant convergence" section with a rules paragraph stating two rules.

- **(1) REVOKE-first scripts are privilege-destructuring operations.** Any REVOKE-first grant script (`create-admin-db-user.sh`, `rotate-db-users.sh`, `create-mail-db.sh`) strips every privilege its set lacks. Every run MUST therefore follow this order: dry-run, `--yes`, then `verify-admin-grants.sh` (zero drift) and `smoke-admin.sh` (all checks 200). The run is not complete until both pass.
- **(2) New tables ship with the grant update.** Any new DB table the admin user needs ships in the same change as the grant-list update, meaning the line in `lib-admin-grants.sh` plus the set pinned in the CI test. Per-script grant lists MUST NOT be re-introduced.

The section SHALL cite the 2026-12-21 incident as rationale: a `create-admin-db-user.sh --yes` re-run stripped the `mail_db` grants and every admin mail endpoint returned 500 while the `/api/admin/users` probe passed.

#### Scenario: New feature needs a grant

- **WHEN** an operator follows the runbook to give the admin dashboard access to a new DB table
- **THEN** the runbook MUST direct them to add the privilege to `lib-admin-grants.sh` and the CI test's pinned set in the feature's own change, and never to edit any script's grant handling

#### Scenario: Running a REVOKE-first script

- **WHEN** the runbook's procedure for any of the three REVOKE-first scripts is followed
- **THEN** it MUST require, in order, a dry-run, the `--yes` run, `verify-admin-grants.sh` (expect zero drift) and `smoke-admin.sh` (expect all checks 200) before the operation counts as done
