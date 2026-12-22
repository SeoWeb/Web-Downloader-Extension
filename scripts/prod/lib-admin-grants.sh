# shellcheck shell=bash
#
# lib-admin-grants.sh — the ONE canonical privilege set of the admin
# dashboard DB user pagepocket_admin@'%' (harden-admin-grants, design D1).
#
# SOURCE this file; never execute it. It only assigns variables and defines
# functions: no docker/mysql call, no file I/O, nothing runs at source time,
# and it is safe under `set -u`.
#
# Consumers (all REVOKE-first: they REVOKE ALL and then re-grant exactly this
# set, so anything missing here is STRIPPED from the live user on their next
# run — the 2026-12-21 incident, when a re-run wiped every mail_db grant):
#   scripts/prod/create-admin-db-user.sh   (§18)
#   scripts/prod/rotate-db-users.sh        (§2b admin block)
#   scripts/prod/create-mail-db.sh         (§19)
#   scripts/prod/verify-admin-grants.sh    (read-only live drift check)
#
# THE ONE-PLACE RULE: a privilege for a new DB feature table is added HERE,
# in the SAME change as the feature, together with the pinned set in
# pagepocket/tests/test_admin_grant_scripts.py (CI fails until both agree).
# Never re-introduce a per-script grant list.
#
# Format:
#   ADMIN_SCHEMA_GRANTS  "schema:PRIVS"        -> GRANT PRIVS ON `schema`.*
#   ADMIN_TABLE_GRANTS   "schema.table:PRIVS"  -> GRANT PRIVS ON `schema`.`table`
# The schema wildcard is NEVER backtick-quoted: `mail_db`.`*` names a literal
# table called '*', not the schema.
#
# mail_db.email_templates carries table-level DELETE ONLY: the schema-level
# mail_db.* grant already supplies SELECT,INSERT,UPDATE there.

ADMIN_GRANT_USER="pagepocket_admin"
ADMIN_GRANT_HOST="%"

ADMIN_SCHEMA_GRANTS=(
  "mail_db:SELECT,INSERT,UPDATE"
)

ADMIN_TABLE_GRANTS=(
  "auth_db.users:SELECT"
  "auth_db.refresh_tokens:SELECT"
  "archive_db.pages:SELECT"
  "archive_db.user_quotas:SELECT"
  "archive_db.quota_reservations:SELECT"
  "auth_db.migration_tokens:SELECT,INSERT,UPDATE"
  "auth_db.pro_grant_tokens:SELECT,INSERT,UPDATE"
  "mail_db.email_templates:DELETE"
)

# admin_grant_lines — print one GRANT statement per canonical entry (the ONE
# implementation of the quoting rule; every consumer builds its admin GRANT
# SQL from this output and nothing else).
admin_grant_lines() {
  local e obj privs
  for e in "${ADMIN_SCHEMA_GRANTS[@]}"; do
    obj="${e%%:*}"; privs="${e#*:}"
    printf "GRANT %s ON \`%s\`.* TO '%s'@'%s';\n" \
      "$privs" "$obj" "$ADMIN_GRANT_USER" "$ADMIN_GRANT_HOST"
  done
  for e in "${ADMIN_TABLE_GRANTS[@]}"; do
    obj="${e%%:*}"; privs="${e#*:}"
    printf "GRANT %s ON \`%s\`.\`%s\` TO '%s'@'%s';\n" \
      "$privs" "${obj%%.*}" "${obj#*.}" "$ADMIN_GRANT_USER" "$ADMIN_GRANT_HOST"
  done
}

# admin_grants_summary — one-line human summary for plan/summary output.
admin_grants_summary() {
  local out="" e
  for e in "${ADMIN_SCHEMA_GRANTS[@]}"; do
    out+="${out:+; }${e#*:} on ${e%%:*}.*"
  done
  for e in "${ADMIN_TABLE_GRANTS[@]}"; do
    out+="${out:+; }${e#*:} on ${e%%:*}"
  done
  printf '%s' "$out"
}

# admin_grant_tables — print every schema.table named by a table-level grant
# (one per line; used by probes). Schema-level grants are not expanded.
admin_grant_tables() {
  local e
  for e in "${ADMIN_TABLE_GRANTS[@]}"; do
    printf '%s\n' "${e%%:*}"
  done
}

# admin_grants_next_step — the mandatory follow-up after any --yes run.
admin_grants_next_step() {
  printf '%s' "NEXT: bash scripts/prod/verify-admin-grants.sh && bash scripts/prod/smoke-admin.sh"
}
