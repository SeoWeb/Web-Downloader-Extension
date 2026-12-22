> Steps marked **⚠ PROD — explicit user approval required** touch production: a deploy or a live-DB grant operation. Do not do them without a direct order from the user. Sudo steps on the host go to the user.

## 1. Single source of truth (incident item 1, design D1)

- [x] 1.1 Create `scripts/prod/lib-admin-grants.sh`:
  - `ADMIN_GRANT_USER="pagepocket_admin"` and `ADMIN_GRANT_HOST="%"`.
  - `ADMIN_SCHEMA_GRANTS=("mail_db:SELECT,INSERT,UPDATE")`.
  - `ADMIN_TABLE_GRANTS` with the 8 `"schema.table:PRIVS"` pairs from design D1, with `mail_db.email_templates:DELETE` as the only `email_templates` entry.
  - `admin_grant_lines()`: emits one `GRANT ... TO '<user>'@'<host>';` per entry. Schema entries become `` ON `schema`.* `` with an unquoted wildcard; table entries become `` ON `schema`.`table` ``.
  - `admin_grants_summary()`: a one-line summary for plan output.
  - No side effects at source time, and `set -u`-safe.
  - Header documents the one-place rule: add a feature-table privilege HERE and in the CI test's pinned set, in the same change as the feature; the REVOKE-first scripts converge to it.
- [x] 1.2 Refactor `scripts/prod/create-admin-db-user.sh`:
  - Source the lib via `$(dirname "${BASH_SOURCE[0]}")`.
  - Delete `GRANT_TABLES`, `MAIL_DB`/`MAIL_SCHEMA_GRANT`/`MAIL_TABLE_GRANTS` and the hand-built `grant_lines` loop, and build the grant SQL only from `admin_grant_lines`.
  - Keep the CREATE/ALTER/REVOKE/FLUSH flow, the SHOW GRANTS evidence and the live probe; the probe's table list comes from the lib arrays.
  - Print `admin_grants_summary` in dry-run.
  - Add `--print-grants` (design D2) to the argument parsing, with usage `[--dry-run|--yes|--print-grants]`. It exits before the `.env` read.
  - End the `--yes` summary with `NEXT: bash scripts/prod/verify-admin-grants.sh && bash scripts/prod/smoke-admin.sh`.
- [x] 1.3 Refactor `scripts/prod/rotate-db-users.sh` §2b admin block:
  - Source the lib, and replace the 9 inline `GRANT ... TO '${ADMIN_USER}'` lines with `$(admin_grant_lines)` inside the same `sql_exec`, after `REVOKE ALL`.
  - Leave the service-user grants, cutover recreate and health steps untouched.
  - Replace the stale header, plan and log text ("SELECT-only", the hand-written table list on ~line 221) with `admin_grants_summary`.
  - Add `--print-grants` (admin GRANT lines only, no CREATE/ALTER/password text; exits before the `.env` read) and the same `NEXT:` line.
- [x] 1.4 Refactor `scripts/prod/create-mail-db.sh`:
  - Source the lib, and delete its `GRANT_TABLES` and `MAIL_TABLE_GRANTS=(mail_db.email_templates:SELECT,INSERT,UPDATE,DELETE)`.
  - Emit the admin grants only from `admin_grant_lines`, so `email_templates` becomes plain `DELETE` (the canonical form, design D1).
  - Keep the DDL, seed and probe flow untouched.
  - Update the ~line 496 rollback hint to name `verify-admin-grants.sh`.
  - Add `--print-grants` and the same `NEXT:` line.
- [x] 1.5 Check the three scripts and the lib:
  - `bash -n` on all four files.
  - Run each script with `--print-grants`. The three outputs must be the same 9 statements as `admin_grant_lines`, with exactly one `email_templates` statement (`DELETE`).
  - A dry-run of each script prints the same `admin_grants_summary`.

## 2. Drift alarm in CI (incident item 2, design D2)

- [x] 2.1 Create `pagepocket/tests/test_admin_grant_scripts.py`:
  - (a) A pinned canonical 9-grant set. Assert that the sourced lib's arrays and its `admin_grant_lines` output equal it, and on mismatch fail with "canonical set changed — update the pinned set and the spec in the same change".
  - (b) Run each of the three scripts with `--print-grants` in a subprocess whose `PATH` starts with failing `docker`/`mysql` stubs, so any call fails the test. Parse each output into normalized (object, privilege) pairs and assert `create-admin-db-user == rotate-db-users == create-mail-db == lib == pinned`. On a mismatch, name the script and list its missing and extra pairs.
  - (c) Assert each script sources the lib and contains no `GRANT_TABLES=(`, `MAIL_TABLE_GRANTS=(`, `MAIL_SCHEMA_GRANT=` or inline admin `GRANT ... TO` SQL.
  - (d) Grep sweep over `scripts/prod/**/*.sh` for `GRANT ... TO` targeting `'pagepocket_admin'`, `'${ADMIN_USER}'` or `'${ADMIN_GRANT_USER}'`, allowing only the lib. It must not false-positive on rotate's service-user `TO '${user}'` grants.
  - (e) `bash -u -c 'source …/lib-admin-grants.sh'` exits 0.
  - (f) `bash -n` on the three scripts, the lib, `verify-admin-grants.sh` and `smoke-admin.sh`.
- [x] 2.2 Add the file to the `make test` compose-contract pytest line in `pagepocket/Makefile` (`python3 -m pytest tests/test_compose_contract.py tests/test_admin_grant_scripts.py -q`), because nothing else collects `pagepocket/tests/`.
- [x] 2.3 Prove the alarm fires, then revert each mutation before commit:
  - Change one script's emitted set locally (e.g. drop the `mail_db` grant from one script's print path); `make test` must fail and name that script.
  - Add a privilege only to the lib; `make test` must fail on the pinned set.
  - Add a scratch `scripts/prod/x.sh` containing `GRANT SELECT ON a.b TO '${ADMIN_USER}'@'%'`; `make test` must fail and name it.

## 3. Live drift verifier (incident item 3, design D3)

- [x] 3.1 Create `scripts/prod/verify-admin-grants.sh` (read-only):
  - Source the lib.
  - Run `SHOW GRANTS FOR 'pagepocket_admin'@'%'` using the create-admin-db-user.sh access pattern: root password from `pagepocket/.env`, `docker exec`, a short-lived 0600 defaults file, never argv.
  - Normalize into per-privilege-per-object pairs:
    - Ignore the `GRANT USAGE ON *.*` baseline.
    - Treat any other `*.*` privilege as extra.
    - Mask any `IDENTIFIED BY`.
    - Fail loudly on unparseable lines.
  - Diff order-insensitively against the lib set, and print a MISSING/EXTRA table and a verdict.
  - Exit 0 only on zero drift. Exit non-zero on drift, a missing user (message "user pagepocket_admin@'%' does not exist") or unparseable output.
  - Issue SHOW statements only.
- [x] 3.2 Wire the verifier into the deploy checklist:
  - Add a new "Admin DB grants" section to `docs/RELEASE_CHECKLIST.md`, before the release log: run `bash scripts/prod/verify-admin-grants.sh` (expect zero drift) and then `bash scripts/prod/smoke-admin.sh` (expect all checks 200, exit 0) on the host after every backend deploy and after any grant-script run. Add a `- Admin grants verify + smoke: PASS/FAIL` line to the release-log template.
  - Add a post-deploy step to `scripts/prod/README.md` §4 "Regular deploy flow", after the health gate: run verify, then smoke, and record both.
- [x] 3.3 Wire the verifier into the grant-script steps: in `scripts/prod/README.md`, the §18 deploy checklist step 6 (`create-admin-db-user.sh`) and the §19 grant step (`create-mail-db.sh`) both end with "then `verify-admin-grants.sh` + `smoke-admin.sh`". The scripts' `NEXT:` line comes from tasks 1.2–1.4.

## 4. Admin smoke script (incident item 4, design D4)

- [x] 4.1 Create `scripts/prod/smoke-admin.sh` (GET-only):
  - Read `ADMIN_API_TOKEN` from `pagepocket/.env`. If it is missing, exit 64 naming the key and send no requests.
  - Target `ADMIN_SMOKE_URL` or `--url`, defaulting to `http://127.0.0.1:8091`. Never use `BASE_URL`.
  - Send `X-Admin-Token` on every request, and parse JSON with `python3`.
  - Run checks 1–9 from design D4: users; list quota fields (`total_bytes`, `stored_bytes`, `pending_reservations`, `pending_reservation_bytes`); detail; detail `stats` quota fields (adds `pages_this_month`, `quota_reset_at`); pages; emails; `mail?limit=1`; templates; template detail.
  - Never call `GET /api/admin/mail/{email_id}`, because it marks inbound mail read.
- [x] 4.2 Zero-data handling and output:
  - With zero users, report checks 2–6 as SKIP and print `WARNING: no users — user detail/pages/emails/quota checks NOT run`. With zero templates, report check 9 as SKIP with a WARNING.
  - SKIP is never counted as pass.
  - Print a table (check, URL, status, PASS/FAIL/SKIP) and a verdict line, and support `--json` (rows + verdict).
  - Exit 0 when all checks pass, 1 on any failure, and 2 for `INCOMPLETE` (no failures, some skipped).
- [x] 4.3 Wire the smoke script into the runbook's post-deploy steps: §4 (task 3.2), the §18/§19 checklists (task 3.3), `docs/RELEASE_CHECKLIST.md` (task 3.2), and the §18 "Probes / verification" block, which replaces the single `/api/admin/<endpoint>` probe as the service-level check. Add the lib, the verifier and the smoke script to the §12 script inventory.
- [x] 4.4 Local check: run `smoke-admin.sh` against a local admin-service with a test token:
  - empty DB: expect exit 2 and the WARNING;
  - seeded with one user and one template: expect exit 0;
  - one mail route forced to 500: expect exit 1 naming the surface.

## 5. Self-diagnosing failures (incident item 5, design D5)

- [x] 5.1 admin-service (`pagepocket/services/admin-service/main.py`):
  - In `create_app()`, register an app-level `Exception` handler that walks `__cause__`/`__context__` and SQLAlchemy `.orig` for pymysql errnos 1142/1143/1044. Exclude 1141 (`ER_NONEXISTING_GRANT`) and 1045.
  - Parse the privilege and `schema.table` from the error text, using `unknown` when the parse fails.
  - On a match:
    - log one ERROR line starting with `admin_grant_missing`, with errno, privilege, table, method and path, and `fix="run scripts/prod/create-admin-db-user.sh --yes on the host"`;
    - return 500 with JSON `{"error":"admin_grant_missing","table":…,"privilege":…,"hint":"admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host"}`.
  - Every other exception keeps the bare plain-text 500 `Internal Server Error`.
- [x] 5.2 Tests in `pagepocket/services/admin-service/tests/test_admin_service.py` (suite conventions: SQLite engine + `unittest.mock`). Monkeypatch a query helper (e.g. `list_templates`) to raise:
  - (a) a 1142 `OperationalError`, raw and SQLAlchemy-wrapped: assert the JSON body, that the hint contains `create-admin-db-user.sh --yes`, and the ERROR log line starting with `admin_grant_missing` (`caplog`);
  - (b) 1143 and 1044: the same diagnosis;
  - (c) 1141 and an unrelated `OperationalError`: a bare 500 with no marker;
  - (d) table and privilege extraction from `SELECT command denied to user 'pagepocket_admin'@'172.18.0.5' for table 'email_templates'`.
- [x] 5.3 Dashboard (`scripts/prod/admin-page/app.js`): extract an exported `errorMessageFromBody(raw, body)` helper used by `parseJsonResponse`. When `body.error === "admin_grant_missing"`, the message is `body.hint` or the constant fallback `admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host`, plus ` (table: <t>)` when `table` is present. Other bodies keep the existing `detail`-or-raw-text behavior. `errorContent` renders the message unchanged.
- [x] 5.4 Dashboard verification (admin-page conventions): a focused Node test of `errorMessageFromBody` (`test.mjs` harness pattern) covering three cases: hint present, marker without hint, and a plain-text 503 unchanged. If the harness is unavailable, document the manual check in `scripts/prod/admin-page/README.md`: point the mock server at a 500 with the JSON body and confirm that the users and mail panels show the fix command.

## 6. Runbook rule (incident item 6, design D6)

- [x] 6.1 Add a new "Admin DB grant convergence" section to `scripts/prod/README.md`, next to §18/§19, with one rules paragraph stating both rules:
  - (1) Any REVOKE-first script (`create-admin-db-user.sh`, `rotate-db-users.sh`, `create-mail-db.sh`) is a privilege-destructuring operation. Always dry-run, then `--yes`, then `verify-admin-grants.sh` (zero drift) and `smoke-admin.sh` (all checks 200). The run is not done until both pass.
  - (2) Any new DB table for the admin user ships in the same change as the grant-list update, meaning the line in `lib-admin-grants.sh` plus the pinned set in `test_admin_grant_scripts.py`. Never re-introduce per-script lists.
  - Cite the 2026-12-21 incident as rationale: a `create-admin-db-user.sh --yes` re-run stripped `mail_db`, and every mail endpoint returned 500 while the `/api/admin/users` probe passed.
- [x] 6.2 In the same edit, update the §18 admin-user row (the stale "SELECT-only on four tables") and the §18/§19 script-table rows to point at the lib and the 9-grant set. Also state that a route rename must update `smoke-admin.sh` in the same change.

## 7. Verification and production rollout

- [x] 7.1 Local verification:
  - admin-service test suite;
  - full `make test`, including `test_admin_grant_scripts.py`;
  - ruff lint;
  - `bash -n` on all six shell files;
  - `--print-grants` and dry-runs of the three grant scripts (tasks 1.5, 2.3, 4.4, 5.4);
  - `verify-admin-grants.sh` against a local/dev compose mysql where feasible.
- [ ] 7.2 **⚠ PROD — explicit user approval required.** Deploy via the `deploy-to-production` skill (a push to `pagepocket` triggers the CI-gated deploy). A deploy is required because admin-service and the dashboard JS are code.
- [ ] 7.3 **⚠ PROD — explicit user approval required; read-only first.** On the host:
  - Run `verify-admin-grants.sh` and `smoke-admin.sh` against the CURRENT state. If `create-mail-db.sh` ran last, the redundant table-level `SELECT,INSERT,UPDATE` on `mail_db.email_templates` shows as extra; record it.
  - Then run the end-to-end convergence proof: `create-admin-db-user.sh` dry-run, then `--yes` (the operation that caused the 2026-12-21 incident), then `verify-admin-grants.sh` (zero drift) and `smoke-admin.sh` (exit 0).
  - Record the outputs in the runbook deploy log and the `docs/RELEASE_CHECKLIST.md` release log.

## 8. Change closure

- [x] 8.1 `openspec validate harden-admin-grants --strict` passes, and every scenario maps to a task or test:
  - lib canonical set, `email_templates` single form, no side effects → 1.1, 2.1(a)(e)
  - scripts converge via the lib (re-run, rotate, mail-db, no quoted wildcard, print mode, `NEXT:` line) → 1.2–1.5, 2.1(b)(c), 7.3
  - CI drift test (diverging script, agreement, lib-only edit, non-allowlisted script, bash -n) → 2.1–2.3
  - live verifier (pass, missing, extra, usage baseline, missing user, writes nothing, checklist) → 3.1–3.3, 7.3
  - runbook rules (new feature grant, REVOKE-first procedure) → 6.1–6.2
  - smoke (healthy, broken mail, quota fields, zero users, zero templates, missing config) → 4.1–4.4, 7.3
  - self-diagnosing 500 (1142, 1143/1044, 1141 excluded, other exceptions) → 5.1–5.2
  - dashboard message (hint, marker without hint, other bodies) → 5.3–5.4
