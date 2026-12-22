## Context

The admin dashboard's DB user `pagepocket_admin`@`'%'` is provisioned and converged by three ops scripts, each holding its own copy of the grant list and each converging with `REVOKE ALL PRIVILEGES, GRANT OPTION` followed by re-granting:

- `scripts/prod/create-admin-db-user.sh` (§18): `GRANT_TABLES` of `"schema.table:PRIVS"` pairs for the 7 table grants, plus a **separate `MAIL_*` block** (`MAIL_DB`, `MAIL_SCHEMA_GRANT="SELECT,INSERT,UPDATE"`, `MAIL_TABLE_GRANTS=(mail_db.email_templates:DELETE)`). The mail split exists because a backtick-quoted `` `mail_db`.`*` `` is a literal table named `*`, not the schema wildcard — the schema-level grant must be emitted unquoted as `` ON `mail_db`.* ``. Also carries a live probe AS the new user (SELECT ok / UPDATE denied).
- `scripts/prod/rotate-db-users.sh` (§2b admin block, ~lines 225–233): the same 9 grants as **inline SQL** in a different order (`quota_reservations` last), plus the five service users' grants and the cutover/health steps that must not be touched.
- `scripts/prod/create-mail-db.sh` (§19): `GRANT_TABLES` (the same 7 pairs) plus `MAIL_TABLE_GRANTS=(mail_db.email_templates:SELECT,INSERT,UPDATE,DELETE)` — a third parameterization with **different semantics** (its mail-table entry carries privileges the schema-level grant already covers).

A fourth, intentionally different grant site exists outside `scripts/prod/`: `pagepocket/init-users.sh` (`create_admin_user`, docker-entrypoint-initdb.d on a FRESH datadir) grants schema-wide `SELECT ON auth_db.*` / `archive_db.*` because table-level grants on not-yet-created tables fail with ERROR 1146; it grants no mail_db or write privileges (mail_db does not exist until create-mail-db.sh). It is out of this change's scope (see Open Questions) and outside the D2 sweep, which covers `scripts/prod/` only.

The three lists currently converge to the same effective 9-grant privilege set (verified 2026-12-22 by programmatic extraction; the emitted statements are NOT byte-identical — create-mail-db.sh grants `SELECT,INSERT,UPDATE,DELETE` on `mail_db.email_templates` where the other two grant only `DELETE`, so SHOW GRANTS differs depending on which script ran last) — but only because two of them were hand-synced after the 2026-12-21 incident (commits `dff7568`, `5da1bf2` on `pagepocket`). That incident: a re-run of `create-admin-db-user.sh --yes` whose list predated the mail feature REVOKE-stripped every `mail_db` grant; all admin mail endpoints 500ed (`SELECT command denied ... for table 'email_templates'`) until grants were restored manually. Two gaps made it invisible: no static or live verification of grant convergence, and post-deploy checks probing only `/api/admin/users` (which still worked).

Verification environment facts: CI runs backend tests via `pagepocket/Makefile` `make test`, which invokes `tests/test_compose_contract.py` **by explicit path** (per-service suites + that one file — a new file in `pagepocket/tests/` is NOT auto-collected). Shellcheck is not installed, so bash validation must be `bash -n` via subprocess. admin-service (`pagepocket/services/admin-service/main.py`, :8091, auth via nginx-injected `X-Admin-Token`) has no exception handling around DB queries: any unhandled exception surfaces as Starlette's bare plain-text `Internal Server Error`. The dashboard (`scripts/prod/admin-page/app.js`) builds error messages in `parseJsonResponse` (prefers `body.detail`, else raw body text) and renders `err.message` in `errorContent`. Its test convention is exported builder functions unit-tested in Node via the out-of-repo harness (`admin-page/README.md`: `mock_server.py` + `test.mjs`), not a CI suite.

## Goals / Non-Goals

**Goals:**

- One canonical definition of the `pagepocket_admin` privilege set, in one file, in a parameterized form all three scripts can use — so the mail-feature divergence is structurally impossible to re-create silently.
- Drift detection at both layers: static (CI, before merge) and live (host, after any grant-script run or deploy).
- Breakage that does occur is self-diagnosing: the API and the dashboard name the missing grant and the fix, instead of a bare 500.
- Runbook rules that bind future feature work to updating the canonical set in the same change.

**Non-Goals:**

- Changing the privilege set itself (the 9 grants stay exactly as converged today).
- Covering the five service users (`pagepocket_<svc>`) in the shared lib — their grants are single-script concerns and stay in `rotate-db-users.sh`.
- Automating grant application, deploy-time grant enforcement, or a MySQL-side assurance mechanism (no triggers/proxies).
- Any change to the monolith (`server/`), protos, or DB migrations.
- Introducing shellcheck or a JS test framework into CI.

## Decisions

**D1 — Canonical grant representation: two arrays + one SQL emitter, in `scripts/prod/lib-admin-grants.sh`.**

The lib defines (and exports) the canonical set in the cleanest form that maps 1:1 onto SQL grant syntax without any quoted-star hazard:

- `ADMIN_GRANT_USER="pagepocket_admin"`, `ADMIN_GRANT_HOST="%"` — who the set is for.
- `ADMIN_SCHEMA_GRANTS=("mail_db:SELECT,INSERT,UPDATE")` — schema-level grants, emitted as `` GRANT <privs> ON `<schema>`.* `` (the `*` is never backtick-quoted; this is the exact bug shape the split prevented).
- `ADMIN_TABLE_GRANTS=(...)` — the 8 table pairs, same `"schema.table:PRIVS"` parameterization the scripts already use:
  `auth_db.users:SELECT`, `auth_db.refresh_tokens:SELECT`, `archive_db.pages:SELECT`, `archive_db.user_quotas:SELECT`, `archive_db.quota_reservations:SELECT`, `auth_db.migration_tokens:SELECT,INSERT,UPDATE`, `auth_db.pro_grant_tokens:SELECT,INSERT,UPDATE`, `mail_db.email_templates:DELETE`.

`DELETE` on `email_templates` is a plain table pair — no special case needed, which also removes create-mail-db.sh's overlapping `SELECT,INSERT,UPDATE,DELETE` parameterization (the schema-level grant covers the first three; re-granting them per-table is harmless but is exactly the kind of redundancy that lets lists drift apart in reviews).

The lib also provides `admin_grant_lines()` (and a `admin_grants_summary()` used by plan/summary output), the ONE implementation of the quoting rule: schema entries emit `` ON `schema`.* ``, table entries emit `` ON `schema`.`table` ``. Scripts keep their CREATE USER / ALTER USER / REVOKE / FLUSH / probe flow and logging — they source the lib and replace their own `pagepocket_admin` lists with `admin_grant_lines`. That is the smallest refactor that removes the divergence: the invariant (which grants) and the emit rule (how they are spelled) both live in one file.

Lib constraints: MUST be sourceable with `set -u` under bash 4+ (every array/default defined), MUST have no side effects (nothing executed at source time — only assignments and function definitions), and its header documents the workflow: "add a privilege for a new DB table HERE, in the same change as the feature; the REVOKE-first scripts converge to it on their next run".

Alternatives considered: (a) a single `ADMIN_GRANT_TABLES` array with a `"mail_db.*:..."` entry — needs a special case in every consumer, i.e. three chances to re-introduce the quoted-star bug; (b) three raw SQL strings per script — unparseable by the static test and drift-prone in formatting; (c) a Python/JSON source of truth parsed by bash — adds a runtime dependency to ops scripts for no gain over two bash arrays. (b)–style decision recorded: keep rotate's service-user grants inline; ONLY the `pagepocket_admin` set is shared.

**D2 — CI static drift test: `pagepocket/tests/test_admin_grant_scripts.py`, wired into `make test` by explicit path.**

The test mirrors `test_compose_contract.py`'s invocation style and is added to the `make test` compose-contract line (`pytest tests/test_compose_contract.py tests/test_admin_grant_scripts.py -q`), because nothing else collects `pagepocket/tests/`. It asserts, without any regex parsing of grant lists:

1. **Canonical set pinned.** The expected 9-grant set is written out in the test (with a comment pointing at the runbook rule). The lib is sourced in a subprocess (`bash -c 'source .../lib-admin-grants.sh; printf "%s\n" "${ADMIN_SCHEMA_GRANTS[@]}" "${ADMIN_TABLE_GRANTS[@]}"'`) and the dumped arrays must equal the pinned set. Sourcing the real lib (instead of parsing it) means the test exercises the same code path production uses.
2. **The three scripts use the lib.** Each sources `lib-admin-grants.sh` and no longer declares its own `pagepocket_admin` grant arrays (`GRANT_TABLES=(` / `MAIL_TABLE_GRANTS=(` / `MAIL_SCHEMA_GRANT=` / inline `GRANT ... TO 'pagepocket_admin'` SQL must not appear outside the lib and the allowlisted emit path).
3. **Divergence sweep.** Every `scripts/prod/*.sh` (recursively) is grepped for pagepocket_admin re-grant statements — matching both the literal `'pagepocket_admin'` and the variable forms the scripts actually use (`'${ADMIN_USER}'`, `'${ADMIN_GRANT_USER}'`), without false-positiving rotate's service-user `TO '${user}'` grants; only the allowlist (the three scripts + the lib) may contain them. A new script that re-grants the admin user with its own list fails CI.
4. **Side-effect-free source.** `bash -u -c 'source scripts/prod/lib-admin-grants.sh'` exits 0 in a subprocess with no docker/mysql on PATH.
5. **Syntax gate.** `bash -n` on each of the three scripts and the lib via subprocess (shellcheck is not installed; this is the pragmatic CI-level guard).

Alternatives considered: pure grep-based comparison of list contents — brittle against formatting/order and blind to the emit rule; a CI job separate from `make test` — rejected, the existing backend test job already runs it and `make test` is the documented local gate too.

**D3 — Live drift verifier: `scripts/prod/verify-admin-grants.sh` (read-only).**

Same access pattern as `create-admin-db-user.sh`'s evidence step: root credentials from `pagepocket/.env` (`MYSQL_ROOT_PASSWORD`), `docker exec` into the running mysql container (`PP_MYSQL_CONTAINER` override), credentials via a short-lived 0600 defaults file — never argv. It runs `SHOW GRANTS FOR 'pagepocket_admin'@'%'` once, normalizes the output into the lib's `"schema:PRIVS"` / `"schema.table:PRIVS"` comparison form (defensive parsing: skip/mask any `IDENTIFIED BY` line so a password hash is never printed; treat unknown statement shapes as unparseable → fail loudly, never silently pass), diffs against the set from the sourced lib, and prints a missing/extra table. The `GRANT USAGE ON *.* TO ...` line MySQL always emits is the no-privilege baseline and is ignored (neither extra nor unparseable); any other global (`*.*`) privilege is extra. Comparison is per privilege per object (MySQL prints `SELECT, INSERT, UPDATE` with spaces and in its own order), so a redundant table-level `SELECT,INSERT,UPDATE` on `mail_db.email_templates` left by a pre-refactor create-mail-db.sh run is reported as extra. Exit non-zero on any drift; exit non-zero with a clear message when the user does not exist. It performs no writes and is safe to run anytime; README documents it as a deploy-checklist step and an "after any grant-script run" check. The diff is order-insensitive (a set comparison) because MySQL's SHOW GRANTS ordering is not under our control and rotate's current inline order differs from create-admin-db-user's.

**D4 — Admin smoke script: `scripts/prod/smoke-admin.sh`.**

Reads `ADMIN_API_TOKEN` and `BASE_URL` from the host `pagepocket/.env` (BASE_URL defaults to `http://127.0.0.1:8091`, the loopback admin-service documented in §18 — direct loopback avoids the basic-auth hop; the public vhost path stays possible by overriding BASE_URL). Sends `X-Admin-Token` on every request (same header nginx injects) and asserts HTTP 200 on every admin read (GET) surface: `/api/admin/users`; the first user id from that list response feeds `/api/admin/users/{id}`, `/pages`, `/emails`; `/api/admin/mail?limit=1`; `/api/admin/mail/templates`. Prints a pass/fail table (surface, URL, status), supports `--json` (machine-readable rows + overall verdict), exits non-zero on any failure or on missing config (clear message naming the env key). Alternatives: probing through the public vhost by default — rejected for the default path (basic auth is interactive and host-specific); a Python smoke — rejected, ops scripts here are bash + curl.

**D5 — Self-diagnosing failures: one app-level exception handler in admin-service, plus a hint-aware dashboard error path.**

In `create_app()`, register a handler for `Exception` that inspects the exception chain for MySQL permission errors: pymysql errnos **1142** (`ER_TABLEACCESS_DENIED_ERROR` — the `... command denied ... for table ...` error seen in the incident) plus its siblings **1143** (`ER_COLUMNACCESS_DENIED_ERROR`) and **1044** (`ER_DBACCESS_DENIED_ERROR`) — pymysql maps all three to `pymysql.err.OperationalError`; NOT 1141, which is `ER_NONEXISTING_GRANT` (a GRANT/REVOKE-statement error, never raised by a denied query) — whether raised directly or wrapped by SQLAlchemy as `OperationalError`. On a match it logs at ERROR with the stable marker `admin_grant_missing` plus the missing table and privilege parsed from the error text, and returns HTTP 500 with the JSON body `{"error":"admin_grant_missing","table":"<t>","hint":"run scripts/prod/create-admin-db-user.sh --yes on the host"}`. Any other exception keeps the previous behavior exactly (bare plain-text 500 `Internal Server Error`) — the handler special-cases permission errors only, so it cannot silently reclassify unrelated bugs.

Alternatives considered: per-route try/except — N routes of boilerplate and one missed route re-creates the blind spot (the incident's lesson is a mechanism, not vigilance); HTTP 503 — rejected, the service is up and healthy, the failure is authorization-shaped and permanent until grants converge; a middleware instead of an exception handler — rejected, Starlette's `exception_handler(Exception)` is the supported seam and the tests can drive it through the app exactly as production does. Tests (admin-service suite conventions: in-memory SQLite engine + `unittest.mock`): monkeypatch a query helper to raise a 1142 `OperationalError` → assert the ERROR log marker and the JSON body; assert a non-permission exception still produces the previous bare behavior; assert the table/privilege extraction.

Dashboard: `parseJsonResponse` in `app.js` prefers the `hint` field when the body carries `error == "admin_grant_missing"` (other bodies keep the existing `detail`-or-raw-text behavior), so the operator sees "run scripts/prod/create-admin-db-user.sh --yes on the host" instead of `Internal Server Error`. Verification follows the admin-page test convention: the message-extraction is a small exported helper asserted by a focused Node test (the out-of-repo harness `test.mjs` pattern), plus the manual check documented in `scripts/prod/admin-page/README.md` — no new JS framework in CI.

**D6 — Runbook rules in `scripts/prod/README.md`.**

Three edits: (a) a new "Admin DB grant convergence" section stating the canonical set lives in `lib-admin-grants.sh`, that a privilege for a new DB table is added to the lib **in the same change as the feature** (with the REVOKE-first consequence spelled out: any per-script list edit is a latent grant wipe), that per-script grant lists must never be edited again, and referencing the 2026-12-21 incident as rationale; (b) deploy-checklist step: after running any of the three REVOKE-converging scripts, run `verify-admin-grants.sh` then `smoke-admin.sh`; (c) the §18/§19 script-table rows and the §18 admin-user row updated to point at the lib. Placement mirrors §8b (a standalone section next to the related ops flow).

## Risks / Trade-offs

- [Lib sourcing changes script environments] → The lib defines only `ADMIN_*` names plus two functions, with `set -u`-safe defaults and zero side effects; the static test sources it in a subprocess and `bash -n` gates the scripts, and each script's dry-run mode must show the identical grant summary as today.
- [Refactor silently changes emitted SQL] → The end state is pinned three ways: the static test's pinned canonical set, the scripts' own SHOW GRANTS evidence, and task 3.3's host-side convergence proof (`create-admin-db-user.sh --yes` re-run followed by `verify-admin-grants.sh` expecting zero drift).
- [SHOW GRANTS output varies by MySQL version] → The verifier normalizes defensively and treats unparseable lines as failure (non-zero), never as success; the mysql container is pinned in compose so the format is stable in practice.
- [Exception handler masks real bugs] → It matches only permission errnos; everything else falls through to the unchanged bare 500, and tests assert both paths.
- [Smoke is GET-only, so it cannot detect loss of the write grants (INSERT/UPDATE on `migration_tokens`/`pro_grant_tokens`, `mail_db` INSERT/UPDATE, DELETE on `email_templates`)] → Those are covered by `verify-admin-grants.sh` (exact set diff), which the checklist always runs before the smoke.
- [Smoke script brittleness against route changes] → The surfaces it probes are exactly the admin routes admin-service ships; a route rename is a code change that must update the smoke script in the same change, stated in the runbook section.
- [Static test pins the grant set in two places (lib + test)] → Deliberate: the test encodes intent so even a plausible-looking lib edit without a spec change fails CI; the runbook explains that a grant addition is a change-proposal, not a one-line edit.
- [rotate-db-users.sh recreates admin-service mid-rotation] → Unchanged behavior; only the grant-list source moves. No new failure modes introduced by this change on the rotation path.

## Migration Plan

1. Land D1–D3 + D6 (lib, script refactor, static test, verifier, README) — no deploy needed; ops scripts run only when invoked on the host.
2. Land D4–D5 (smoke script, admin-service handler + dashboard hint) — the service and dashboard code ships via the normal CI-gated push to `pagepocket` (⚠ PROD approval).
3. Host validation, read-only first (⚠ PROD approval): `verify-admin-grants.sh` (expect zero drift), `smoke-admin.sh` (expect all 200), then the end-to-end convergence proof: `create-admin-db-user.sh` dry-run, `--yes` re-run, `verify-admin-grants.sh` (zero drift), `smoke-admin.sh` (all 200) — the exact sequence that broke on 2026-12-21, now provably safe.
4. Rollback: `git revert` + redeploy for the service/dashboard; the grant set is identical before and after, so no grant rollback is needed — any grant script can re-converge.

## Open Questions

- None blocking. Not decided here (user decision): whether `pagepocket/init-users.sh` should also derive its fresh-datadir admin grants from the lib (it cannot use table-level grants before tables exist) or stay documented as the one allowed exception; and whether the canonical set should be narrowed (e.g. column-level SELECT on `auth_db.users` excluding `password_hash`, which admin-service only tests for NULL, and dropping `auth_db.refresh_tokens`, which no admin-service query reads) — this change deliberately keeps the set unchanged.
- Deferred (out of scope): extending the shared-lib mechanism to the five service users' grants, and a periodic (cron/timer) grant-drift check — the runbook's "after any grant-script run" rule covers today's exposure.
