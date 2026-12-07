#!/usr/bin/env bash
#
# rollback-backend.sh — the CODE half of an automated backend rollback
# (deploy-pipeline-hardening 5.3 / D3).
#
# What it does:
#   1. reads /var/www/Web-Downloader-Extension/.deploy/last-good-sha (the SHA
#      of the last deploy that PASSED its health gate, recorded by
#      deploy-backend before its `git reset`)
#   2. checks for pre-migration backups of the FAILED deploy
#      ($BACKUP_DIR/pre-deploy/*_pre-deploy-<tag>_*.sql.gz, written by
#      `backup-mysql.sh --tag pre-deploy-<sha>`); if any exist it prints the
#      exact restore command per dump and REFUSES to continue without the
#      operator's explicit `--i-restored-the-dumps` — the DB half is NEVER
#      automated here (destructive); fail-closed
#   3. `git reset --hard <sha>` on the host checkout
#   4. rebuilds the affected services, recreates them, restarts the gateway
#      (the restart re-dials stale gRPC channels — never skipped)
#   5. polls GET http://127.0.0.1:8090/api/v1/health 30x2s (deploy-style)
#
# What it does NOT do: restore databases, run alembic downgrades, touch the
# monolith (server/ has its own manual release path) or the frontend.
#
# Usage:
#   rollback-backend.sh [--tag <label>] [--i-restored-the-dumps] [--dry-run]
#
#     --tag <label>           which pre-deploy backup tag to consider
#                             (default: the NEWEST pre-deploy-* group found)
#     --i-restored-the-dumps  operator confirmation that the printed restore
#                             commands were run; REQUIRED to proceed past the
#                             DB gate when matching pre-deploy dumps exist
#     --dry-run               print the full plan (incl. restore commands),
#                             mutate nothing
#
# Exit codes: 0 rollback healthy; 1 DB gate not satisfied / rollback failed
# (gateway not healthy); 2 setup error (no last-good-sha, dirty tree, unknown
# tag); 64 bad usage.
#
# NOTE: run with the same BACKUP_DIR the backups were written with — the host
# cron uses BACKUP_DIR=/home/siim/backups/mysql (README §3 step 6):
#   BACKUP_DIR=/home/siim/backups/mysql scripts/prod/rollback-backend.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PP_DIR="$REPO_ROOT/pagepocket"
COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)

LAST_GOOD_SHA_FILE="$REPO_ROOT/.deploy/last-good-sha"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/mysql}"
TAGGED_DIR="$BACKUP_DIR/pre-deploy"

PP_CONTAINER="${PP_MYSQL_CONTAINER:-pagepocket-mysql-1}"
SERVER_CONTAINER="${SERVER_MYSQL_CONTAINER:-server-db-1}"
PP_DBS=(auth_db archive_db library_db search_db share_db)
SERVER_DBS=(website_downloader)

SERVICES=(auth-service archive-service library-service search-service share-service)
GATEWAY_URL="http://127.0.0.1:8090/api/v1/health"

WANT_TAG=""
DUMPS_CONFIRMED=0
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --tag)
      [ $# -ge 2 ] && [ -n "$2" ] || { echo "--tag needs a value" >&2; exit 64; }
      WANT_TAG="$2"; shift 2 ;;
    --i-restored-the-dumps) DUMPS_CONFIRMED=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,41p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 64 ;;
  esac
done

log() { printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"; }

if [ -n "$WANT_TAG" ] && [[ ! "$WANT_TAG" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]]; then
  echo "invalid --tag '$WANT_TAG' (letters, digits, '.', '-'; NO underscores — they would make <db>_<tag>_<ts> ambiguous)" >&2; exit 64
fi

# ---------------------------------------------------------------------------
# 1. last-good-sha — must exist and be a commit in this repo
# ---------------------------------------------------------------------------
if [ ! -f "$LAST_GOOD_SHA_FILE" ]; then
  echo "ERROR: $LAST_GOOD_SHA_FILE not found." >&2
  echo "  That file is written by deploy-backend BEFORE it resets the tree," >&2
  echo "  and only after the previous deploy passed its health gate. Without" >&2
  echo "  it there is no verified-known-good commit to roll back to — find the" >&2
  echo "  last healthy SHA by hand (deploy log / git log) and roll back manually" >&2
  echo "  per scripts/prod/README.md §10." >&2
  exit 2
fi
GOOD_SHA="$(tr -d '[:space:]' < "$LAST_GOOD_SHA_FILE")"
if [[ ! "$GOOD_SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "ERROR: $LAST_GOOD_SHA_FILE does not contain a full 40-hex SHA (got: '$GOOD_SHA')" >&2
  exit 2
fi
if ! git -C "$REPO_ROOT" cat-file -e "${GOOD_SHA}^{commit}" 2>/dev/null; then
  echo "ERROR: $GOOD_SHA is not a commit in this repository — run 'git fetch origin' first" >&2
  exit 2
fi
log "last-good-sha: $GOOD_SHA ($(git -C "$REPO_ROOT" log -1 --format='%s' "$GOOD_SHA"))"
log "current HEAD : $(git -C "$REPO_ROOT" rev-parse HEAD)"

# Refuse to clobber tracked host changes (untracked .next.bak-*/next.log are fine).
if [ -n "$(git -C "$REPO_ROOT" status --porcelain | grep -v '^??' || true)" ]; then
  echo "ERROR: host checkout has uncommitted TRACKED changes — inspect/stash/discard them first:" >&2
  git -C "$REPO_ROOT" status --porcelain | grep -v '^??' >&2 || true
  exit 2
fi

# ---------------------------------------------------------------------------
# 2. DB gate (fail-closed): pre-deploy dumps of the failed deploy
# ---------------------------------------------------------------------------
declare -a DUMPS=()
declare -a ALL_DUMPS=()
shopt -s nullglob
for f in "$TAGGED_DIR"/*.sql.gz; do ALL_DUMPS+=("$f"); done
shopt -u nullglob

# Filename layout <db>_<tag>_<YYYYMMDD>_<HHMMSS>.sql.gz splits into exactly 5
# underscore-fields: db names contain ONE underscore (auth_db, ...), tags are
# validated to contain none (see backup-mysql.sh), ts is the last two fields.
dump_tag_of() { # dump_tag_of FILE -> tag
  basename "$1" | sed -E 's/\.sql\.gz$//' | awk -F_ '{print $3}'
}
dump_db_of() { # dump_db_of FILE -> db
  basename "$1" | sed -E 's/\.sql\.gz$//' | awk -F_ '{printf "%s_%s", $1, $2}'
}
dump_name_ok() { # dump_name_ok FILE -> true when the filename parses
  [ "$(basename "$1" | sed -E 's/\.sql\.gz$//' | awk -F_ '{print NF}')" = "5" ]
}

if [ "${#ALL_DUMPS[@]}" -gt 0 ]; then
  if [ -z "$WANT_TAG" ]; then
    # default: the NEWEST pre-deploy group
    WANT_TAG="$(dump_tag_of "$(ls -1t "${ALL_DUMPS[@]}" | head -1)")"
  fi
  for f in "${ALL_DUMPS[@]}"; do
    if ! dump_name_ok "$f"; then
      echo "WARNING: cannot parse dump filename (expect <db>_<tag>_<ts>.sql.gz), skipping: $(basename "$f")" >&2
      continue
    fi
    [ "$(dump_tag_of "$f")" = "$WANT_TAG" ] && DUMPS+=("$f")
  done
fi

container_for_db() { # container_for_db DB
  case " ${PP_DBS[*]} " in *" $1 "*) printf '%s' "$PP_CONTAINER"; return ;; esac
  case " ${SERVER_DBS[*]} " in *" $1 "*) printf '%s' "$SERVER_CONTAINER"; return ;; esac
}

db_of_dump() { dump_db_of "$1"; }

print_restore_cmds() {
  echo "Restore each dump into its LIVE database (DESTRUCTIVE — overwrites current schema+data):"
  local f db c
  for f in "${DUMPS[@]}"; do
    db="$(db_of_dump "$f")"; c="$(container_for_db "$db")"
    echo "  # $db  <-  $f"
    echo "  gunzip -c '$f' | docker exec -i '$c' sh -c 'umask 077; printf \"[client]\\nuser=root\\npassword=%s\\n\" \"\$MYSQL_ROOT_PASSWORD\" > /tmp/.restore.\$\$.cnf; exec mysql --defaults-extra-file=/tmp/.restore.\$\$.cnf \"$db\"; rm -f /tmp/.restore.\$\$.cnf'"
  done
  echo "Verify each restore like the drill does (scripts/prod/restore-drill.sh) before confirming."
}

if [ "${#DUMPS[@]}" -gt 0 ]; then
  log "found ${#DUMPS[@]} pre-migration dump(s) for tag '$WANT_TAG' in $TAGGED_DIR:"
  print_restore_cmds
  if [ "$DUMPS_CONFIRMED" -ne 1 ]; then
    echo "" >&2
    echo "FAIL-CLOSED: this rollback will run release N-1 CODE against a schema that release N's" >&2
    echo "migrations may have changed. Run the restore command(s) above (or, if you verified the" >&2
    echo "failed release's migrations are backward-compatible, decide to skip them knowingly) and" >&2
    echo "then re-run with:" >&2
    echo "  $0 --tag $WANT_TAG --i-restored-the-dumps [--dry-run]" >&2
    exit 1
  fi
  log "operator confirmed dumps restored (--i-restored-the-dumps) — proceeding"
else
  log "WARNING: no pre-deploy-* dumps found in $TAGGED_DIR (backups not taken, or different BACKUP_DIR?)"
  log "         Proceeding CODE-ONLY. If the failed release contained non-backward-compatible"
  log "         migrations, STOP and restore by hand per scripts/prod/README.md §10."
fi

if [ "$DRY_RUN" -eq 1 ]; then
  log "DRY-RUN — would now: git reset --hard $GOOD_SHA; build ${SERVICES[*]} api-gateway; up -d; gateway restart; poll $GATEWAY_URL"
  exit 0
fi

# ---------------------------------------------------------------------------
# 3. Code rollback
# ---------------------------------------------------------------------------
log "resetting host checkout to $GOOD_SHA"
git -C "$REPO_ROOT" reset --hard "$GOOD_SHA"

log "building ${SERVICES[*]} api-gateway"
(cd "$PP_DIR" && "${COMPOSE[@]}" build "${SERVICES[@]}" api-gateway)

log "recreating services"
(cd "$PP_DIR" && "${COMPOSE[@]}" up -d --no-deps "${SERVICES[@]}")

log "recreating + restarting gateway (re-dials stale gRPC channels)"
(cd "$PP_DIR" && "${COMPOSE[@]}" up -d --no-deps api-gateway && "${COMPOSE[@]}" restart api-gateway)

# ---------------------------------------------------------------------------
# 4. Health gate (30x2s, deploy-style)
# ---------------------------------------------------------------------------
gw=""
for i in $(seq 1 30); do
  gw="$(curl -s -o /dev/null -w '%{http_code}' -m 5 "$GATEWAY_URL" || true)"
  [ "$gw" = "200" ] && break
  sleep 2
done
if [ "$gw" = "200" ]; then
  log "gateway healthy (200) — ROLLBACK COMPLETE at $GOOD_SHA"
  log "reminder: .deploy/last-good-sha still points at this SHA (correct); to re-adopt the newer"
  log "code, push a fixed commit (never re-deploy the failed SHA blindly)"
  exit 0
fi
log "ERROR: gateway did not become healthy after rollback (last code: ${gw:-<none>}) — inspect"
log "       docker logs and scripts/prod/README.md §10; the DB question is NOT handled by this script"
exit 1
