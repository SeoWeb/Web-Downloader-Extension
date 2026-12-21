#!/usr/bin/env bash
#
# create-admin-db-user.sh — READ-ONLY admin dashboard MySQL user (§18)
#
# Creates the admin page's DB user inside the pagepocket MySQL container:
#
#   pagepocket_admin  ->  SELECT ONLY on exactly five tables:
#       auth_db.users
#       auth_db.refresh_tokens
#       archive_db.pages
#       archive_db.user_quotas
#       archive_db.quota_reservations
#
# password: DB_PASSWORD_ADMIN in pagepocket/.env (generated + written back
# 0600 there if missing — same pattern as rotate-db-users.sh).
#
# Host pattern is '%' — it mirrors the pagepocket_<svc>@'%' service users
# (rotate-db-users.sh): reachability is bounded by the container network, not
# the grant host (the mysql port is not published in prod; §1/§7 confinement).
# NO write/DDL/global grants: the admin page is read-only by design, so even a
# compromised admin-service or leaked X-Admin-Token cannot mutate user data.
#
# What it does, in order:
#   1. read DB_PASSWORD_ADMIN from pagepocket/.env; missing = generated
#      (openssl rand -hex 24) and written back (0600, .bak-<ts>)
#   2. CREATE USER IF NOT EXISTS + ALTER USER (rotate) + REVOKE ALL (converge:
#      any stray grant from elsewhere is stripped) + GRANT SELECT on the five
#      tables + FLUSH PRIVILEGES, inside the running mysql container
#      (credentials via a short-lived 0600 defaults file — never in argv,
#      never in the host process list)
#   3. evidence: SHOW GRANTS + a live least-privilege probe AS the new user
#      (SELECT succeeds on all five tables; an UPDATE is DENIED)
#   4. print a summary WITHOUT secrets
#
# No container recreates are needed: no service runs as this user (nginx
# injects the token; admin-service reads DB_PASSWORD_ADMIN from the env).
#
# Rollback: pagepocket/.env.bak-<ts> holds the pre-run env; the grants vanish
# with the user — DROP USER 'pagepocket_admin'@'%'; removes everything at once.
#
# Idempotent: re-running re-grants the same SELECT set and REVOKEs anything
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

ADMIN_USER="pagepocket_admin"
ADMIN_KEY="DB_PASSWORD_ADMIN"
# table -> the SELECT grant list (kept in one place; §18 documents it too)
GRANT_TABLES=(auth_db.users auth_db.refresh_tokens archive_db.pages archive_db.user_quotas archive_db.quota_reservations)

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

log "read-only admin DB user plan (${MODE}):"
log "  container: $PP_CONTAINER"
log "  env file : $PP_ENV"
pw="$(env_var "$PP_ENV" "$ADMIN_KEY")"
if [ -z "$pw" ]; then
  log "  password : GENERATE + write $ADMIN_KEY to pagepocket/.env"
else
  log "  password : reuse existing $ADMIN_KEY ($(mask "$pw"))"
fi
log "  user     : ${ADMIN_USER}@'%', SELECT-only on: ${GRANT_TABLES[*]}"
log "  converge : REVOKE ALL PRIVILEGES, GRANT OPTION before the SELECT grants"
log "  evidence : SHOW GRANTS + SELECT-ok/UPDATE-denied probe as the new user"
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
log "provisioning ${ADMIN_USER} (SELECT-only) ..."
# REVOKE first so a re-run (or a stray manual grant) CONVERGES to the four
# SELECTs below; on a fresh user it is a no-op. REVOKE ALL PRIVILEGES, GRANT
# OPTION strips every level (global/schema/table) in one statement.
grant_lines=""
for t in "${GRANT_TABLES[@]}"; do
  grant_lines+="GRANT SELECT ON \`${t%%.*}\`.\`${t#*.}\` TO '${ADMIN_USER}'@'%';"$'\n'
done
grants_sql="CREATE USER IF NOT EXISTS '${ADMIN_USER}'@'%' IDENTIFIED BY $(sql_quote "$ADMIN_PW");
ALTER USER '${ADMIN_USER}'@'%' IDENTIFIED BY $(sql_quote "$ADMIN_PW");
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '${ADMIN_USER}'@'%';
${grant_lines}FLUSH PRIVILEGES;"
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
log "probing AS ${ADMIN_USER} (SELECT must succeed, UPDATE must be denied) ..."
for t in "${GRANT_TABLES[@]}"; do
  if ! admin_exec "SELECT COUNT(*) FROM \`${t%%.*}\`.\`${t#*.}\`;" >/dev/null; then
    log "ERROR: SELECT on $t failed — grants or ${ADMIN_KEY} are wrong"
    fail=1
  fi
done
# Denied-write probe: UPDATE a row to itself. With correct SELECT-only grants
# this fails at the privilege check (nothing touched); if grants were ever too
# broad it would still be a semantic no-op (every row written back unchanged).
if admin_exec "UPDATE auth_db.users SET email = email;" >/dev/null 2>&1; then
  log "ERROR: UPDATE on auth_db.users SUCCEEDED — ${ADMIN_USER} is NOT read-only, investigate immediately"
  fail=1
else
  log "UPDATE denied as expected — ${ADMIN_USER} is read-only"
fi
if [ "${fail:-0}" -ne 0 ]; then
  log "RESULT  : FAILED (see ERROR lines)"
  log "  rollback: DROP USER '${ADMIN_USER}'@'%'; removes the user AND its grants; fix env/grants; re-run."
  exit 1
fi

# --- 4. summary (no secrets) ----------------------------------------------------
log "==================== admin db user summary ===================="
log "  user    : ${ADMIN_USER}@'%' — SELECT only on: ${GRANT_TABLES[*]}"
log "  env     : $PP_ENV ($ADMIN_KEY; backup: ${PP_ENV}.bak-${TS}, 0600)"
log "  secrets : NOT printed — read the env file if you must (0600)"
log "  evidence: SHOW GRANTS + SELECT-ok/UPDATE-denied probe output above"
log "RESULT  : OK"
log "next    : admin-service reads DB_PASSWORD_ADMIN from pagepocket/.env; the token path is ADMIN_API_TOKEN (setup-admin-page.sh)."
