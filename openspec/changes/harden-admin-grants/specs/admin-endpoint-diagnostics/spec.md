## ADDED Requirements

### Requirement: Admin Surface Smoke Script

The script `scripts/prod/smoke-admin.sh` SHALL assert HTTP 200 on every admin dashboard read (GET) surface: `/api/admin/users`; one user's detail, `/pages` and `/emails` routes (user id taken from the list response); `/api/admin/mail?limit=1`; and `/api/admin/mail/templates`. It SHALL read `ADMIN_API_TOKEN` and `BASE_URL` from the host `pagepocket/.env` (BASE_URL defaulting to the admin-service loopback `http://127.0.0.1:8091`), send the token as the `X-Admin-Token` header on every request, print a per-surface pass/fail table, support a `--json` output option, and exit non-zero when any surface fails or when required configuration is missing (naming the env key). It SHALL be read-only (GET requests only) and documented in `scripts/prod/README.md`'s post-deploy checks.

#### Scenario: Healthy service passes all surfaces

- **WHEN** the smoke script runs against an admin-service whose DB grants are converged
- **THEN** every probed surface MUST report pass (HTTP 200) and the script MUST exit 0

#### Scenario: Broken surface fails visibly

- **WHEN** any probed surface returns a non-200 status (e.g. a 500 from missing grants)
- **THEN** the script MUST name that surface and status in the table and exit non-zero

#### Scenario: Missing configuration fails clearly

- **WHEN** `ADMIN_API_TOKEN` is absent from `pagepocket/.env`
- **THEN** the script MUST exit non-zero naming the missing env key, without issuing requests

### Requirement: Self-Diagnosing Grant Failure Response

admin-service SHALL catch MySQL permission errors — pymysql errnos 1142 (`ER_TABLEACCESS_DENIED_ERROR`, `... command denied ... for table ...`), 1143 (`ER_COLUMNACCESS_DENIED_ERROR`) and 1044 (`ER_DBACCESS_DENIED_ERROR`), including when wrapped by SQLAlchemy `OperationalError` — and respond with HTTP 500 and the JSON body `{"error":"admin_grant_missing","table":"<t>","hint":"run scripts/prod/create-admin-db-user.sh --yes on the host"}`, where `<t>` is the missing table (and privilege) taken from the error text. It SHALL log the same at ERROR with the stable marker `admin_grant_missing`. Any other exception SHALL keep the previous behavior unchanged (bare plain-text 500 `Internal Server Error`). The admin-service test suite SHALL cover both paths (a 1142-raising query simulated via a monkeypatched session/query helper, and a non-permission exception).

#### Scenario: Missing table grant is self-diagnosed

- **WHEN** a MySQL 1142 permission error surfaces from any admin route's DB query
- **THEN** the response MUST be HTTP 500 with the JSON body carrying `error: "admin_grant_missing"`, the missing table, and the fix hint
- **AND** the service log MUST contain an ERROR entry with the marker `admin_grant_missing`

#### Scenario: Other exceptions keep the bare behavior

- **WHEN** a non-permission exception (e.g. an unrelated `OperationalError`) surfaces from a route
- **THEN** the response MUST be the previous bare plain-text 500 `Internal Server Error`, with no `admin_grant_missing` body or log marker

### Requirement: Dashboard Renders Grant Failure Hint

The admin dashboard (`scripts/prod/admin-page/app.js`) SHALL surface the fix hint for a grant-failure response: when an error response body carries `error == "admin_grant_missing"`, the error message shown to the operator SHALL be the body's `hint` (instead of the bare body text). Bodies without that field SHALL keep the existing message behavior (`detail` string, else raw text). The hint-rendering behavior SHALL be asserted by a focused Node-based test of the exported message-extraction helper (per the admin-page test conventions) or, where the harness is unavailable, a documented manual check in `scripts/prod/admin-page/README.md`.

#### Scenario: Hint replaces the bare 500 text

- **WHEN** the dashboard receives a 500 whose JSON body is `{"error":"admin_grant_missing","table":"mail_db.email_templates","hint":"run scripts/prod/create-admin-db-user.sh --yes on the host"}`
- **THEN** the rendered error message MUST be the hint text

#### Scenario: Other error bodies keep their message

- **WHEN** the dashboard receives an error body without the `admin_grant_missing` field (e.g. a plain-text 503)
- **THEN** the rendered error message MUST be built exactly as before (detail string, else raw text)
