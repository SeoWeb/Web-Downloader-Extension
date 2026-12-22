# admin-endpoint-diagnostics Specification

## Purpose

When the admin DB user lacks a privilege, admin-service and the admin dashboard name the missing grant and the fix (`admin_grant_missing` JSON 500, one ERROR log line, dashboard hint) instead of a bare `Internal Server Error`.

## Requirements

### Requirement: Admin Surface Smoke Script

The script `scripts/prod/smoke-admin.sh` SHALL issue GET requests only, sending `ADMIN_API_TOKEN` from the host `pagepocket/.env` as the `X-Admin-Token` header. It SHALL target `ADMIN_SMOKE_URL` (env or `--url`), defaulting to the admin-service loopback `http://127.0.0.1:8091`, and SHALL NOT use `.env`'s `BASE_URL`, which is the public site URL.

It SHALL check every admin read surface:

- **users:** `GET /api/admin/users` returns 200.
- **quota fields (list):** every user row carries `total_bytes`, `stored_bytes`, `pending_reservations` and `pending_reservation_bytes`.
- **detail:** `GET /api/admin/users/{id}` returns 200, where `{id}` is the first user id from the list.
- **quota fields (detail):** the detail response's `stats` carries `pages_this_month`, `quota_reset_at`, `total_bytes`, `stored_bytes`, `pending_reservations` and `pending_reservation_bytes`.
- **pages:** `GET /api/admin/users/{id}/pages` returns 200.
- **emails:** `GET /api/admin/users/{id}/emails` returns 200.
- **mail:** `GET /api/admin/mail?limit=1` returns 200.
- **templates:** `GET /api/admin/mail/templates` returns 200.
- **template detail:** `GET /api/admin/mail/templates/{id}` returns 200 for the first listed template.

It SHALL NOT call `GET /api/admin/mail/{email_id}`, because that route marks inbound mail as read.

It SHALL print a per-check table showing pass, FAIL or SKIP, the URL and the status, plus a verdict line, and SHALL support a `--json` output option.

Exit codes:

- **0:** only when every check passed.
- **non-zero:** any failed check.
- **non-zero, verdict `INCOMPLETE`:** no check failed but at least one was skipped.
- **non-zero, no requests issued:** required configuration missing, with the missing env key named.

It SHALL be part of the runbook's post-deploy steps (`scripts/prod/README.md` §4 and the §18/§19 checklists) and `docs/RELEASE_CHECKLIST.md`, run after `verify-admin-grants.sh`.

#### Scenario: Healthy service passes all surfaces

- **WHEN** the smoke script runs against an admin-service with converged grants and at least one user and one template
- **THEN** every check MUST report pass, including both quota-field checks, and the script MUST exit 0

#### Scenario: Broken mail surface fails visibly

- **WHEN** `/api/admin/mail` or `/api/admin/mail/templates` returns 500 (as in the 2026-12-21 incident) while `/api/admin/users` returns 200
- **THEN** the script MUST mark the failing surface FAIL with its status in the table and exit non-zero

#### Scenario: Missing quota field fails

- **WHEN** a user row or the detail `stats` object lacks any of the listed quota fields
- **THEN** the corresponding quota-field check MUST fail, naming the missing field, and the script MUST exit non-zero

#### Scenario: Zero users skips detail checks with a warning

- **WHEN** `/api/admin/users` returns 200 with an empty `users` list
- **THEN** the detail, pages, emails and quota-field checks MUST be reported as SKIP, not pass
- **AND** the script MUST print a visible `WARNING` that the user-scoped checks were not run
- **AND** the script MUST NOT exit 0, and its verdict MUST read `INCOMPLETE`

#### Scenario: Zero templates skips template detail with a warning

- **WHEN** `/api/admin/mail/templates` returns 200 with an empty list
- **THEN** the template-detail check MUST be reported as SKIP with a visible `WARNING`, and MUST NOT be counted as passed

#### Scenario: Missing configuration fails clearly

- **WHEN** `ADMIN_API_TOKEN` is absent from `pagepocket/.env`
- **THEN** the script MUST exit non-zero naming the missing env key, without issuing requests

### Requirement: Self-Diagnosing Grant Failure Response

admin-service SHALL catch MySQL permission errors, whether raised directly by pymysql or wrapped by SQLAlchemy `OperationalError`:

- errno 1142 (`ER_TABLEACCESS_DENIED_ERROR`)
- errno 1143 (`ER_COLUMNACCESS_DENIED_ERROR`)
- errno 1044 (`ER_DBACCESS_DENIED_ERROR`)

It SHALL NOT treat errno 1141 (`ER_NONEXISTING_GRANT`, a GRANT/REVOKE statement error never raised by a denied query) or errno 1045 (login failure) as a grant failure.

On a match it SHALL:

- **Log loudly.** Write one ERROR log line that starts with the stable marker `admin_grant_missing` and includes the errno, the denied privilege, the table, the request method and path, and the fix command `scripts/prod/create-admin-db-user.sh --yes`.
- **Respond with a diagnosis.** Respond with HTTP 500 and the JSON body `{"error":"admin_grant_missing","table":"<schema.table>","privilege":"<PRIV>","hint":"admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host"}`, where the table and privilege are parsed from the error text, or `unknown` if they cannot be parsed.

Any other exception SHALL keep the previous behavior unchanged: a bare plain-text 500 `Internal Server Error`.

#### Scenario: Missing table grant is self-diagnosed

- **WHEN** a MySQL 1142 error (`SELECT command denied ... for table 'email_templates'`) surfaces from any admin route's DB query
- **THEN** the response MUST be HTTP 500 with a JSON body carrying `error: "admin_grant_missing"`, the table, the privilege, and a hint naming `scripts/prod/create-admin-db-user.sh --yes`
- **AND** the service log MUST contain an ERROR line starting with `admin_grant_missing` that includes the table and the fix command

#### Scenario: Column and database denials are self-diagnosed

- **WHEN** a MySQL 1143 or 1044 error surfaces from an admin route, raw or wrapped in SQLAlchemy `OperationalError`
- **THEN** the response and the log MUST be the same `admin_grant_missing` diagnosis

#### Scenario: Errno 1141 is not treated as a grant failure

- **WHEN** an exception carrying MySQL errno 1141 surfaces from a route
- **THEN** the response MUST be the bare plain-text 500 `Internal Server Error`, with no `admin_grant_missing` body or log marker

#### Scenario: Other exceptions keep the bare behavior

- **WHEN** a non-permission exception (e.g. an unrelated `OperationalError`) surfaces from a route
- **THEN** the response MUST be the previous bare plain-text 500 `Internal Server Error`, with no `admin_grant_missing` body or log marker

### Requirement: Dashboard Renders Grant Failure Hint

The admin dashboard (`scripts/prod/admin-page/app.js`) SHALL show the fix command when it receives a grant-failure response. When an error response body carries `error == "admin_grant_missing"`, the operator-visible error message SHALL be:

- the body's `hint`; or
- when `hint` is absent, the constant `admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host`.

In both cases the `table` value SHALL be appended when present, and the message SHALL replace the bare `Internal Server Error` text.

Bodies without that field SHALL keep the existing message behavior: the `detail` string, else the raw text.

The behavior SHALL be asserted in one of two ways:

- a focused Node test of the exported message-extraction helper, following the admin-page test conventions; or
- where that harness is unavailable, a documented manual check in `scripts/prod/admin-page/README.md`.

#### Scenario: Hint replaces the bare 500 text

- **WHEN** the dashboard receives a 500 whose JSON body is `{"error":"admin_grant_missing","table":"mail_db.email_templates","privilege":"SELECT","hint":"admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host"}`
- **THEN** the rendered error message MUST contain the hint text, including `create-admin-db-user.sh --yes`, and the table `mail_db.email_templates`, and MUST NOT be `Internal Server Error`

#### Scenario: Marker without hint still names the fix

- **WHEN** the dashboard receives an error body with `error: "admin_grant_missing"` but no `hint`
- **THEN** the rendered message MUST be the constant fallback naming `scripts/prod/create-admin-db-user.sh --yes`

#### Scenario: Other error bodies keep their message

- **WHEN** the dashboard receives an error body without the `admin_grant_missing` field (e.g. a plain-text 503)
- **THEN** the rendered error message MUST be built exactly as before (detail string, else raw text)
