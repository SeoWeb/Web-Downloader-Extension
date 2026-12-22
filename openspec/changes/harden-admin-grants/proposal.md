## Why

On 2026-12-21 a routine re-run of `scripts/prod/create-admin-db-user.sh --yes` (part of the fix-quota-meter-drift rollout) wiped every `mail_db` privilege from the admin dashboard DB user `pagepocket_admin`: the script's hardcoded grant list predated the admin-mail feature, and its REVOKE-first convergence strips everything not on that list. Every admin mail endpoint returned 500 (`SELECT command denied ... for table 'email_templates'`) until the grants were restored manually. Root cause: the privilege invariant for `pagepocket_admin` is distributed across three ops scripts, each with its own hardcoded copy, and no mechanism forces them to agree — plus zero verification anywhere (no static check, no live-DB drift check, and a post-deploy probe that only hit `/api/admin/users`, which worked and hid the breakage). The immediate script gaps were fixed on `pagepocket` (commits `dff7568`, `5da1bf2`), but the divergence mechanism is untouched: the same incident can happen with the next feature that needs a grant.

## What Changes

- **Single source of truth for the `pagepocket_admin` privilege set (D1):** a new `scripts/prod/lib-admin-grants.sh` defines the canonical grant set once; `create-admin-db-user.sh`, `rotate-db-users.sh` and `create-mail-db.sh` source it and their own per-script `pagepocket_admin` grant lists are removed. REVOKE-first convergence, logging and probes in each script stay; only the lists are shared.
- **CI static drift test (D2):** `pagepocket/tests/test_admin_grant_scripts.py` asserts all three scripts emit the identical canonical set from the lib, that the scripts' bash parses (`bash -n` via subprocess — shellcheck is not installed), and that no other script in `scripts/prod/` re-grants `pagepocket_admin` with a diverging list (grep sweep + explicit allowlist). Runs via `make test` in CI.
- **Live drift verifier (D3):** `scripts/prod/verify-admin-grants.sh` — read-only `SHOW GRANTS FOR 'pagepocket_admin'@'%'`, diffed against the canonical set from the lib; prints missing/extra, exits non-zero on any drift or on a missing user. Documented as a deploy-checklist step and an "after any grant-script run" check.
- **Admin smoke script (D4):** `scripts/prod/smoke-admin.sh` — asserts HTTP 200 on every admin read (GET) surface (`/api/admin/users`, one user's detail + `/pages` + `/emails`, `/api/admin/mail?limit=1`, `/api/admin/mail/templates`) using `ADMIN_API_TOKEN` + `BASE_URL` from the host env, prints a pass/fail table, `--json` output option, exits non-zero on any failure. This closes the verification gap that hid the incident.
- **Self-diagnosing grant failures (D5):** admin-service catches MySQL permission errors (pymysql errnos 1142 table / 1143 column / 1044 database access denied, raised as or wrapped in SQLAlchemy `OperationalError`) and answers 500 with a JSON body `{"error":"admin_grant_missing","table":"<t>","hint":"run scripts/prod/create-admin-db-user.sh --yes on the host"}`, logged at ERROR with marker `admin_grant_missing`; the dashboard renders that hint instead of the bare `Internal Server Error` text. Non-permission errors keep the previous bare behavior.
- **Runbook rules (D6):** `scripts/prod/README.md` gains an "Admin DB grant convergence" section (the canonical set lives in the lib; a privilege for a new DB table is added to the lib in the SAME change as the feature; never edit per-script lists), deploy-checklist steps (verify + smoke after any REVOKE-converging script), and the 2026-12-21 incident as rationale.

Scope guards: no changes to the monolith (`server/`), no proto changes, no DB migrations. The ops scripts and CI test need no deploy; the admin-service + dashboard JS changes ship via a normal CI-gated deploy (flagged ⚠ PROD in tasks).

## Capabilities

### New Capabilities

- `admin-grant-convergence`: the `pagepocket_admin` privilege invariant. It covers: the canonical grant set and its single-source-of-truth lib (`scripts/prod/lib-admin-grants.sh`), REVOKE-first convergence of the three provisioning scripts onto that set, the CI static drift test, the live read-only drift verifier, and the runbook rules that keep future features from re-creating the divergence.
- `admin-endpoint-diagnostics`: making admin-surface breakage visible and self-explaining. It covers: the admin smoke script over every admin read (GET) surface, the admin-service permission-error response (marker log + JSON hint body), and the dashboard rendering of that hint.

### Modified Capabilities

<!-- None: no spec in openspec/specs/ covers the admin DB user, the ops grant scripts or admin-service. -->

## Impact

- **Ops scripts:** `scripts/prod/create-admin-db-user.sh`, `scripts/prod/rotate-db-users.sh` (admin block only — service-user grants untouched), `scripts/prod/create-mail-db.sh`; new `scripts/prod/lib-admin-grants.sh`, `scripts/prod/verify-admin-grants.sh`, `scripts/prod/smoke-admin.sh`.
- **CI:** `pagepocket/tests/test_admin_grant_scripts.py` (new); `pagepocket/Makefile` `test` target must include it (it runs `tests/test_compose_contract.py` by explicit path, not by collection).
- **Admin service:** `pagepocket/services/admin-service/main.py` (permission-error handling + JSON 500 body) and its test suite; **dashboard:** `scripts/prod/admin-page/app.js` error path.
- **Runbook:** `scripts/prod/README.md` (§18/§19 admin sections, deploy checklist, new convergence section).
- **Production:** the admin-service/dashboard code ships via the normal CI-gated `pagepocket` push (⚠ PROD approval); the ops scripts take effect on the host without a deploy and are validated there read-only-first (⚠ PROD approval for the end-to-end `create-admin-db-user.sh --yes` convergence proof).
