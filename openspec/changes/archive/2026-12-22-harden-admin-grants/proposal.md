## Why

**Incident (2026-12-21).** A routine re-run of `scripts/prod/create-admin-db-user.sh --yes` (part of the fix-quota-meter-drift rollout) wiped every `mail_db` privilege from the admin dashboard DB user `pagepocket_admin` on the production MySQL. The script's hardcoded grant list predated the admin-mail feature, and its REVOKE-first convergence strips everything not on that list. Every admin mail endpoint (`/api/admin/mail`, `/api/admin/mail/templates`, `/api/admin/users/{id}/emails`, template CRUD, send) returned a bare `Internal Server Error` (`SELECT command denied ... for table 'email_templates'`, MySQL errno 1142) until the grants were restored by hand. The post-deploy probe hit only `/api/admin/users`, which still worked, so the release shipped with every mail endpoint broken.

**Why it happened.**

1. **The invariant was distributed and memory-based.** Three scripts — `scripts/prod/create-admin-db-user.sh`, `scripts/prod/rotate-db-users.sh` and `scripts/prod/create-mail-db.sh` — each keep their own hardcoded grant list for `pagepocket_admin`, and each does `REVOKE ALL` then re-grants from its own list. When the mail feature added new `mail_db` privileges, only some scripts were updated, and nothing forced the others to follow. Any "converge to my list" script is a loaded gun pointed at whatever its list forgot. Even after the hand-sync on `pagepocket` (commits `dff7568`, `5da1bf2`) the lists still differ in form: `create-mail-db.sh` grants `SELECT,INSERT,UPDATE,DELETE` on `mail_db.email_templates` where the other two grant only `DELETE`.
2. **Nothing verified the outcome.** No test compares the scripts' grant sets; no post-run check compares the live DB grants against the intended set; no smoke test covers all admin endpoints (the probe of `/api/admin/users` passed while every mail endpoint was broken). And when the failure came, admin-service answered a bare 500 that named neither the cause nor the fix.

The immediate script gaps are fixed, but the mechanism that diverged is untouched: the next feature that needs a grant can repeat the incident.

## What Changes

Defense in depth, in the incident plan's priority order:

1. **Single source of truth (D1, kills the root cause):** new `scripts/prod/lib-admin-grants.sh` defines the canonical 9-grant `pagepocket_admin` set once, together with the one function that turns it into `GRANT` SQL. All three scripts source it, and their own lists are removed. The `mail_db.email_templates` statement is unified to one canonical form, table-level `DELETE` only. admin-service uses SELECT/INSERT/UPDATE/DELETE on that table; the schema-level `mail_db.*` grant already supplies SELECT/INSERT/UPDATE, so DELETE is the only privilege the table needs on top of it (see design D1). Adding a privilege for a new feature touches exactly one place.
2. **Drift alarm in CI (D2):** `pagepocket/tests/test_admin_grant_scripts.py` runs each of the three scripts in a new side-effect-free `--print-grants` mode. That mode prints exactly the statements the script's grant step would send. The test asserts that the three emitted grant sets are identical to each other, equal to the lib's set, and equal to the canonical set pinned in the test. It also runs a sweep so that no other script re-grants the admin user, and a `bash -n` gate. It runs via `make test`, so CI fails if someone edits one list and not the others.
3. **Live drift verifier (D3):** `scripts/prod/verify-admin-grants.sh` is read-only. It diffs `SHOW GRANTS FOR 'pagepocket_admin'@'%'` against the canonical set, lists any missing or extra grants, and exits non-zero on drift. It is wired into `docs/RELEASE_CHECKLIST.md`, the runbook's post-deploy steps, and the end of every grant-script run.
4. **Admin smoke script (D4):** `scripts/prod/smoke-admin.sh` asserts HTTP 200 on every admin read surface: users list, user detail, pages, emails, mail list, templates list and template detail. It also asserts that the quota fields are present on the list and detail payloads. With zero users, the user-scoped checks are skipped with a visible WARNING, are not counted as passing, and the script does not exit 0. The script is wired into the runbook's post-deploy steps.
5. **Self-diagnosing failure (D5):** admin-service handles MySQL errnos 1142/1143/1044 (table, column and database access denied). It logs a loud ERROR line with the `admin_grant_missing` marker and returns a JSON 500 whose message names the fix command (`scripts/prod/create-admin-db-user.sh --yes`). The dashboard renders that message, "admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host", instead of the bare `Internal Server Error`. Errno 1141 is deliberately excluded because it is `ER_NONEXISTING_GRANT`, a GRANT/REVOKE statement error (design D5).
6. **Runbook rule (D6):** a paragraph in `scripts/prod/README.md` states two rules. First, any REVOKE-first script is a privilege-destructuring operation: dry-run, run, then `verify-admin-grants.sh` and `smoke-admin.sh`. Second, any new DB table for the admin user ships in the same change as the grant-list update (in the lib).

Scope guards: no changes to the monolith (`server/`), no proto changes, no DB migrations, and no change to the effective privilege set. The ops scripts and the CI test need no deploy. The admin-service and dashboard JS changes ship via a normal CI-gated deploy, flagged ⚠ PROD in tasks.

## Capabilities

### New Capabilities

- `admin-grant-convergence`: the `pagepocket_admin` privilege invariant. It covers the canonical grant set and its single-source-of-truth lib, the REVOKE-first convergence of the three provisioning scripts onto that set, the CI drift test over the scripts' emitted sets, the live read-only drift verifier and where it is wired in, and the runbook rules.
- `admin-endpoint-diagnostics`: making admin-surface breakage visible and self-explaining. It covers the admin smoke script over every admin read surface (including quota fields and the zero-users WARNING), the admin-service permission-error response (marker log and JSON body naming the fix command), and the dashboard rendering of that message.

### Modified Capabilities

<!-- None: no spec in openspec/specs/ covers the admin DB user, the ops grant scripts or admin-service. -->

## Impact

- **Ops scripts:** `scripts/prod/create-admin-db-user.sh`, `scripts/prod/rotate-db-users.sh` (admin block only; service-user grants untouched) and `scripts/prod/create-mail-db.sh` source the lib, gain `--print-grants`, and print the verify and smoke next step. New files: `scripts/prod/lib-admin-grants.sh`, `scripts/prod/verify-admin-grants.sh`, `scripts/prod/smoke-admin.sh`.
- **CI:** new `pagepocket/tests/test_admin_grant_scripts.py`. The `test` target in `pagepocket/Makefile` must include it, because that target runs `tests/test_compose_contract.py` by explicit path rather than by collection.
- **Admin service:** `pagepocket/services/admin-service/main.py` (permission-error handler and JSON 500 body) and its test suite. **Dashboard:** the error path in `scripts/prod/admin-page/app.js`.
- **Runbook / checklist:** `scripts/prod/README.md` (new convergence section, §4 post-deploy steps, §18/§19 checklist steps and rows, §12 script inventory) and `docs/RELEASE_CHECKLIST.md` (new admin-DB-grants section).
- **Production:** the admin-service and dashboard code ships via the normal CI-gated `pagepocket` push (⚠ PROD approval). The ops scripts take effect on the host without a deploy and are validated there read-only first (⚠ PROD approval for the end-to-end `create-admin-db-user.sh --yes` convergence proof). The first converging run removes the redundant table-level `SELECT,INSERT,UPDATE` on `mail_db.email_templates` left by `create-mail-db.sh`; the effective privileges do not change.
