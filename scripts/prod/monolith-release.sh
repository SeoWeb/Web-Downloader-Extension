#!/usr/bin/env bash
#
# monolith-release.sh — guarded steps of the manual monolith release
# (runbook §Monolith release). Takes the shared deploy lock
# ($HOME/.deploy/lock, same as deploy.yml + rollback-backend.sh).
#
#   monolith-release.sh prepare
#       Under the lock: record PREV_SHA, require a clean tree, tag the image
#       the running `app` uses as server-app:rollback-<PREV_SHA12> (BEFORE any
#       rebuild), take the pre-migration dump of website_downloader
#       (tag pre-deploy-<TARGET_SHA12>, TARGET = origin/pagepocket), then stop.
#       The remaining steps (git reset, chown, build, alembic, up, health) stay
#       manual per the runbook — run them yourself, optionally wrapped in
#       `flock $HOME/.deploy/lock <cmd>`.
#
#   monolith-release.sh rollback <PREV_SHA12>
#       Under the lock: retag server-app:rollback-<PREV_SHA12> as
#       server-app:latest and recreate `app` from it WITHOUT building
#       (`up -d --no-build --force-recreate app`). Code-only: database
#       migrations (009/010 are IRREVERSIBLE) are NOT undone — restore the
#       step-2 dump first when the release ran migrations.
#
# Env: BACKUP_DIR (default $HOME/backups/mysql), MONOLITH_IMAGE (default
# server-app), COMPOSE_FILE should be set in server/.env (runbook §2).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SERVER_DIR="$REPO_ROOT/server"
IMAGE="${MONOLITH_IMAGE:-server-app}"
export BACKUP_DIR="${BACKUP_DIR:-$HOME/backups/mysql}"

mkdir -p "$HOME/.deploy"
exec 9>"$HOME/.deploy/lock"
flock -w 1800 9 || { echo "ERROR: could not take $HOME/.deploy/lock within 30 min" >&2; exit 1; }

case "${1-}" in
  prepare)
    PREV_SHA="$(git -C "$REPO_ROOT" rev-parse HEAD)"
    git -C "$REPO_ROOT" fetch origin
    TARGET_SHA="$(git -C "$REPO_ROOT" rev-parse origin/pagepocket)"
    if [ -n "$(git -C "$REPO_ROOT" status --porcelain | grep -v '^??' || true)" ]; then
      echo "ERROR: tracked changes in the host checkout — resolve first" >&2; exit 2
    fi
    echo "PREV_SHA   = $PREV_SHA"
    echo "TARGET_SHA = $TARGET_SHA"
    cid="$(cd "$SERVER_DIR" && docker compose ps -q app || true)"
    if [ -n "$cid" ]; then
      img="$(docker inspect --format '{{.Image}}' "$cid")"
      rb="$IMAGE:rollback-${PREV_SHA:0:12}"
      docker tag "$img" "$rb"
      echo "rollback image tagged: $rb  ($img)"
    else
      echo "WARNING: no running app container — NO rollback image tagged (first release?)" >&2
    fi
    bash "$SCRIPT_DIR/backup-mysql.sh" --tag "pre-deploy-${TARGET_SHA:0:12}" --db website_downloader
    echo "next (manual, runbook §Monolith release): git reset --hard $TARGET_SHA; chown; build; alembic; up -d; health"
    ;;
  rollback)
    sha12="${2-}"
    [[ "$sha12" =~ ^[0-9a-f]{12}$ ]] || { echo "usage: $0 rollback <PREV_SHA12>" >&2; exit 64; }
    docker image inspect "$IMAGE:rollback-$sha12" >/dev/null 2>&1 \
      || { echo "ERROR: image $IMAGE:rollback-$sha12 not found (docker images '$IMAGE')" >&2; exit 2; }
    docker tag "$IMAGE:rollback-$sha12" "$IMAGE:latest"
    (cd "$SERVER_DIR" && docker compose up -d --no-build --force-recreate app)
    echo "app recreated from $IMAGE:rollback-$sha12. If migrations ran, restore the pre-deploy dump (runbook §10); then check /api/v1/health."
    ;;
  *) echo "usage: $0 prepare | rollback <PREV_SHA12>" >&2; exit 64 ;;
esac
