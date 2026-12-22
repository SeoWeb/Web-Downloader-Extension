#!/usr/bin/env bash
#
# verify-admin-grants.sh — READ-ONLY live drift check of the admin dashboard
# DB user pagepocket_admin@'%' (harden-admin-grants D3).
#
# Runs `SHOW GRANTS FOR 'pagepocket_admin'@'%'` inside the running mysql
# container and diffs the result, order-insensitively and per privilege per
# object, against the canonical set in scripts/prod/lib-admin-grants.sh.
#
#   - the `GRANT USAGE ON *.*` baseline line is ignored (no privilege);
#   - any other global (*.*) privilege counts as EXTRA;
#   - `WITH GRANT OPTION` counts as an EXTRA "GRANT OPTION" on that object;
#   - any IDENTIFIED BY / AS '<hash>' text is masked, never printed;
#   - a statement shape it does not understand (column-level grants, role
#     grants, ...) FAILS the run — it never passes silently.
#
# It issues ONLY a SHOW statement: it never writes grants, users, env files
# or anything else. Credentials: root password from pagepocket/.env
# (MYSQL_ROOT_PASSWORD), passed to a short-lived 0600 defaults file created
# INSIDE the container — never on argv (same pattern as
# create-admin-db-user.sh).
#
# Run it after EVERY grant-script run (create-admin-db-user.sh,
# rotate-db-users.sh, create-mail-db.sh — all REVOKE-first) and after every
# backend deploy, then run smoke-admin.sh (scripts/prod/README.md, "Admin DB
# grant convergence").
#
# Usage: verify-admin-grants.sh [--input FILE]
#   --input FILE  parse saved `SHOW GRANTS` output (one statement per line,
#                 e.g. from `mysql -N -B`) instead of querying the container;
#                 no .env read, no docker. For offline checks and tests.
#
# Exit codes:
#   0   zero drift — the live set equals the canonical set
#   1   drift: at least one MISSING or EXTRA grant (all listed)
#   2   the user pagepocket_admin@'%' does not exist
#   3   SHOW GRANTS output could not be parsed, or the query itself failed
#   64  usage error
#
# Env: PP_MYSQL_CONTAINER (default pagepocket-mysql-1).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
# shellcheck source=lib-admin-grants.sh
source "$SCRIPT_DIR/lib-admin-grants.sh"

PP_ENV="$REPO_ROOT/pagepocket/.env"
PP_CONTAINER="${PP_MYSQL_CONTAINER:-pagepocket-mysql-1}"

INPUT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --input) [ $# -ge 2 ] || { echo "usage: $0 [--input FILE]" >&2; exit 64; }
             INPUT="$2"; shift 2 ;;
    -h|--help) sed -n '2,40p' "$0"; exit 0 ;;
    *) echo "usage: $0 [--input FILE]" >&2; exit 64 ;;
  esac
done

command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 not found" >&2; exit 3; }

env_var() {
  local file="$1" key="$2" line=""
  [ -f "$file" ] && line="$(grep -E "^${key}=" "$file" | head -1 | cut -d= -f2- | tr -d '"'"'"'')"
  printf '%s' "$line"
}

TARGET="'${ADMIN_GRANT_USER}'@'${ADMIN_GRANT_HOST}'"
rc=0
errtxt=""
if [ -n "$INPUT" ]; then
  [ -r "$INPUT" ] || { echo "ERROR: cannot read $INPUT" >&2; exit 64; }
  out="$(cat "$INPUT")"
else
  ROOT_PW="$(env_var "$PP_ENV" MYSQL_ROOT_PASSWORD)"; ROOT_PW="${ROOT_PW:-pagepocket}"
  errfile="$(mktemp)"; trap 'rm -f "$errfile"' EXIT
  # SHOW only. -N -B: no header, one grant statement per line.
  out="$(docker exec -i -e ROT_PW="$ROOT_PW" "$PP_CONTAINER" sh -c '
    cnf="/tmp/.verifygrants.$$.cnf"
    umask 077
    printf "[client]\nuser=root\npassword=%s\n" "$ROT_PW" > "$cnf"
    mysql --defaults-extra-file="$cnf" -N -B
    rc=$?
    rm -f "$cnf"
    exit $rc
  ' verify-sh <<< "SHOW GRANTS FOR ${TARGET};" 2>"$errfile")" || rc=$?
  errtxt="$(cat "$errfile")"
fi

if [ "$rc" -ne 0 ]; then
  # ERROR 1141 (ER_NONEXISTING_GRANT) is what SHOW GRANTS raises for a user
  # that does not exist.
  if printf '%s' "$errtxt" | grep -qE 'ERROR 1141|no such grant defined'; then
    echo "FAIL: user ${ADMIN_GRANT_USER}@'${ADMIN_GRANT_HOST}' does not exist — run scripts/prod/create-admin-db-user.sh (dry-run, then --yes)" >&2
    exit 2
  fi
  echo "ERROR: SHOW GRANTS FOR ${TARGET} failed (rc=$rc):" >&2
  printf '%s\n' "$errtxt" | sed -E "s/(IDENTIFIED (BY|WITH)|AS) [^ ]+.*/\\1 <masked>/I; s/^/    /" >&2
  exit 3
fi

# Canonical pairs from the lib, one "object<TAB>PRIV" per line.
canon=""
for e in "${ADMIN_SCHEMA_GRANTS[@]}"; do
  IFS=',' read -r -a ps <<< "${e#*:}"
  for p in "${ps[@]}"; do canon+="${e%%:*}.*"$'\t'"${p}"$'\n'; done
done
for e in "${ADMIN_TABLE_GRANTS[@]}"; do
  IFS=',' read -r -a ps <<< "${e#*:}"
  for p in "${ps[@]}"; do canon+="${e%%:*}"$'\t'"${p}"$'\n'; done
done

CANON="$canon" GRANTEE_USER="$ADMIN_GRANT_USER" GRANTEE_HOST="$ADMIN_GRANT_HOST" \
  python3 -I -c '
import os, re, sys

canon = set()
for line in os.environ["CANON"].splitlines():
    if line.strip():
        obj, priv = line.split("\t")
        canon.add((obj, priv.strip().upper()))

def mask(s):
    return re.sub(r"(?i)\b(IDENTIFIED\s+(BY|WITH)|AS)\b.*$", r"\1 <masked>", s)

def unq(name):
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "`\x27\"":
        return name[1:-1]
    return name

STMT = re.compile(
    r"^GRANT\s+(?P<privs>.+?)\s+ON\s+(?:(?:TABLE|PROCEDURE|FUNCTION)\s+)?"
    r"(?P<obj>(?:`[^`]*`|\*|[A-Za-z0-9_$]+)\.(?:`[^`]*`|\*|[A-Za-z0-9_$]+)|\*)"
    r"\s+TO\s+(?P<to>\S+?)(?P<rest>\s+.*)?;?$",
    re.I,
)

live = set()
bad = []
lines = [l.strip() for l in sys.stdin.read().splitlines() if l.strip()]
# Drop a header line ("Grants for user@host") if the output kept one.
lines = [l for l in lines if not l.lower().startswith("grants for ")]
if not lines:
    print("ERROR: SHOW GRANTS returned no statements", file=sys.stderr)
    sys.exit(3)

for raw in lines:
    line = raw.rstrip(";")
    m = STMT.match(line)
    if not m or "(" in m.group("privs"):
        bad.append(mask(raw)); continue
    obj = m.group("obj")
    if obj == "*":
        obj = "*.*"
    schema, _, table = obj.partition(".")
    schema, table = unq(schema), unq(table)
    obj = f"{schema}.{table}"
    privs = [p.strip().upper() for p in m.group("privs").split(",") if p.strip()]
    rest = (m.group("rest") or "").upper()
    for p in privs:
        if p == "USAGE":
            if obj == "*.*":
                continue  # the no-privilege baseline line
            bad.append(mask(raw)); break
        live.add((obj, p))
    if "WITH GRANT OPTION" in rest:
        live.add((obj, "GRANT OPTION"))

if bad:
    print("ERROR: unparseable SHOW GRANTS line(s) — refusing to pass:", file=sys.stderr)
    for b in bad:
        print("    " + b, file=sys.stderr)
    sys.exit(3)

missing = sorted(canon - live)
extra = sorted(live - canon)
user = os.environ["GRANTEE_USER"]; host = os.environ["GRANTEE_HOST"]
print(f"admin grant drift check: {user}@\x27{host}\x27 vs scripts/prod/lib-admin-grants.sh")
print(f"  canonical pairs: {len(canon)}   live pairs: {len(live)}")
if missing or extra:
    row = "  %-8s %-14s %s"
    print(row % ("STATE", "PRIVILEGE", "OBJECT"))
    for obj, p in missing:
        print(row % ("MISSING", p, obj))
    for obj, p in extra:
        print(row % ("EXTRA", p, obj))
    print(f"VERDICT: DRIFT — {len(missing)} missing, {len(extra)} extra. "
          "Converge with scripts/prod/create-admin-db-user.sh (dry-run, then --yes), then re-run this check.")
    sys.exit(1)
print("VERDICT: OK — zero drift (live grants == canonical set)")
' <<< "$out"
