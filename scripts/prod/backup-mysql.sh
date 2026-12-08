#!/usr/bin/env bash
#
# backup-mysql.sh — nightly MySQL backups (harden-backend-security-and-ops 5.4)
#
# Dumps every production database with a consistent snapshot per DB
# (mysqldump --single-transaction), gzipped, timestamped, into
# $BACKUP_DIR (default $HOME/backups/mysql — prod: /home/siim/backups/mysql;
# no sudo needed) on the HOST (outside any container):
#
#   pagepocket-mysql-1 : auth_db archive_db library_db search_db share_db
#   server-db-1        : website_downloader (the legacy monolith DB)
#
# Dump contract (D13/4.1): plain `mysqldump <db>` — the output contains NO
# CREATE DATABASE/USE statements, so a restore can only ever target a
# database the operator explicitly creates/names (see restore-drill.sh,
# which CREATEs its scratch DB before piping the dump in).
#
# Observable by design:
#   - per-run log:            $BACKUP_DIR/backup.log
#   - freshness marker:       $BACKUP_DIR/last_backup_success (UTC ISO)
#   - `--check-fresh` exits non-zero when the marker is missing or stale
#     (> 26 h) — wire it to any alerting to detect "silently stopped backups".
#
# Off-host copy (5.4/D7): if BACKUP_RCLONE_REMOTE is set (rclone remote name,
# ideally a crypt remote so copies are encrypted with keys not stored here),
# the dumps are copied there and pruned on the same 14-day retention.
# NOT configured by the repo on purpose — see scripts/prod/README.md for the
# R2 / B2 / remote-ssh setup options.
#
# Scheduling is NOT installed by this repo (policy: prod is only mutated by
# explicit operator action). The cron line lives in scripts/prod/README.md.
#
# Usage:
#   backup-mysql.sh [--dry-run] [--check-fresh]              # NIGHTLY mode (cron)
#   backup-mysql.sh --tag <label> [--db NAME]... [--keep N]  # TAGGED mode (deploys)
#                   [--dry-run]
#
# TAGGED mode (deploy-pipeline-hardening 5.1/D3): pre-migration backups taken
# before `alembic upgrade head`, e.g. --tag pre-deploy-<sha12>. Differences
# from nightly mode, so the two retention policies never collide:
#   - dump files: <db>_<label>_<ts>.sql.gz under $BACKUP_DIR/pre-deploy/
#   - repeatable --db dumps only those databases (no --db = all, like nightly)
#   - retention is COUNT-based (--keep N, env TAGGED_KEEP_COUNT, default 20
#     newest kept) instead of the nightly 14-day window; the nightly marker
#     is NOT touched
#   - off-host rclone copy only happens if BACKUP_RCLONE_REMOTE is already
#     configured (same remote, under <remote>/pre-deploy/); no separate
#     offsite pruning
#
# Exit codes: 0 success; 1 one or more dumps failed; 2 dumps ok but the
# off-host copy failed; 3 freshness check failed; 64 bad usage.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# Same default as rollback-backend.sh and deploy.yml (keep the three in sync).
BACKUP_DIR="${BACKUP_DIR:-$HOME/backups/mysql}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
LOG_FILE="$BACKUP_DIR/backup.log"
MARKER="$BACKUP_DIR/last_backup_success"
FRESHNESS_MAX_HOURS=26

PP_CONTAINER="${PP_MYSQL_CONTAINER:-pagepocket-mysql-1}"
SERVER_CONTAINER="${SERVER_MYSQL_CONTAINER:-server-db-1}"
PP_DBS=(auth_db archive_db library_db search_db share_db)
SERVER_DBS=(website_downloader)

# Off-host target: an rclone remote (configure in `rclone config`). Example
# for Cloudflare R2 with client-side encryption: an rclone crypt remote
# wrapping an s3-type remote. Empty = skip (loudly).
RCLONE_REMOTE="${BACKUP_RCLONE_REMOTE:-}"

DRY_RUN=0
CHECK_FRESH=0
TAG=""
TAGGED_KEEP="${TAGGED_KEEP_COUNT:-20}"
ONLY_DBS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --check-fresh) CHECK_FRESH=1; shift ;;
    --tag)
      [ $# -ge 2 ] && [ -n "$2" ] || { echo "--tag needs a value" >&2; exit 64; }
      TAG="$2"; shift 2 ;;
    --db)
      [ $# -ge 2 ] && [ -n "$2" ] || { echo "--db needs a value" >&2; exit 64; }
      ONLY_DBS+=("$2"); shift 2 ;;
    --keep)
      [ $# -ge 2 ] && [ -n "$2" ] || { echo "--keep needs a value" >&2; exit 64; }
      TAGGED_KEEP="$2"; shift 2 ;;
    -h|--help) sed -n '2,51p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 64 ;;
  esac
done

# Mode: nightly (default, cron) vs tagged (deploy-scoped, D3/5.1). Tagged
# dumps live in their own directory with count-based retention so the nightly
# 14-day prune can never delete a rollback dump early.
TAGGED=0
if [ -n "$TAG" ]; then TAGGED=1; fi
TAGGED_DIR="$BACKUP_DIR/pre-deploy"

# The tag lands in filenames and must stay parseable: dump files are
# <db>_<tag>_<ts>.sql.gz and db names THEMSELVES contain underscores
# (auth_db, ...) — so a tag may not contain '_' or the two are ambiguous.
if [ "$TAGGED" -eq 1 ] && [[ ! "$TAG" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]]; then
  echo "invalid --tag '$TAG' (allowed: letters, digits, '.', '-'; must start alphanumeric; NO underscores)" >&2
  exit 64
fi

# Repeatable --db must name a database this script knows a container for.
if [ "${#ONLY_DBS[@]}" -gt 0 ]; then
  for db in "${ONLY_DBS[@]}"; do
    case " ${PP_DBS[*]} ${SERVER_DBS[*]} " in
      *" $db "*) ;;
      *) echo "unknown --db '$db' (known: ${PP_DBS[*]} ${SERVER_DBS[*]})" >&2; exit 64 ;;
    esac
  done
fi
if [ "$TAGGED" -eq 1 ] && ! [[ "$TAGGED_KEEP" =~ ^[0-9]+$ ]]; then
  echo "invalid --keep '$TAGGED_KEEP' (want a non-negative integer)" >&2
  exit 64
fi

log() { printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" | tee -a "$LOG_FILE"; }

# ---------------------------------------------------------------------------
# Freshness check (no DB access, no credentials — the documented "did backups
# silently stop?" probe)
# ---------------------------------------------------------------------------
if [ "$CHECK_FRESH" -eq 1 ]; then
  if [ ! -f "$MARKER" ]; then
    echo "STALE: no backup marker at $MARKER — backups never succeeded" >&2
    exit 3
  fi
  hours=$(( ( $(date +%s) - $(date -u -r "$MARKER" +%s) ) / 3600 ))
  if [ "$hours" -gt "$FRESHNESS_MAX_HOURS" ]; then
    echo "STALE: last successful backup is ${hours}h old (max ${FRESHNESS_MAX_HOURS}h)" >&2
    exit 3
  fi
  echo "FRESH: last successful backup ${hours}h ago ($(cat "$MARKER"))"
  exit 0
fi

# dumps hold full DB contents: owner-only (dirs 0700, files 0600)
umask 077
mkdir -p "$BACKUP_DIR"
if [ "$TAGGED" -eq 1 ]; then mkdir -p "$TAGGED_DIR"; fi
touch "$LOG_FILE"

# ---------------------------------------------------------------------------
# Credentials: read root passwords from the host env files (0600, written by
# scripts/prod/rotate-credentials.sh). Legacy committed defaults are used as
# a last-resort fallback with a loud warning — rotation (5.12) removes them.
# ---------------------------------------------------------------------------
env_var() { # env_var FILE KEY -> value (or empty)
  local file="$1" key="$2" line=""
  [ -f "$file" ] && line="$(grep -E "^${key}=" "$file" | head -1 | cut -d= -f2- | tr -d '"'"'"'')"
  printf '%s' "$line"
}

PP_PW="${MYSQL_ROOT_PASSWORD:-$(env_var "$REPO_ROOT/pagepocket/.env" MYSQL_ROOT_PASSWORD)}"
SERVER_PW="${MYSQL_ROOT_PASSWORD_SERVER:-$(env_var "$REPO_ROOT/server/.env" MYSQL_ROOT_PASSWORD)}"
if [ -z "$PP_PW" ]; then
  PP_PW="pagepocket"
  log "WARNING: no MYSQL_ROOT_PASSWORD in pagepocket/.env — using the LEGACY committed default. Run scripts/prod/rotate-credentials.sh."
fi
if [ -z "$SERVER_PW" ]; then
  SERVER_PW="root_password"
  log "WARNING: no MYSQL_ROOT_PASSWORD in server/.env — using the LEGACY committed default. Run scripts/prod/rotate-credentials.sh."
fi

# mysqldump/mysql with the password in a short-lived --defaults-extra-file
# inside the container (never in argv, never in the host process list).
# stdin receives the script; $1 container, $2 password, $3 tool, $4... args.
# The defaults file is passed FIRST — client tools stop parsing options at
# the first positional argument.
run_mysql() {
  local container="$1" password="$2"
  shift 2
  local cnf="/tmp/.mysql-ops.$$.cnf"
  docker exec -i "$container" sh -s -- "$@" <<SQL
cat > ${cnf} <<'CNF'
[client]
user=root
password=${password}
CNF
chmod 600 ${cnf}
tool=\$1; shift
"\$tool" --defaults-extra-file=${cnf} "\$@"
rc=\$?
rm -f ${cnf}
exit \$rc
SQL
}

TS="$(date +%Y%m%d_%H%M%S)"
FAILED=0
dumped=0

dump_db() { # dump_db CONTAINER PASSWORD DB
  local container="$1" password="$2" db="$3"
  local out
  if [ "$TAGGED" -eq 1 ]; then
    out="$TAGGED_DIR/${db}_${TAG}_${TS}.sql.gz"
  else
    out="$BACKUP_DIR/${db}_${TS}.sql.gz"
  fi
  local started elapsed
  started="$(date +%s)"
  log "dumping ${container}/${db} -> ${out}"
  if [ "$DRY_RUN" -eq 1 ]; then
    log "  (dry-run) would run: docker exec ${container} mysqldump --single-transaction --quick ${db} | gzip > ${out}"
    return 0
  fi
  # pipefail: a failed dump must not produce a silently-truncated gzip.
  # D13/4.1: plain `mysqldump db` (NO --databases) — the output must NOT
  # contain CREATE DATABASE/USE, so a restore can only ever land in a
  # database the restore command explicitly names (the drill creates a
  # scratch DB first; --databases would embed `USE <db>` and override that
  # target, which is exactly how the drill used to be unsafe/unsatisfiable).
  if ! run_mysql "$container" "$password" mysqldump --single-transaction --quick --routines --triggers "$db" | gzip > "$out"; then
    log "ERROR: dump of ${container}/${db} FAILED (partial file kept for forensics: ${out})"
    rm -f "$out"
    FAILED=1
    return 1
  fi
  chmod 600 "$out"
  elapsed=$(( $(date +%s) - started ))
  log "  ok: ${db} $(du -h "$out" | cut -f1) in ${elapsed}s"
  dumped=$((dumped + 1))
}

# dump_one DB — route a requested database to its owning mysql container.
dump_one() {
  local db="$1"
  case " ${PP_DBS[*]} " in
    *" $db "*) dump_db "$PP_CONTAINER" "$PP_PW" "$db" || true; return ;;
  esac
  case " ${SERVER_DBS[*]} " in
    *" $db "*) dump_db "$SERVER_CONTAINER" "$SERVER_PW" "$db" || true; return ;;
  esac
}

if [ "${#ONLY_DBS[@]}" -gt 0 ]; then
  for db in "${ONLY_DBS[@]}"; do dump_one "$db"; done
else
  for db in "${PP_DBS[@]}"; do dump_one "$db"; done
  for db in "${SERVER_DBS[@]}"; do dump_one "$db"; done
fi

if [ "$DRY_RUN" -eq 1 ]; then
  log "dry-run complete — nothing written, no marker updated"
  exit 0
fi

if [ "$FAILED" -ne 0 ]; then
  log "BACKUP FAILED for one or more databases — freshness marker NOT updated"
  exit 1
fi

# ---------------------------------------------------------------------------
# TAGGED mode completion: count-based retention, no nightly marker, optional
# off-host copy (only when rclone is already configured).
# ---------------------------------------------------------------------------
if [ "$TAGGED" -eq 1 ]; then
  log "tagged backup run complete: tag=${TAG}, ${dumped} databases in ${TAGGED_DIR}"
  # Prune to the newest TAGGED_KEEP tagged dumps (across dbs/tags, newest
  # first). Count-based, because a deploy rollback needs dumps regardless of
  # age; 20 covers ~20 deploys (only DBs with pending migrations produce any).
  local_pruned="$(ls -1t "$TAGGED_DIR"/*.sql.gz 2>/dev/null | tail -n +$((TAGGED_KEEP + 1)) || true)"
  if [ -n "$local_pruned" ]; then
    printf '%s\n' "$local_pruned" | while IFS= read -r old; do rm -f -- "$old"; done
    log "tagged retention: kept ${TAGGED_KEEP} newest, pruned: $(printf '%s\n' "$local_pruned" | wc -l) file(s)"
  fi
  if [ -n "$RCLONE_REMOTE" ]; then
    if ! command -v rclone >/dev/null 2>&1; then
      log "ERROR: BACKUP_RCLONE_REMOTE is set but rclone is not installed — off-host copy FAILED"
      exit 2
    fi
    log "copying tagged dumps to off-host target ${RCLONE_REMOTE}/pre-deploy"
    if rclone copy "$TAGGED_DIR" "${RCLONE_REMOTE}/pre-deploy" --include '*.sql.gz' --transfers 4; then
      log "off-host tagged copy done (no offsite pruning — local keep=${TAGGED_KEEP} governs)"
    else
      log "ERROR: off-host tagged copy FAILED (local dumps are intact; investigate rclone)"
      exit 2
    fi
  else
    log "NOTE: BACKUP_RCLONE_REMOTE not configured — tagged dumps stay local-only (nightly runs warn loudly; this is deploy-scoped rollback material)"
  fi
  exit 0
fi

# Freshness marker: atomic (tmp + mv) so --check-fresh never reads a partial.
printf '%s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" > "${MARKER}.tmp"
mv "${MARKER}.tmp" "$MARKER"
chmod 600 "$MARKER" "$LOG_FILE" 2>/dev/null || true
log "backup run complete: ${dumped} databases, marker updated"

# ---------------------------------------------------------------------------
# Off-host copy + retention (only when configured)
# ---------------------------------------------------------------------------
if [ -n "$RCLONE_REMOTE" ]; then
  if ! command -v rclone >/dev/null 2>&1; then
    log "ERROR: BACKUP_RCLONE_REMOTE is set but rclone is not installed — off-host copy FAILED"
    exit 2
  fi
  log "copying to off-host target ${RCLONE_REMOTE}"
  if rclone copy "$BACKUP_DIR" "$RCLONE_REMOTE" \
      --include '*.sql.gz' --include 'last_backup_success' --transfers 4; then
    # Retention: prune off-host copies older than the window, then local.
    rclone delete "$RCLONE_REMOTE" --include '*.sql.gz' --min-age "${RETENTION_DAYS}d" || true
    find "$BACKUP_DIR" -name '*.sql.gz' -mtime "+${RETENTION_DAYS}" -delete
    log "off-host copy + retention pruning done (kept ${RETENTION_DAYS} days)"
  else
    log "ERROR: off-host copy FAILED (local dumps are intact; investigate rclone before the next run)"
    exit 2
  fi
else
  log "WARNING: BACKUP_RCLONE_REMOTE not configured — dumps exist ONLY on this host. See scripts/prod/README.md (off-host copy)."
  find "$BACKUP_DIR" -name '*.sql.gz' -mtime "+${RETENTION_DAYS}" -delete
fi
