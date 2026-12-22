#!/usr/bin/env bash
#
# create-admin-db-user.sh — admin dashboard MySQL user (§18)
#
# Creates the admin page's DB user inside the pagepocket MySQL container:
#
#   pagepocket_admin  ->  the canonical 9-grant set defined ONCE in
#     scripts/prod/lib-admin-grants.sh (harden-admin-grants D1): SELECT on the
#     five read tables, SELECT,INSERT,UPDATE on the two link tables
#     (auth_db.migration_tokens, auth_db.pro_grant_tokens), schema-level
#     SELECT,INSERT,UPDATE on mail_db.* and DELETE on mail_db.email_templates.
#     This script keeps NO grant list of its own: a REVOKE-first re-run whose
#     list predated the mail feature stripped every mail_db grant on
#     2026-12-21 (all admin mail endpoints 500ed). Add new privileges to the
#     lib, never here.
#
# password: DB_PASSWORD_ADMIN in pagepocket/.env (generated + written back
# 0600 there if missing — same pattern as rotate-db-users.sh).
#
# Host pattern is '%' — it mirrors the pagepocket_<svc>@'%' service users
# (rotate-db-users.sh): reachability is bounded by the container network, not
# the grant host (the mysql port is not published in prod; §1/§7 confinement).
# NO DDL/global grants, and the ONLY DELETE is on mail_db.email_templates
# (template definitions): the admin page stays read-only on user data
# everywhere EXCEPT the two link tables (INSERT a link row + expire (UPDATE
# the expires_at of) unclaimed ones) and the mail inbox (SELECT,INSERT,UPDATE
# on mail_db.* — read/ingest/send + mark-read/status). So even a compromised
# admin-service or leaked X-Admin-Token cannot mutate user data; the widest
# damage is dead/unusable migration/pro-grant tokens + mail rows (mail
# history in mail_db.emails is never deletable — retention stays with root).
# The auth-service still OWNS both link tables (DDL + the used_at redemption
# UPDATEs stay with it — note the admin UPDATE grants cover them too, but
# redemption only ever runs inside auth-service's GoogleAuth/RedeemProGrant
# flows).
#
# What it does, in order:
#   1. read DB_PASSWORD_ADMIN from pagepocket/.env; missing = generated
#      (openssl rand -hex 24) and written back (0600, .bak-<ts>)
#   2. CREATE USER IF NOT EXISTS + ALTER USER (rotate) + REVOKE ALL (converge:
#      any stray grant from elsewhere is stripped) + the GRANT statements
#      from admin_grant_lines (lib-admin-grants.sh) + FLUSH PRIVILEGES,
#      inside the running mysql container
#      (credentials via a short-lived 0600 defaults file — never in argv,
#      never in the host process list)
#   3. evidence: SHOW GRANTS + a live least-privilege probe AS the new user
#      (SELECT succeeds on every table-level grant of the lib +
#      mail_db.emails + mail_db.email_templates; INSERT+UPDATE succeed on
#      auth_db.migration_tokens inside a ROLLED-BACK transaction — the probe
#      leaves NO rows; an UPDATE on auth_db.users is DENIED)
#   4. print a summary WITHOUT secrets, ending with the mandatory NEXT step
#      (verify-admin-grants.sh + smoke-admin.sh)
#
# Modes: [--dry-run|--yes|--print-grants]. --print-grants prints ONLY the
# admin GRANT statements the grant step sends (no CREATE/ALTER/password) and
# exits before reading .env or touching docker/mysql (CI drift test, D2).
#
# No container recreates are needed: no service runs as this user (nginx
# injects the token; admin-service reads DB_PASSWORD_ADMIN from the env).
#
# Rollback: pagepocket/.env.bak-<ts> holds the pre-run env; the grants vanish
# with the user — DROP USER 'pagepocket_admin'@'%'; removes everything at once.
#
# Idempotent: re-running re-grants the same privilege set and REVOKEs anything
# else, converging to least privilege. Safe by default: without --yes it
# prints the plan (dry-run) and changes NOTHING.
#
# NEVER run against prod without the coordinator's explicit go-ahead
# (no service restarts here, but it writes grants in the live DB).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

PP_ENV="$REPO_ROOT/pagepocket/.env"
PP_CONTAINER="${PP_MYSQL_CONTAINER:-pagepocket-mysql-1}"
TS="$(date +%Y%m%d_%H%M%S)"

# shellcheck source=lib-admin-grants.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib-admin-grants.sh"

ADMIN_USER="$ADMIN_GRANT_USER"
ADMIN_KEY="DB_PASSWORD_ADMIN"
# The admin GRANT SQL comes ONLY from the lib (canonical set, D1). The
# --print-grants path and the grant step both use this one variable.
ADMIN_GRANT_SQL="$(admin_grant_lines)"

MODE="dry-run"
case "${1:-}" in
  "" | --dry-run) MODE="dry-run" ;;
  --yes) MODE="yes" ;;
  --print-grants) MODE="print-grants" ;;
  *) echo "usage: $0 [--dry-run|--yes|--print-grants]" >&2; exit 64 ;;
esac

# --print-grants: side-effect free — before any .env read, docker or mysql.
if [ "$MODE" = "print-grants" ]; then
  printf '%s\n' "$ADMIN_GRANT_SQL"
  exit 0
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

# Root credential for the GRANT connection itself.
ROOT_PW="$(env_var "$PP_ENV" MYSQL_ROOT_PASSWORD)"; ROOT_PW="${ROOT_PW:-pagepocket}"

# sql_quote VALUE — single SQL literal (doubles embedded quotes).
sql_quote() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/''/g")"; }

# Execute SQL inside the mysql container as root; credentials via a short-lived
# 0600 defaults file created INSIDE the container (never in argv, never in the
# host process list). SQL arrives on stdin. Same pattern as rotate-db-users.sh.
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
    cnf="/tmp/.admin-ro.$$.cnf"
    umask 077
    printf "[client]\nuser='"$ADMIN_USER"'\npassword=%s\n" "$ADMIN_PW" > "$cnf"
    mysql --defaults-extra-file="$cnf"
    rc=$?
    rm -f "$cnf"
    exit $rc
  ' admin-sh <<< "$1"
}

# --- plan -------------------------------------------------------------------

log "admin DB user plan (${MODE}):"
log "  container: $PP_CONTAINER"
log "  env file : $PP_ENV"
pw="$(env_var "$PP_ENV" "$ADMIN_KEY")"
if [ -z "$pw" ]; then
  log "  password : GENERATE + write $ADMIN_KEY to pagepocket/.env"
else
  log "  password : reuse existing $ADMIN_KEY ($(mask "$pw"))"
fi
log "  user     : ${ADMIN_USER}@'%', grants (lib-admin-grants.sh): $(admin_grants_summary)"
log "  converge : REVOKE ALL PRIVILEGES, GRANT OPTION before the grants"
log "  evidence : SHOW GRANTS + SELECT-ok (every table-level grant above +"
log "             mail_db.emails + mail_db.email_templates),"
log "             INSERT/UPDATE-ok on migration_tokens + pro_grant_tokens"
log "             (rolled back — no probe rows left), UPDATE-denied on"
log "             auth_db.users, AS the new user"
log "  restarts : NONE (no service runs as this user)"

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

# --- 2. CREATE/REVOKE/GRANT inside the container -------------------------------
log "provisioning ${ADMIN_USER} (read-only + link/mail writes) ..."
# REVOKE first so a re-run (or a stray manual grant) CONVERGES to the grants
# below; on a fresh user it is a no-op. REVOKE ALL PRIVILEGES, GRANT OPTION
# strips every level (global/schema/table) in one statement.
grants_sql="CREATE USER IF NOT EXISTS '${ADMIN_USER}'@'%' IDENTIFIED BY $(sql_quote "$ADMIN_PW");
ALTER USER '${ADMIN_USER}'@'%' IDENTIFIED BY $(sql_quote "$ADMIN_PW");
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '${ADMIN_USER}'@'%';
${ADMIN_GRANT_SQL}
FLUSH PRIVILEGES;"
if ! sql_exec "$grants_sql"; then
  log "ERROR: grant pass FAILED for ${ADMIN_USER} — see mysql output above"
  log "  rollback: cp ${PP_ENV}.bak-${TS} $PP_ENV; fix the mysql error; re-run."
  exit 1
fi

# Evidence (SHOW GRANTS contains no passwords).
grants="$(sql_exec "SHOW GRANTS FOR '${ADMIN_USER}'@'%';" || true)"
log "grants for ${ADMIN_USER}:"
printf '%s\n' "$grants" | sed 's/^/    /'

# --- 3. least-privilege probe AS the new user ----------------------------------
log "probing AS ${ADMIN_USER} (SELECT must succeed on every granted table,"
log "  incl. mail_db.emails + mail_db.email_templates, INSERT+UPDATE must"
log "  succeed on migration_tokens + pro_grant_tokens, UPDATE on users"
log "  denied) ..."
fail=0
# Table list from the lib. email_templates carries table-level DELETE only;
# SELECT on it comes from the schema-level mail_db grant (probed below too).
while IFS= read -r tbl; do
  [ -n "$tbl" ] || continue
  if ! admin_exec "SELECT COUNT(*) FROM \`${tbl%%.*}\`.\`${tbl#*.}\`;" >/dev/null; then
    log "ERROR: SELECT on $tbl failed — grants or ${ADMIN_KEY} are wrong"
    fail=1
  fi
done < <(admin_grant_tables)
# mail_db SELECT probes (§19): BOTH mail tables read via the schema-level
# mail_db.* grant of the lib — the email_templates read is the one whose denial 500ed
# the admin mail endpoints after the 2026-12-21 re-run stripped the mail
# grants. (DELETE on email_templates is covered by the SHOW GRANTS evidence
# above; create-mail-db.sh already probes it rolled-back.)
for tbl in "mail_db.emails" "mail_db.email_templates"; do
  if ! admin_exec "SELECT COUNT(*) FROM \`${tbl%%.*}\`.\`${tbl#*.}\`;" >/dev/null; then
    log "ERROR: SELECT on $tbl failed — grants or ${ADMIN_KEY} are wrong"
    fail=1
  fi
done
# Write probe on the TWO granted tables, inside a ROLLED-BACK transaction so
# the probe leaves NO rows behind (the sentinel token_hash values can never
# collide: they are rolled back even on success). Exercises both granted
# privileges per table: INSERT a link row + UPDATE (expire) it — the exact
# writes admin-service does.
# user_id picks a real account to satisfy the FK to auth_db.users (probe fails
# loudly on an empty users table — a greenfield DB has nobody to migrate).
# token_hash is VARCHAR(64) and prod runs STRICT_TRANS_TABLES — the pro-table
# sentinel appends '1' for a distinct value, so it LEFT()-truncates the 64-char
# base to 63 first; a 65-char literal would abort the probe with ER_DATA_TOO_LONG
# (misread as a grants failure). Keep every sentinel ≤ 64 chars.
PROBE_HASH="$(printf '0%.0s' {1..64})"
if ! admin_exec "START TRANSACTION;
SET @probe_uid = (SELECT u.id FROM auth_db.users u LIMIT 1);
INSERT INTO auth_db.migration_tokens (id, user_id, token_hash, expires_at, used_at, created_at)
  VALUES ('00000000-0000-0000-0000-000000000000', @probe_uid, '${PROBE_HASH}', UTC_TIMESTAMP(), NULL, UTC_TIMESTAMP());
UPDATE auth_db.migration_tokens SET expires_at = UTC_TIMESTAMP() WHERE token_hash = '${PROBE_HASH}' AND used_at IS NULL;
INSERT INTO auth_db.pro_grant_tokens (id, user_id, token_hash, expires_at, used_at, created_at)
  VALUES ('00000000-0000-0000-0000-000000000001', @probe_uid, CONCAT(LEFT('${PROBE_HASH}',63),'1'), UTC_TIMESTAMP(), NULL, UTC_TIMESTAMP());
UPDATE auth_db.pro_grant_tokens SET expires_at = UTC_TIMESTAMP() WHERE token_hash = CONCAT(LEFT('${PROBE_HASH}',63),'1') AND used_at IS NULL;
ROLLBACK;" >/dev/null 2>&1; then
  log "ERROR: INSERT/UPDATE on auth_db.migration_tokens/auth_db.pro_grant_tokens failed — grants or ${ADMIN_KEY} are wrong"
  fail=1
else
  log "INSERT+UPDATE on auth_db.migration_tokens + auth_db.pro_grant_tokens OK (probe transaction rolled back)"
fi
# Denied-write probe: UPDATE a row to itself. With the least-privilege grants
# this fails at the privilege check on the READ tables (nothing touched); if
# grants were ever too broad it would still be a semantic no-op (every row
# written back unchanged).
if admin_exec "UPDATE auth_db.users SET email = email;" >/dev/null 2>&1; then
  log "ERROR: UPDATE on auth_db.users SUCCEEDED — ${ADMIN_USER} is NOT read-only on user data, investigate immediately"
  fail=1
else
  log "UPDATE denied as expected — ${ADMIN_USER} cannot mutate user data"
fi
if [ "${fail:-0}" -ne 0 ]; then
  log "RESULT  : FAILED (see ERROR lines)"
  log "  rollback: DROP USER '${ADMIN_USER}'@'%'; removes the user AND its grants; fix env/grants; re-run."
  exit 1
fi

# --- 4. summary (no secrets) ----------------------------------------------------
log "==================== admin db user summary ===================="
log "  user    : ${ADMIN_USER}@'%'"
log "  grants  : $(admin_grants_summary)"
log "  env     : $PP_ENV ($ADMIN_KEY; backup: ${PP_ENV}.bak-${TS}, 0600)"
log "  secrets : NOT printed — read the env file if you must (0600)"
log "  evidence: SHOW GRANTS + SELECT-ok (incl. mail_db) /"
log "            migration_tokens+pro_grant_tokens INSERT+UPDATE-ok /"
log "            users-UPDATE-denied probe output above"
log "RESULT  : OK"
log "next    : admin-service reads DB_PASSWORD_ADMIN from pagepocket/.env; the token path is ADMIN_API_TOKEN (setup-admin-page.sh)."
log "$(admin_grants_next_step)"
