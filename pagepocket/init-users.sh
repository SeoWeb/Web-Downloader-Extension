#!/bin/bash
# init-users.sh — per-service least-privilege MySQL users (D12/2.16).
#
# Mounted into the mysql container as /docker-entrypoint-initdb.d/20-init-
# users.sh (see docker-compose.yml). Runs ONLY on a FRESH datadir, right
# after init.sql has created the five schemas. Creates:
#
#   pagepocket_auth    -> auth_db        (password: $DB_PASSWORD_AUTH)
#   pagepocket_archive -> archive_db     (password: $DB_PASSWORD_ARCHIVE)
#   pagepocket_library -> library_db     (password: $DB_PASSWORD_LIBRARY)
#   pagepocket_search  -> search_db      (password: $DB_PASSWORD_SEARCH)
#   pagepocket_share   -> share_db       (password: $DB_PASSWORD_SHARE)
#
# each with ALL PRIVILEGES on its own schema and NOTHING else (no global
# grants, no cross-schema access — the boundary is enforced by grants, not
# convention). Plus the read-only admin dashboard user (admin-service):
#
#   pagepocket_admin   -> SELECT on auth_db.users, auth_db.refresh_tokens,
#                         archive_db.pages, archive_db.user_quotas ONLY
#                         (password: $DB_PASSWORD_ADMIN) — it owns no
#                         schema and gets no ALL grant anywhere. NB: on a
#                         FRESH datadir the grants are schema-level SELECT
#                         on auth_db/archive_db because the tables do not
#                         exist yet (see create_admin_user below); the
#                         exact four-table convergence happens on live
#                         hosts via scripts/prod/create-admin-db-user.sh
#                         or rotate-db-users.sh.
#
# The compose env gives the DB_PASSWORD_* vars dev defaults (pp-*-dev);
# prod sets real values in pagepocket/.env, so the users are created with
# exactly the credentials the services' DB_URLs use.
#
# Existing datadir (prod): this script never runs there — use
# scripts/prod/rotate-db-users.sh to CREATE/rotate these users live.

set -euo pipefail

# The mysql client is on PATH in the entrypoint context; MYSQL_PWD avoids
# putting the password in argv. During init the temp server only accepts
# local root connections.
: "${MYSQL_ROOT_PASSWORD:?MYSQL_ROOT_PASSWORD must be set}"

# sql_quote VALUE — single SQL literal (doubles embedded single quotes).
sql_quote() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/''/g")"; }

run_sql() { # run_sql SQL...
  MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot "$@"
}

# create_service_user USER SCHEMA PASSWORD_ENV_VALUE
create_service_user() {
  local user="$1" schema="$2" pw="$3"
  run_sql <<SQL
CREATE USER IF NOT EXISTS '${user}'@'%' IDENTIFIED BY $(sql_quote "$pw");
ALTER USER '${user}'@'%' IDENTIFIED BY $(sql_quote "$pw");
GRANT ALL PRIVILEGES ON \`${schema}\`.* TO '${user}'@'%';
FLUSH PRIVILEGES;
SQL
  echo "init-users: provisioned ${user} -> ${schema}.*"
}

create_service_user pagepocket_auth    auth_db    "${DB_PASSWORD_AUTH:-pp-auth-dev}"
create_service_user pagepocket_archive archive_db "${DB_PASSWORD_ARCHIVE:-pp-archive-dev}"
create_service_user pagepocket_library library_db "${DB_PASSWORD_LIBRARY:-pp-library-dev}"
create_service_user pagepocket_search  search_db  "${DB_PASSWORD_SEARCH:-pp-search-dev}"
create_service_user pagepocket_share   share_db   "${DB_PASSWORD_SHARE:-pp-share-dev}"

# create_admin_user PASSWORD_ENV_VALUE — pagepocket_admin is NOT a schema
# owner: the admin dashboard only READS four tables across two schemas, so
# it gets SELECT-only grants and nothing else.
#
# WHY SCHEMA-level SELECT here (deviates from the exact four-table grants
# rotate-db-users.sh §2b / create-admin-db-user.sh converge to on live
# hosts): this script runs in docker-entrypoint-initdb.d on a FRESH datadir
# where NO tables exist yet (init.sql creates schemas only; alembic/
# create_all make tables later, after the services boot) — and MySQL
# rejects table-level grants on missing tables with ERROR 1146, which
# would abort the whole mysql init. auth_db/archive_db contain exactly the
# four contract tables (+ alembic_version), so the effective read scope is
# the same, and SELECT-only means zero write capability anywhere.
create_admin_user() {
  local pw="$1"
  run_sql <<SQL
CREATE USER IF NOT EXISTS 'pagepocket_admin'@'%' IDENTIFIED BY $(sql_quote "$pw");
ALTER USER 'pagepocket_admin'@'%' IDENTIFIED BY $(sql_quote "$pw");
GRANT SELECT ON \`auth_db\`.* TO 'pagepocket_admin'@'%';
GRANT SELECT ON \`archive_db\`.* TO 'pagepocket_admin'@'%';
FLUSH PRIVILEGES;
SQL
  echo "init-users: provisioned pagepocket_admin -> SELECT on auth_db.*, archive_db.* (fresh datadir: no tables exist yet; the exact four-table grants are converged by scripts/prod/create-admin-db-user.sh / rotate-db-users.sh)"
}

create_admin_user "${DB_PASSWORD_ADMIN:-pp-admin-dev}"

echo "init-users: per-service least-privilege users ready"
