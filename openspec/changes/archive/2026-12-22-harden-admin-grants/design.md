## Context

The admin dashboard's DB user `pagepocket_admin`@`'%'` (production MySQL) is provisioned and converged by three ops scripts. Each holds its own copy of the grant list, and each converges with `REVOKE ALL PRIVILEGES, GRANT OPTION` followed by re-granting from that copy:

- `scripts/prod/create-admin-db-user.sh` (§18): `GRANT_TABLES` holds `"schema.table:PRIVS"` pairs for the 7 table grants, plus a **separate `MAIL_*` block** (`MAIL_DB`, `MAIL_SCHEMA_GRANT="SELECT,INSERT,UPDATE"`, `MAIL_TABLE_GRANTS=(mail_db.email_templates:DELETE)`). The mail block is split out because a backtick-quoted `` `mail_db`.`*` `` names a literal table called `*`, not the schema wildcard; the schema-level grant must be emitted unquoted as ``ON `mail_db`.*``. The script also runs a live probe AS the new user (SELECT ok / UPDATE denied). Modes: `[--dry-run|--yes]`, dry-run by default.
- `scripts/prod/rotate-db-users.sh` (§2b admin block, ~lines 225–233): the same 9 grants as **inline SQL** in a different order (`quota_reservations` last), sent in the same `sql_exec` as `CREATE USER`/`ALTER USER ... IDENTIFIED BY`. The same file also holds the five service users' grants and the cutover and health steps, which must not be touched.
- `scripts/prod/create-mail-db.sh` (§19): `GRANT_TABLES` (the same 7 pairs) plus `MAIL_TABLE_GRANTS=(mail_db.email_templates:SELECT,INSERT,UPDATE,DELETE)`. This is a third parameterization, and it is **not byte-identical**: its `email_templates` entry repeats privileges that the schema-level grant already covers.

A fourth grant site, intentionally different, lives outside `scripts/prod/`: `pagepocket/init-users.sh` (`create_admin_user`, run from docker-entrypoint-initdb.d on a FRESH datadir). It grants schema-wide `SELECT ON auth_db.*` / `archive_db.*`, because table-level grants on tables that do not exist yet fail with ERROR 1146. It grants no mail_db or write privileges, since mail_db does not exist until create-mail-db.sh runs. It is out of this change's scope (see Open Questions) and outside the D2 sweep, which covers `scripts/prod/` only.

**Incident (2026-12-21).** A re-run of `create-admin-db-user.sh --yes` whose list predated the mail feature REVOKE-stripped every `mail_db` grant. All admin mail endpoints returned a bare 500 (`SELECT command denied ... for table 'email_templates'`, errno 1142) until the grants were restored manually. The post-deploy probe hit only `/api/admin/users`, which still worked. Two root causes:

1. **The invariant was distributed and memory-based.** Three hardcoded copies, three REVOKE-first convergences, and no mechanism forcing a feature's grant into all three. Any "converge to my list" script is a loaded gun pointed at whatever its list forgot.
2. **Nothing verified the outcome.** No static comparison of the scripts' sets, no live-DB check against the intended set, and no smoke test over all admin endpoints. The failure itself was a bare 500 that named neither cause nor fix.

The three lists now converge to the same _effective_ 9-grant privilege set. This was verified 2026-12-22 by programmatic extraction, but only because two of them were hand-synced after the incident (commits `dff7568`, `5da1bf2`). `SHOW GRANTS` still differs depending on which script ran last, because of the `email_templates` form.

Verification environment facts:

- **CI test entry point.** CI runs backend tests via `make test` in `pagepocket/Makefile`. That target runs the per-service suites plus `tests/test_compose_contract.py` **by explicit path**, so a new file in `pagepocket/tests/` is NOT collected automatically.
- **No shellcheck.** Shellcheck is not installed, so bash validation is `bash -n` via subprocess.
- **admin-service.** It lives at `pagepocket/services/admin-service/main.py`, listens on :8091 on host loopback, and authenticates via the `X-Admin-Token` header that nginx injects. It has no exception handling around DB queries, so any unhandled exception surfaces as Starlette's bare plain-text `Internal Server Error`.
- **Dashboard.** `scripts/prod/admin-page/app.js` builds error messages in `parseJsonResponse` (prefers `body.detail`, else the raw body text) and renders `err.message` in `errorContent`. Its test convention is exported builder functions unit-tested in Node via an out-of-repo harness (`admin-page/README.md`: `mock_server.py` + `test.mjs`), not a CI suite.
- **`BASE_URL` is already taken.** In `pagepocket/.env`, `BASE_URL` is the PUBLIC site URL (`.env.example`: `#BASE_URL=https://pagepocket.app`), not the admin-service URL.

## Goals / Non-Goals

**Goals:**

- One canonical definition of the `pagepocket_admin` privilege set, in one file, sourced by all three scripts, so the mail-feature divergence cannot be re-created silently.
- Drift detection at both layers: static (in CI, before merge, comparing what each script actually emits) and live (on the host, after any grant-script run and on every deploy).
- An admin smoke check that covers every admin read surface, not just `/api/admin/users`.
- Breakage that does occur explains itself: the log, the API and the dashboard name the missing grant and the fix command, instead of returning a bare 500.
- Runbook rules that treat REVOKE-first scripts as destructive and bind new admin tables to a grant-list update in the same change.

**Non-Goals:**

- Changing the effective privilege set (the 9 grants stay as converged today). The only representational change is the redundant `email_templates` form, which D1 unifies.
- Covering the five service users (`pagepocket_<svc>`) in the shared lib.
- Automatic grant enforcement at deploy time, or a MySQL-side assurance mechanism.
- Any change to the monolith (`server/`), protos or DB migrations.
- Introducing shellcheck or a JS test framework into CI.

## Decisions

**D1 — Single source of truth: `scripts/prod/lib-admin-grants.sh` (two arrays + one SQL emitter), sourced by all three scripts.**

The lib defines the canonical set in a form that maps 1:1 onto SQL grant syntax without the quoted-star hazard:

- `ADMIN_GRANT_USER="pagepocket_admin"`, `ADMIN_GRANT_HOST="%"`.
- `ADMIN_SCHEMA_GRANTS=("mail_db:SELECT,INSERT,UPDATE")`: schema-level grants, emitted as ``GRANT <privs> ON `<schema>`.*`` (the `*` is never backtick-quoted).
- `ADMIN_TABLE_GRANTS=(...)`: the 8 table-level grants as `"schema.table:PRIVS"` pairs: `auth_db.users:SELECT`, `auth_db.refresh_tokens:SELECT`, `archive_db.pages:SELECT`, `archive_db.user_quotas:SELECT`, `archive_db.quota_reservations:SELECT`, `auth_db.migration_tokens:SELECT,INSERT,UPDATE`, `auth_db.pro_grant_tokens:SELECT,INSERT,UPDATE`, `mail_db.email_templates:DELETE`.
- `admin_grant_lines()`: the ONE implementation of the quoting rule. It prints one `GRANT ... TO '<user>'@'<host>';` statement per entry. Schema entries become ``ON `schema`.*`` and table entries become `` ON `schema`.`table` ``.
- `admin_grants_summary()`: a one-line human summary for plan and summary output.

**Canonical `mail_db.email_templates` form: table-level `DELETE` only.** The decision rests on the privileges admin-service actually uses on that table (`pagepocket/services/admin-service/queries.py`):

- `SELECT` in `_TEMPLATE_LIST_SQL` and `_TEMPLATE_BY_ID_SQL` (`FROM mail_db.email_templates t`).
- `INSERT` in `_INSERT_TEMPLATE_SQL`.
- `UPDATE` in `_UPDATE_TEMPLATE_SQL`.
- `DELETE` in `_DELETE_TEMPLATE_SQL`, which is the only `DELETE FROM` anywhere in admin-service. `mail_db.emails` is never deleted from.

The schema-level `SELECT,INSERT,UPDATE ON mail_db.*` grant already covers the first three. It is required anyway for `mail_db.emails`, which admin-service selects, inserts and updates. DELETE on `email_templates` is therefore the only privilege that needs a table-level grant. Repeating `SELECT,INSERT,UPDATE` at table level (create-mail-db.sh's current form) adds no access. It also makes `SHOW GRANTS` depend on which script ran last, which is exactly the kind of near-duplicate that let the lists drift apart in review. The `DELETE`-only form is also the one two of the three scripts already emit. After the first converging run, the live user loses only the redundant table-level row; effective privileges are unchanged.

**How the scripts consume the lib.** Each script resolves the lib relative to its own path (`source "$(dirname "${BASH_SOURCE[0]}")/lib-admin-grants.sh"`) and builds the admin grant SQL ONLY from `admin_grant_lines` (create-admin-db-user.sh and create-mail-db.sh as their grant step; rotate-db-users.sh inside its admin `sql_exec`). Their own `pagepocket_admin` lists (`GRANT_TABLES`, `MAIL_SCHEMA_GRANT`, `MAIL_TABLE_GRANTS`, the inline SQL) are deleted. Each script keeps its CREATE/ALTER/REVOKE/FLUSH flow, logging and probes, and prints `admin_grants_summary` in its plan output. Adding a privilege for a new feature table therefore touches exactly one line in one file.

Lib constraints: MUST be sourceable with `set -u` under bash 4+, and MUST have no side effects (assignments and function definitions only). Its header documents the workflow: "add a privilege for a new DB table HERE, in the same change as the feature; the REVOKE-first scripts converge to it on their next run".

Alternatives considered:

- (a) One array with a `"mail_db.*:..."` entry: every consumer needs a special case, which means three chances to re-introduce the quoted-star bug.
- (b) Raw SQL strings: cannot be parsed reliably and drift in formatting.
- (c) A JSON/Python source parsed by bash: adds a runtime dependency for no gain.
- (d) A full `SELECT,INSERT,UPDATE,DELETE` on `email_templates`: rejected as redundant (see above). It would only matter if the schema-level grant were narrowed, which is a canonical-set change made in this one file anyway.

**D2 — CI drift alarm: `pagepocket/tests/test_admin_grant_scripts.py`, comparing the sets the three scripts actually emit.**

To compare what each script _emits_, not just whether it sources the lib, each script gains a `--print-grants` mode. The mode is parsed together with `--dry-run|--yes`. It sources the lib, builds the admin grant statements with the same function and variable the grant step uses, prints ONLY those `GRANT` statements (no CREATE/ALTER/password text) to stdout, and exits 0. It does this before any `.env` read, `docker`/`mysql` call or file write. Because of D1's rule that the grant step's admin SQL comes only from `admin_grant_lines`, the printed set is the emitted set.

The test is added to the explicit pytest line of `make test` (`pytest tests/test_compose_contract.py tests/test_admin_grant_scripts.py -q`). It asserts:

1. **Canonical set pinned.** The test pins the 9-grant set and points at the runbook rule in a comment. The lib is sourced in a subprocess, and its arrays and its `admin_grant_lines` output must equal the pinned set.
2. **Emitted sets identical across scripts and equal to the lib.** Each of the three scripts is run with `--print-grants` in a subprocess with an empty `PATH` prefix of failing `docker`/`mysql` stubs. A stub invocation fails the test, which proves the mode has no side effects. Each output is parsed into a normalized set of `(object, privilege)` pairs, and the test asserts `create-admin-db-user == rotate-db-users == create-mail-db == lib == pinned`. On a mismatch it fails naming the script and listing its missing and extra pairs, so editing one list and not the others fails the build.
3. **No private lists.** Each script sources `lib-admin-grants.sh`. Outside the lib, no `GRANT ... TO` targeting the admin user appears in any of them, and none declares `GRANT_TABLES=(`, `MAIL_TABLE_GRANTS=(` or `MAIL_SCHEMA_GRANT=`. This keeps the print path and the emit path the same.
4. **Divergence sweep.** Every `scripts/prod/**/*.sh` is grepped for admin-user re-grant statements. The pattern matches the literal `'pagepocket_admin'` and the variable forms `'${ADMIN_USER}'` and `'${ADMIN_GRANT_USER}'`, and must not false-positive on rotate's service-user `TO '${user}'` grants. Only the lib may contain the emit template, so a new script that re-grants the admin user with its own list fails CI.
5. **Side-effect-free source.** `bash -u -c 'source scripts/prod/lib-admin-grants.sh'` exits 0 with no docker or mysql on PATH.
6. **Syntax gate.** `bash -n` on the three scripts, the lib, `verify-admin-grants.sh` and `smoke-admin.sh`.

Alternatives considered:

- Comparing list text with grep or regex: brittle against formatting and blind to the emit rule.
- Running `--yes` against stubbed docker: rotate-db-users.sh rewrites `.env` and recreates containers, which is far too much machinery for a unit test.
- A separate CI job: `make test` is already the CI and local gate.

**D3 — Live drift verifier: `scripts/prod/verify-admin-grants.sh` (read-only), wired into every grant change and every deploy.**

It uses the same access pattern as `create-admin-db-user.sh`'s evidence step: root password from `pagepocket/.env` (`MYSQL_ROOT_PASSWORD`), `docker exec` into the running mysql container (`PP_MYSQL_CONTAINER` override), and credentials in a short-lived 0600 defaults file, never on argv. It runs `SHOW GRANTS FOR 'pagepocket_admin'@'%'` once and normalizes the output into per-privilege-per-object pairs. MySQL prints `SELECT, INSERT, UPDATE` with spaces and in its own order, so the diff against the sourced lib set is order-insensitive.

Parsing rules:

- The `GRANT USAGE ON *.* TO ...` line MySQL always emits is the no-privilege baseline. It is ignored, counted neither as extra nor as unparseable.
- Any other global (`*.*`) privilege counts as extra.
- Any `IDENTIFIED BY` output is masked, so a password hash is never printed.
- An unknown statement shape makes the run fail loudly and never passes silently.

Output: a missing/extra table followed by a one-line verdict. The script exits 0 only on zero drift, and non-zero on drift, on unparseable output, or when the user does not exist (with a clear "user missing" message). It performs only SHOW statements.

Where it runs:

- (a) Every grant-script run: the three scripts end their `--yes` summary with `NEXT: bash scripts/prod/verify-admin-grants.sh && bash scripts/prod/smoke-admin.sh`, and the runbook makes that step mandatory (D6).
- (b) Every deploy: `scripts/prod/README.md` §4 "Regular deploy flow" gains a post-deploy step (verify, then smoke), and `docs/RELEASE_CHECKLIST.md` gains an "Admin DB grants" section with the same two commands and the expected results (zero drift, all checks 200).
- (c) The §18 and §19 deploy checklists, after their grant-script steps.

**D4 — Admin smoke script: `scripts/prod/smoke-admin.sh` (GET-only), covering every admin read surface and the quota fields.**

Configuration: it reads `ADMIN_API_TOKEN` from the host `pagepocket/.env` and sends it as `X-Admin-Token`, the same header nginx injects. The target is `ADMIN_SMOKE_URL` (process env or `--url`), defaulting to the admin-service loopback `http://127.0.0.1:8091`. Direct loopback avoids the basic-auth hop. It deliberately does NOT read `BASE_URL`, which in `pagepocket/.env` is the public site URL. JSON is parsed with `python3`, already a dependency of `scripts/prod/update-cloudflare-ips.sh`.

Checks, matching the real routes in `main.py`:

| #   | Check                 | Route                                                  | Assertion                                                                                                                                |
| --- | --------------------- | ------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------- |
| 1   | users                 | `GET /api/admin/users`                                 | 200; body has a `users` array                                                                                                            |
| 2   | quota fields (list)   | same response                                          | every user row carries `total_bytes`, `stored_bytes`, `pending_reservations`, `pending_reservation_bytes`                                |
| 3   | detail                | `GET /api/admin/users/{id}`                            | 200                                                                                                                                      |
| 4   | quota fields (detail) | same response                                          | `stats` carries `pages_this_month`, `quota_reset_at`, `total_bytes`, `stored_bytes`, `pending_reservations`, `pending_reservation_bytes` |
| 5   | pages                 | `GET /api/admin/users/{id}/pages`                      | 200                                                                                                                                      |
| 6   | emails                | `GET /api/admin/users/{id}/emails`                     | 200                                                                                                                                      |
| 7   | mail                  | `GET /api/admin/mail?limit=1`                          | 200                                                                                                                                      |
| 8   | templates             | `GET /api/admin/mail/templates`                        | 200                                                                                                                                      |
| 9   | template detail       | `GET /api/admin/mail/templates/{id}` (first id from 8) | 200                                                                                                                                      |

The `{id}` for checks 3–6 is the first user id from check 1.

Excluded on purpose:

- `GET /api/admin/mail/{email_id}`: it has a documented side effect, since it marks unread inbound mail read. The mail list already exercises `mail_db.emails` SELECT.
- All POST/PUT/DELETE routes.

**Zero-data rule:** when check 1 returns zero users, checks 2–6 are reported as `SKIP` with a visible `WARNING: no users — user detail/pages/emails/quota checks NOT run` line. The same applies to check 9 when there are zero templates. Skipped checks are never counted as passed.

Exit codes:

- 0: every check passed and none were skipped.
- 1: any check failed (non-200, missing field, transport error).
- 2: no failure but at least one check skipped, so the verdict reads `INCOMPLETE`.
- 64: missing configuration, with a clear message naming the env key and no requests sent.

Output: a pass/fail/skip table (check, URL, status) with a verdict line, and a `--json` option (rows plus verdict). This closes the gap that hid the incident.

Alternatives considered:

- Probing through the public vhost by default: basic auth is interactive and host-specific.
- A Python smoke script: ops scripts here are bash + curl.
- Treating zero users as a pass: rejected, because a smoke run that checked nothing must not look green.

**D5 — Self-diagnosing failures: one app-level exception handler in admin-service, plus a dashboard error path that shows the fix command.**

In `create_app()`, register a handler for `Exception` that walks the exception chain (`__cause__`/`__context__`, SQLAlchemy's `.orig`) for a MySQL permission error. It matches any of:

- **1142** `ER_TABLEACCESS_DENIED_ERROR`: `<PRIV> command denied to user ... for table '<t>'`, the incident's error.
- **1143** `ER_COLUMNACCESS_DENIED_ERROR`: column-level denial. This becomes relevant if the canonical set is ever narrowed to column grants (see Open Questions).
- **1044** `ER_DBACCESS_DENIED_ERROR`: schema-level denial.

pymysql maps all three to `pymysql.err.OperationalError`, which SQLAlchemy wraps as `sqlalchemy.exc.OperationalError`.

**Why 1141 is excluded, even though the incident analysis names it:** 1141 is `ER_NONEXISTING_GRANT` ("There is no such grant defined for user ..."). MySQL raises it only for GRANT/REVOKE/SHOW GRANTS statements, never for a denied SELECT/INSERT/UPDATE/DELETE. admin-service issues no such statements, so 1141 can never reach the handler, and matching it would only widen the net without catching any real failure. 1045 (login access denied) is also excluded: that is a credentials failure, not a missing grant, and the fix command would be wrong for it.

On a match:

- **Log (loud):** one `logger.error` line beginning with the stable marker `admin_grant_missing`. It includes the errno, the denied privilege, the table (`schema.table`, parsed from the error text; `unknown` if the parse fails), the request method and path, and the fix command. Example: `admin_grant_missing errno=1142 privilege=SELECT table=mail_db.email_templates route=GET /api/admin/mail/templates fix="run scripts/prod/create-admin-db-user.sh --yes on the host"`. The marker is greppable in `docker compose logs admin-service`.
- **Response:** HTTP 500 with the JSON body `{"error":"admin_grant_missing","table":"<schema.table>","privilege":"<PRIV>","hint":"admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host"}`. `create-admin-db-user.sh` really accepts `--yes` (`usage: $0 [--dry-run|--yes]`).
- **Everything else:** any other exception keeps the previous behavior exactly (bare plain-text 500 `Internal Server Error`), so the handler cannot silently reclassify unrelated bugs.

Dashboard: `parseJsonResponse` in `app.js` delegates message building to a small exported helper. When the body's `error == "admin_grant_missing"`, the message is the body's `hint`, or, if `hint` is absent, the constant fallback `admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host`. A `table` value is appended when present. Other bodies keep the existing behavior (`detail`, else raw text). `errorContent` renders that message in place of `Internal Server Error`.

Alternatives considered:

- Per-route try/except: N routes of boilerplate, and one missed route re-creates the blind spot.
- HTTP 503: the service is healthy, and the failure is authorization-shaped and stays until grants converge.
- Middleware: Starlette's `exception_handler(Exception)` is the supported seam, and tests drive it through the app exactly as production does.

Tests follow the admin-service suite conventions (SQLite engine + `unittest.mock`). The handler, the JSON body and the log marker are tested for each of 1142, 1143 and 1044, both raw pymysql and SQLAlchemy-wrapped. A 1141 error and an unrelated `OperationalError` must fall through to the bare 500. The table and privilege extraction is also tested.

**D6 — Runbook rules in `scripts/prod/README.md`.**

A new "Admin DB grant convergence" section, placed next to §18/§19 the way §8b sits beside its ops flow, holds one rules paragraph with two rules:

- **(a) REVOKE-first scripts are privilege-destructuring operations.** `create-admin-db-user.sh`, `rotate-db-users.sh` and `create-mail-db.sh` each REVOKE ALL before re-granting, so a run strips anything the canonical set lacks. Every run follows dry-run, review the printed grant summary, `--yes`, then `verify-admin-grants.sh` (expect zero drift) and `smoke-admin.sh` (expect all checks 200). The run is not done until both pass.
- **(b) New DB tables for the admin user ship with the grant-list update in the same change.** That means a line in `lib-admin-grants.sh` plus the pinned set in the CI test. Per-script grant lists no longer exist and must never be re-introduced.

The section cites the 2026-12-21 incident as rationale. The same edit updates the §4 post-deploy steps (D3/D4), the §18 checklist step 6 and the §19 grant step, the §18/§19 script-table rows and the §18 admin-user row (whose "SELECT-only on four tables" wording is stale), and the §12 script inventory, which adds the lib, the verifier and the smoke script.

## Risks / Trade-offs

- [Lib sourcing changes script environments] → The lib defines only `ADMIN_*` names and two functions, with `set -u`-safe defaults and no side effects. The CI test sources it in a subprocess, and `bash -n` gates the scripts.
- [`--print-grants` drifts from the real emit path] → Both read the same variable built by `admin_grant_lines`. The CI test forbids any other admin GRANT text in the scripts, and the host-side proof (task 3.3) diffs the live result with the verifier.
- [Refactor silently changes emitted SQL] → The end state is pinned three ways: the CI test's pinned set, the verifier's live diff, and the task 3.3 host convergence proof.
- [First converging run drops create-mail-db.sh's redundant table-level `SELECT,INSERT,UPDATE` on `email_templates`] → Effective privileges are unchanged, because the schema-level grant covers them. The pre-refactor verifier run records the row as extra (task 3.3).
- [SHOW GRANTS output varies by MySQL version] → The verifier treats unparseable lines as failure, and the mysql image is pinned in compose.
- [Exception handler masks real bugs] → It matches only 1142/1143/1044. Everything else falls through to the unchanged bare 500, and tests assert both paths.
- [Smoke is GET-only, so it cannot detect lost write grants (INSERT/UPDATE on `migration_tokens`/`pro_grant_tokens`, `mail_db` INSERT/UPDATE, DELETE on `email_templates`)] → The verifier's exact set diff covers those, and the runbook and checklist always run it before the smoke.
- [Smoke exit 2 on an empty DB blocks an "all green" checklist on a fresh install] → Intentional: an incomplete smoke must not read as a pass. The operator records the WARNING in the deploy log.
- [Smoke brittleness against route changes] → A route rename is a code change that must update `smoke-admin.sh` in the same change, as stated in the runbook section.
- [Grant set pinned in two places (lib + test)] → Deliberate: a plausible-looking lib edit without a spec change fails CI.
- [rotate-db-users.sh recreates admin-service mid-rotation] → Behavior is unchanged; only the source of the grant list moves.

## Migration Plan

1. Land D1–D3 and D6 (lib, script refactor with `--print-grants`, CI test, verifier, README and RELEASE_CHECKLIST). No deploy is needed, because the ops scripts run only when invoked on the host.
2. Land D4–D5 (smoke script, admin-service handler, dashboard message). The service and dashboard code ships via the normal CI-gated push to `pagepocket` (⚠ PROD approval).
3. Host validation, read-only first (⚠ PROD approval):
   - `verify-admin-grants.sh`: expect only the redundant `email_templates` row as extra, if `create-mail-db.sh` ran last.
   - `smoke-admin.sh`: expect all checks to pass.
   - The end-to-end proof: `create-admin-db-user.sh` dry-run, `--yes`, then `verify-admin-grants.sh` (zero drift) and `smoke-admin.sh` (all 200). This is the exact sequence that broke on 2026-12-21.
4. Rollback: `git revert` and redeploy for the service and dashboard. The effective grant set is the same before and after, and any grant script can re-converge it.

## Open Questions

- Not decided here (user decision): whether `pagepocket/init-users.sh` should also derive its fresh-datadir admin grants from the lib, or stay documented as the one allowed exception. It cannot use table-level grants before the tables exist.
- Not decided here (user decision): whether the canonical set should be narrowed. Examples: column-level SELECT on `auth_db.users` excluding `password_hash` (admin-service only tests it for NULL), and dropping `auth_db.refresh_tokens` (no admin-service query reads it). This change keeps the effective set unchanged.
- Not decided here (user decision): the `ROOT_PW` fallback. All three grant scripts do `ROOT_PW="${ROOT_PW:-pagepocket}"`, so when `MYSQL_ROOT_PASSWORD` is absent from `pagepocket/.env` they silently try a literal default root password. The question is whether that fallback should become a hard failure; the verifier inherits the same access pattern until this is decided.
- Not decided here (user decision): whether `pagepocket_admin` should stay on the `'%'` host or be pinned to the compose network range. This change keeps `'%'`, and the lib's `ADMIN_GRANT_HOST` and the verifier use it.
- Deferred (out of scope): extending the shared-lib mechanism to the five service users' grants, and a periodic (cron/timer) drift check. The runbook's "after any grant-script run" rule and the per-deploy checklist step cover today's exposure.
