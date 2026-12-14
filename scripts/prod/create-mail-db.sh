#!/usr/bin/env bash
#
# create-mail-db.sh — admin mail inbox database (§19)
#
# Creates the mail inbox schema inside the pagepocket MySQL container and
# converges the admin dashboard user's grants onto it:
#
#   mail_db.emails  — every inbound/outbound admin mail row:
#                     direction ('in'/'out'), from/to/subject, text/html
#                     bodies, attachment METADATA (JSON — names+sizes only,
#                     contents never stored), status/error, the provider
#                     message id (UNIQUE — inbound dedupe key), read_at,
#                     plus the template-send columns user_id/template_id/
#                     template_name (WHICH user got WHICH template — the
#                     per-user send history lives in the dashboard user
#                     page, not here).
#
#   mail_db.email_templates — reusable outbound mail templates: name,
#                     subject_template, body_template (MEDIUMTEXT with
#                     {{placeholder}} variables; unknown placeholders
#                     render as-is). Seeded ONCE with the "Google login
#                     switch" template via INSERT IGNORE + a FIXED id:
#                     idempotent — re-runs NEVER overwrite owner edits.
#
#   pagepocket_admin@'%' — SELECT,INSERT,UPDATE on mail_db.* (schema-level).
#     This is the SAME user §18 provisioned (DB_PASSWORD_ADMIN); it keeps
#     its §18/§18a grants on auth_db/archive_db — this script REVOKEs ALL
#     first and re-grants the COMPLETE set (see GRANT_TABLES below), exactly
#     like create-admin-db-user.sh / rotate-db-users.sh converge it. NO
#     DELETE/DDL/global grants: admin-service may read mail, insert rows
#     (inbound ingest / outbound send) and UPDATE them (mark read, set
#     status/provider id — the dedupe path is INSERT..ON DUPLICATE KEY
#     UPDATE, which is why UPDATE is granted). Mail retention is not the
#     dashboard's business: no DELETE anywhere, schema changes stay with
#     root/the init scripts (this script owns the CREATE TABLE IF NOT
#     EXISTS only).
#
# password: DB_PASSWORD_ADMIN in pagepocket/.env (generated + written back
# 0600 there if missing — same pattern as create-admin-db-user.sh; EXISTING
# values are reused, never rotated — admin-service and the §18 nginx vhost
# pin to it).
#
# charset/collation: mail_db is created with the same utf8mb4 +
# utf8mb4_unicode_ci the other schemas get (pagepocket/init.sql).
#
# What it does, in order:
#   1. read DB_PASSWORD_ADMIN from pagepocket/.env; missing = generated
#      (openssl rand -hex 24) and written back (0600, .bak-<ts>)
#   2. CREATE DATABASE IF NOT EXISTS mail_db (utf8mb4) + CREATE TABLE IF
#      NOT EXISTS mail_db.emails + mail_db.email_templates (coordinator-
#      fixed schemas, below) + the INSERT IGNORE seed template ("Google
#      login switch", fixed id — idempotent, owner-edit-safe), then
#      CREATE USER IF NOT EXISTS + ALTER USER (rotate) + REVOKE ALL
#      PRIVILEGES, GRANT OPTION (converge: strip strays at every level)
#      + the FULL grant set + FLUSH PRIVILEGES, inside the running mysql
#      container (credentials via a short-lived 0600 defaults file — never
#      in argv, never in the host process list)
#   3. evidence: SHOW GRANTS + a live probe AS pagepocket_admin (SELECT ok
#      on mail_db.emails + mail_db.email_templates; INSERT + UPDATE +
#      SELECT inside a ROLLED-BACK
#      transaction — the probe leaves NO rows; a final COUNT proves 0 rows
#      remained; DELETE is DENIED — least-privilege proof)
#   4. print a summary WITHOUT secrets
#
# No container recreates are needed: no service config changes (admin-service
# reads DB_PASSWORD_ADMIN from the env it already has — §18).
#
# Rollback: pagepocket/.env.bak-<ts> holds the pre-run env; the schema
# survives `DROP DATABASE mail_db;` (data loss!) and the mail grants vanish
# with `REVOKE SELECT, INSERT, UPDATE ON mail_db.* FROM
# 'pagepocket_admin'@'%';` — the §18 grants are re-established by any
# create-admin-db-user.sh / rotate-db-users.sh run.
#
# Idempotent: re-running re-creates nothing (IF NOT EXISTS everywhere) and
# REVOKEs anything else, converging to least privilege. Safe by default:
# without --yes it prints the plan (dry-run) and changes NOTHING.
#
# NEVER run against prod without the coordinator's explicit go-ahead
# (no service restarts here, but it writes DDL + grants in the live DB).
#
# SYNC WARNING: the §18 grant list below must stay identical to
# create-admin-db-user.sh / rotate-db-users.sh (they converge the SAME
# user; whoever runs last defines the final state).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

PP_ENV="$REPO_ROOT/pagepocket/.env"
PP_CONTAINER="${PP_MYSQL_CONTAINER:-pagepocket-mysql-1}"
TS="$(date +%Y%m%d_%H%M%S)"

ADMIN_USER="pagepocket_admin"
ADMIN_KEY="DB_PASSWORD_ADMIN"
MAIL_DB="mail_db"

# schema-level grant on the mail inbox (the ONLY mail_db grant; no DELETE/
# DROP/ALTER — rationale in the header). "SELECT,INSERT,UPDATE ON mail_db.*"
MAIL_SCHEMA_GRANT="SELECT,INSERT,UPDATE"

# §18/§18a table grants RE-ESTABLISHED on every run (this script regrants
# the complete pagepocket_admin set after the REVOKE — kept in one place,
# identical to create-admin-db-user.sh):
GRANT_TABLES=(
  "auth_db.users:SELECT"
  "auth_db.refresh_tokens:SELECT"
  "archive_db.pages:SELECT"
  "archive_db.user_quotas:SELECT"
  "auth_db.migration_tokens:SELECT,INSERT,UPDATE"
)
# human-readable grant summary for the plan/summary output
grants_summary() {
  local out="SELECT,INSERT,UPDATE on ${MAIL_DB}.*"
  local e t p
  for e in "${GRANT_TABLES[@]}"; do
    t="${e%%:*}"; p="${e#*:}"
    out+="${out:+; }${p} on ${t}"
  done
  printf '%s' "$out"
}

# coordinator-fixed schema (§19) — do not change here and in admin-service
# independently:
EMAILS_DDL="CREATE TABLE IF NOT EXISTS \`mail_db\`.\`emails\` (
  id CHAR(36) PRIMARY KEY,
  direction VARCHAR(4) NOT NULL,
  from_addr VARCHAR(320) NOT NULL,
  to_addr VARCHAR(320) NOT NULL,
  subject VARCHAR(998),
  text_body MEDIUMTEXT NULL,
  html_body MEDIUMTEXT NULL,
  attachments JSON NULL,
  status VARCHAR(20) NULL,
  error TEXT NULL,
  provider_message_id VARCHAR(255) NULL,
  user_id CHAR(36) NULL,
  template_id CHAR(36) NULL,
  template_name VARCHAR(255) NULL,
  read_at DATETIME NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_provider_message_id (provider_message_id),
  KEY idx_user (user_id),
  KEY idx_template (template_id),
  KEY idx_created (created_at),
  KEY idx_from (from_addr)
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"

# Reusable outbound templates (same ENGINE/charset convention as emails;
# do not change here and in admin-service independently).
TEMPLATES_DDL="CREATE TABLE IF NOT EXISTS \`mail_db\`.\`email_templates\` (
  id CHAR(36) PRIMARY KEY,
  name VARCHAR(255) NOT NULL,
  subject_template VARCHAR(998) NOT NULL,
  body_template MEDIUMTEXT NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"

MODE="dry-run"
[ "${1:-}" = "--yes" ] && MODE="yes"
[ "${1:-}" = "--dry-run" ] && MODE="dry-run"
if [ "${1:-}" != "" ] && [ "$MODE" = "dry-run" ] && [ "${1:-}" != "--dry-run" ]; then
  echo "usage: $0 [--dry-run|--yes]" >&2; exit 64
fi

log() { printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"; }
mask() { # mask VALUE — show only its length, never the value
  printf '<%d chars>' "${#1}"
}

env_var() {
  local file="$1" key="$2" line=""
  [ -f "$file" ] && line="$(grep -E "^${key}=" "$file" | head -1 | cut -d= -f2- | tr -d '"'"'"'')"
  printf '%s' "$line"
}

# Update-or-append KEY=VALUE in an env file (creates the file 0600 if absent).
set_env_var() { # set_env_var FILE KEY VALUE
  local file="$1" key="$2" value="$3"
  [ -f "$file" ] || { install -m 600 /dev/null "$file"; }
  if grep -qE "^${key}=" "$file"; then
    sed -i "s|^${key}=.*|${key}=${value}|" "$file"
  else
    printf '%s=%s\n' "$key" "$value" >> "$file"
  fi
  chmod 600 "$file"
}

# Root credential for the DDL/GRANT connection itself.
ROOT_PW="$(env_var "$PP_ENV" MYSQL_ROOT_PASSWORD)"; ROOT_PW="${ROOT_PW:-pagepocket}"

# sql_quote VALUE — single SQL literal (doubles embedded quotes).
sql_quote() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/''/g")"; }

# Seed template body — single-quoted heredoc so nothing expands (the
# {{placeholders}} must reach SQL verbatim). Plain hyphens instead of
# em/en-dashes DELIBERATELY (email-client safety). Multi-line literal is
# passed through sql_quote like every other statement's literals.
SEED_TEMPLATE_BODY="$(cat <<'PP_SEED_BODY'
Hi {{name}},

PagePocket now signs in with Google only. Open your personal link below and choose "Continue with Google" - your account and all your saved pages stay exactly as they are. If your Google email is different from your current one, your account will simply switch to the Google email.

{{migration_link}}

The link works once and expires on {{migration_expires_at}}.

Any questions? Just reply to this email.

- The PagePocket team
PP_SEED_BODY
)"
# INSERT IGNORE + FIXED id: a re-run (or any later create-mail-db.sh run)
# can never overwrite edits an owner made to the template in the dashboard
# — idempotent seeding, owner-edit-safe.
SEED_TEMPLATE_SQL="INSERT IGNORE INTO \`mail_db\`.\`email_templates\`
  (id, name, subject_template, body_template)
  VALUES ('00000000-0000-4000-8000-000000000001',
          'Google login switch',
          'Switch PagePocket to Google sign-in',
          $(sql_quote "$SEED_TEMPLATE_BODY"));"

# Execute SQL inside the mysql container as root; credentials via a short-lived
# 0600 defaults file created INSIDE the container (never in argv, never in the
# host process list). SQL arrives on stdin. Same pattern as
# create-admin-db-user.sh / rotate-db-users.sh.
sql_exec() { # sql_exec SQL_TEXT
  docker exec -i -e ROT_PW="$ROOT_PW" "$PP_CONTAINER" sh -c '
    cnf="/tmp/.dbadmin.$$.cnf"
    umask 077
    printf "[client]\nuser=root\npassword=%s\n" "$ROT_PW" > "$cnf"
    mysql --defaults-extra-file="$cnf"
    rc=$?
    rm -f "$cnf"
    exit $rc
  ' sql-sh <<< "$1"
}

# Execute SQL AS pagepocket_admin (the least-privilege proof in step 3).
admin_exec() { # admin_exec SQL_TEXT
  docker exec -i -e ADMIN_PW="$ADMIN_PW" "$PP_CONTAINER" sh -c '
    cnf="/tmp/.admin-mail.$$.cnf"
    umask 077
    printf "[client]\nuser='"$ADMIN_USER"'\npassword=%s\n" "$ADMIN_PW" > "$cnf"
    mysql --defaults-extra-file="$cnf"
    rc=$?
    rm -f "$cnf"
    exit $rc
  ' admin-sh <<< "$1"
}

# --- plan -------------------------------------------------------------------

log "mail DB plan (${MODE}):"
log "  container: $PP_CONTAINER"
log "  env file : $PP_ENV"
pw="$(env_var "$PP_ENV" "$ADMIN_KEY")"
if [ -z "$pw" ]; then
  log "  password : GENERATE + write $ADMIN_KEY to pagepocket/.env"
else
  log "  password : reuse existing $ADMIN_KEY ($(mask "$pw"))"
fi
log "  schema   : CREATE DATABASE IF NOT EXISTS $MAIL_DB"
log "             (utf8mb4/utf8mb4_unicode_ci — same as init.sql schemas)"
log "             CREATE TABLE IF NOT EXISTS ${MAIL_DB}.emails (§19 schema:"
log "             direction/from/to/subject/text/html/attachments-JSON-"
log "             metadata/status/error/provider_message_id UNIQUE/"
log "             user_id/template_id/template_name/read_at + idx_user/"
log "             idx_template indexes)"
log "             CREATE TABLE IF NOT EXISTS ${MAIL_DB}.email_templates"
log "             (reusable outbound templates: name/subject_template/"
log "             body_template with {{placeholder}} variables)"
log "             seed: INSERT IGNORE 'Google login switch' (fixed id —"
log "             idempotent: re-runs NEVER overwrite owner edits)"
log "  grants   : ${ADMIN_USER}@'%': $(grants_summary)"
log "  converge : REVOKE ALL PRIVILEGES, GRANT OPTION, then re-grant the"
log "             COMPLETE set above (mail_db.* + the §18/§18a tables)"
log "  evidence : SHOW GRANTS + SELECT-ok on ${MAIL_DB}.emails +"
log "             ${MAIL_DB}.email_templates (seed present),"
log "             INSERT+UPDATE+SELECT-ok inside a ROLLED-BACK transaction"
log "             (no probe rows left), DELETE-denied probe AS the user"
log "  restarts : NONE (admin-service already runs as this user)"
log "  NO DELETE/DROP/DDL grants — mail retention and schema stay with root"

if [ "$MODE" != "yes" ]; then
  log "DRY-RUN — re-run with --yes to execute. Nothing was changed."
  exit 0
fi

command -v openssl >/dev/null 2>&1 || { echo "openssl not found" >&2; exit 1; }
docker inspect "$PP_CONTAINER" >/dev/null 2>&1 || { echo "ERROR: container ${PP_CONTAINER} not found" >&2; exit 1; }

# --- 1. password (generate if missing; write env, 0600, backed up) ------------
cp -p "$PP_ENV" "${PP_ENV}.bak-${TS}" 2>/dev/null || true
if [ -z "$(env_var "$PP_ENV" "$ADMIN_KEY")" ]; then
  set_env_var "$PP_ENV" "$ADMIN_KEY" "$(openssl rand -hex 24)"
  log "generated $ADMIN_KEY -> $PP_ENV"
fi
ADMIN_PW="$(env_var "$PP_ENV" "$ADMIN_KEY")"

# --- 2. schema + CREATE/REVOKE/GRANT inside the container ----------------------
log "creating schema ${MAIL_DB}.emails + ${MAIL_DB}.email_templates + seed (IF NOT EXISTS / INSERT IGNORE — idempotent) ..."
if ! sql_exec "CREATE DATABASE IF NOT EXISTS \`$MAIL_DB\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
$EMAILS_DDL
$TEMPLATES_DDL
$SEED_TEMPLATE_SQL"; then
  log "ERROR: schema pass FAILED — see mysql output above"
  log "  rollback: DROP DATABASE $MAIL_DB; (deletes mail data!) or fix the mysql error; re-run."
  exit 1
fi

log "provisioning ${ADMIN_USER} grants (mail schema writes + §18 re-grant) ..."
# REVOKE first so a re-run (or a stray manual grant) CONVERGES to the grants
# below; on a fresh user it is a no-op. REVOKE ALL PRIVILEGES, GRANT OPTION
# strips every level (global/schema/table) in one statement — which is why
# the §18/§18a table grants are re-issued right after (SYNC WARNING above).
# Quote schema and table separately (fff61e6: never the whole dotted name).
grant_lines="GRANT ${MAIL_SCHEMA_GRANT} ON \`${MAIL_DB}\`.* TO '${ADMIN_USER}'@'%';"$'\n'
for entry in "${GRANT_TABLES[@]}"; do
  tbl="${entry%%:*}"; privs="${entry#*:}"
  grant_lines+="GRANT ${privs} ON \`${tbl%%.*}\`.\`${tbl#*.}\` TO '${ADMIN_USER}'@'%';"$'\n'
done
grants_sql="CREATE USER IF NOT EXISTS '${ADMIN_USER}'@'%' IDENTIFIED BY $(sql_quote "$ADMIN_PW");
ALTER USER '${ADMIN_USER}'@'%' IDENTIFIED BY $(sql_quote "$ADMIN_PW");
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '${ADMIN_USER}'@'%';
${grant_lines}FLUSH PRIVILEGES;"
if ! sql_exec "$grants_sql"; then
  log "ERROR: grant pass FAILED for ${ADMIN_USER} — see mysql output above"
  log "  rollback: cp ${PP_ENV}.bak-${TS} $PP_ENV; re-run create-admin-db-user.sh"
  log "            (restores the §18 set), then fix the mysql error; re-run."
  exit 1
fi

# Evidence (SHOW GRANTS contains no passwords).
grants="$(sql_exec "SHOW GRANTS FOR '${ADMIN_USER}'@'%';" || true)"
log "grants for ${ADMIN_USER}:"
printf '%s\n' "$grants" | sed 's/^/    /'

# --- 3. least-privilege probe AS the user --------------------------------------
log "probing AS ${ADMIN_USER} (SELECT must succeed on ${MAIL_DB}.emails,"
log "  INSERT+UPDATE+SELECT must succeed inside a rolled-back transaction,"
log "  DELETE must be denied) ..."
fail=0

# SELECT probe (also proves the tables exist + credentials work; the
# templates SELECT doubles as the seed check — the seeded template must be
# readable AS the admin user).
if ! admin_exec "SELECT COUNT(*) FROM \`$MAIL_DB\`.\`emails\`;
SELECT COUNT(*) AS seeded_templates FROM \`$MAIL_DB\`.\`email_templates\`;" >/dev/null; then
  log "ERROR: SELECT on ${MAIL_DB}.emails / ${MAIL_DB}.email_templates failed — grants, schema, or ${ADMIN_KEY} are wrong"
  fail=1
fi

# Write probe: INSERT + UPDATE + SELECT inside a ROLLED-BACK transaction so
# the probe leaves NO rows behind (exercises exactly the granted privileges
# in the shape admin-service uses them: an ingest/send INSERT and the
# mark-read/status UPDATE). The synthetic provider_message_id can never
# collide for real (and is rolled back anyway); after ROLLBACK the COUNT
# must be 0 — zero residue proof.
if ! probe_out="$(admin_exec "START TRANSACTION;
INSERT INTO \`$MAIL_DB\`.\`emails\` (id, direction, from_addr, to_addr, subject, status, provider_message_id)
  VALUES ('00000000-0000-0000-0000-000000000000', 'in', 'probe@localhost', 'hello@pagepocket.app',
          'create-mail-db probe', 'probe', '__create-mail-db-probe__');
UPDATE \`$MAIL_DB\`.\`emails\` SET read_at = UTC_TIMESTAMP(), status = 'probe-read'
  WHERE provider_message_id = '__create-mail-db-probe__';
SELECT COUNT(*) AS probe_rows FROM \`$MAIL_DB\`.\`emails\` WHERE provider_message_id = '__create-mail-db-probe__';
ROLLBACK;
SELECT COUNT(*) AS residue FROM \`$MAIL_DB\`.\`emails\` WHERE provider_message_id = '__create-mail-db-probe__';" 2>/dev/null)"; then
  log "ERROR: INSERT/UPDATE/SELECT on ${MAIL_DB}.emails failed — grants or ${ADMIN_KEY} are wrong"
  fail=1
else
  log "INSERT+UPDATE+SELECT on ${MAIL_DB}.emails OK (probe transaction rolled back)"
  # residue = the value line following the "residue" column header in the
  # probe output (NOT grep -v: every other line — e.g. the probe_rows
  # header — would trip an inverted per-line match). Unreadable output
  # FAILS the check (fail-closed), it never silently passes.
  residue="$(printf '%s' "$probe_out" | awk '/^residue[[:space:]]*$/{getline; print; exit}')"
  if [ "${residue:-unreadable}" != "0" ]; then
    log "ERROR: probe row SURVIVED the rollback (residue=${residue:-unreadable}) — investigate ${MAIL_DB}.emails"
    fail=1
  else
    log "residue check OK — zero probe rows left in ${MAIL_DB}.emails"
  fi
fi

# Denied-write probe: with the least-privilege grants this fails at the
# privilege check (no DELETE anywhere on mail_db) and touches nothing.
if admin_exec "DELETE FROM \`$MAIL_DB\`.\`emails\` WHERE provider_message_id = '__never__';" >/dev/null 2>&1; then
  log "ERROR: DELETE on ${MAIL_DB}.emails SUCCEEDED — ${ADMIN_USER} is NOT least-privilege on mail, investigate immediately"
  fail=1
else
  log "DELETE denied as expected — ${ADMIN_USER} cannot delete mail rows"
fi

if [ "${fail:-0}" -ne 0 ]; then
  log "RESULT  : FAILED (see ERROR lines)"
  log "  rollback: REVOKE SELECT, INSERT, UPDATE ON ${MAIL_DB}.* FROM '${ADMIN_USER}'@'%';"
  log "            then re-run create-admin-db-user.sh --yes (restores the §18 set)."
  exit 1
fi

# --- 4. summary (no secrets) ----------------------------------------------------
log "==================== mail db summary ===================="
log "  schema  : $MAIL_DB.emails + $MAIL_DB.email_templates"
log "            (utf8mb4/utf8mb4_unicode_ci, §19 schemas; 'Google login"
log "            switch' seed via INSERT IGNORE — owner-edit-safe)"
log "  grants  : $(grants_summary)"
log "  env     : $PP_ENV ($ADMIN_KEY; backup: ${PP_ENV}.bak-${TS}, 0600)"
log "  secrets : NOT printed — read the env file if you must (0600)"
log "  evidence: SHOW GRANTS + SELECT-ok / INSERT+UPDATE+SELECT-ok rolled"
log "            back with zero residue / DELETE-denied probe output above"
log "RESULT  : OK"
log "next    : bash scripts/prod/setup-mail-inbox.sh --yes (mail tokens),"
log "          then the Cloudflare worker deploy per"
log "          scripts/prod/cloudflare/email-worker/README.md (§19)."
