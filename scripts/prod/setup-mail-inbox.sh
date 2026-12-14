#!/usr/bin/env bash
#
# setup-mail-inbox.sh — provision the admin mail inbox env keys (runbook §19).
# Runs on the HOST checkout as siim; performs only the env-file step itself
# and prints the operator checklist for everything else (house rule: sudo
# steps belong to the user — this script never calls sudo itself).
#
# What it does (in order):
#   1. ensure pagepocket/.env has MAIL_INGEST_TOKEN + MAIL_SENDER_TOKEN
#      (0600; missing keys are generated with openssl rand -hex 24 = 48 hex
#      chars and appended; EXISTING values are reused, never rotated — the
#      Cloudflare worker secrets (INGEST_TOKEN/SENDER_TOKEN) pin to them, so
#      silent rotation would break ingest + send until `wrangler secret put`
#      runs on BOTH sides). Backs the env file up as .bak-<ts> first.
#   2. print the post-steps checklist (no sudo needed for most of it):
#        a. run scripts/prod/create-mail-db.sh --yes (mail_db schema, §19)
#        b. deploy the Cloudflare worker per
#           scripts/prod/cloudflare/email-worker/README.md (Email Routing +
#           Email Sending onboarding, worker deploy, `wrangler secret put`
#           for BOTH tokens, hello@ routing rule)
#        c. operator-set CF_MAIL_SENDER_URL + MAIL_FROM in pagepocket/.env
#           (this script deliberately does NOT generate them — they depend
#           on the worker deploy) and restart admin-service:
#             docker compose -f docker-compose.yml -f docker-compose.prod.yml \
#               up -d admin-service
#           (siim runs docker; no sudo)
#        d. sudo: add the exact-match ingest location to the LIVE
#           /etc/nginx/sites-available/admin.pagepocket.app per
#           scripts/prod/nginx/site-admin-example.conf (basic auth OFF for
#           that one location — the worker authenticates by its own token),
#           nginx -t, reload
#        e. probes: §19 checklist (ingest 401 wrong token, test mail →
#           mail_db row + unread badge, dashboard reply → delivery)
#
# Token values are NEVER printed — only masked lengths. Dry-run by default
# (house convention): prints the plan + checklist, changes NOTHING. --yes
# performs step 1. Idempotent — safe to re-run.
#
# NEVER run against prod without the coordinator's explicit go-ahead.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

PP_ENV="$REPO_ROOT/pagepocket/.env"
TS="$(date +%Y%m%d_%H%M%S)"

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

INGEST_TOKEN="$(env_var "$PP_ENV" MAIL_INGEST_TOKEN)"
SENDER_TOKEN="$(env_var "$PP_ENV" MAIL_SENDER_TOKEN)"

log "mail inbox provisioning plan (${MODE}):"
log "  env file          : $PP_ENV (0600)"
if [ -n "$INGEST_TOKEN" ]; then
  log "  MAIL_INGEST_TOKEN : reuse existing ($(mask "$INGEST_TOKEN")) — never rotated by re-runs"
else
  log "  MAIL_INGEST_TOKEN : GENERATE (openssl rand -hex 24) + append"
fi
if [ -n "$SENDER_TOKEN" ]; then
  log "  MAIL_SENDER_TOKEN : reuse existing ($(mask "$SENDER_TOKEN")) — never rotated by re-runs"
else
  log "  MAIL_SENDER_TOKEN : GENERATE (openssl rand -hex 24) + append"
fi
log "  operator-set (NOT generated here — exist only after the worker deploy):"
log "    CF_MAIL_SENDER_URL : worker URL (e.g. https://pagepocket-mail-worker.<acct>.workers.dev)"
log "    MAIL_FROM          : outbound sender (default hello@pagepocket.app)"
log "  printed           : post-steps checklist (create-mail-db.sh, worker README,"
log "                      nginx ingest location, probes)"

if [ "$MODE" != "yes" ]; then
  log "DRY-RUN — re-run with --yes to write the env keys. Nothing was changed."
  exit 0
fi

command -v openssl >/dev/null 2>&1 || { echo "openssl not found" >&2; exit 1; }

# --- 1. env keys (idempotent; existing values are pinned) ---------------------
cp -p "$PP_ENV" "${PP_ENV}.bak-${TS}" 2>/dev/null || true
if [ -z "$INGEST_TOKEN" ]; then
  set_env_var "$PP_ENV" MAIL_INGEST_TOKEN "$(openssl rand -hex 24)"
  log "generated MAIL_INGEST_TOKEN -> $PP_ENV ($(mask "$(env_var "$PP_ENV" MAIL_INGEST_TOKEN)"))"
fi
if [ -z "$SENDER_TOKEN" ]; then
  set_env_var "$PP_ENV" MAIL_SENDER_TOKEN "$(openssl rand -hex 24)"
  log "generated MAIL_SENDER_TOKEN -> $PP_ENV ($(mask "$(env_var "$PP_ENV" MAIL_SENDER_TOKEN)"))"
fi

# --- 2. post-steps checklist (print only — operator acts) ----------------------
log "==================== post-steps (in order) ===================="
cat <<CHECKLIST

# 1. mail schema + admin grants (siim, no sudo):
bash scripts/prod/create-mail-db.sh          # dry-run, review
bash scripts/prod/create-mail-db.sh --yes    # mail_db.emails + pagepocket_admin grants

# 2. Cloudflare worker (operator, dashboard/CLI) — THE runbook:
#    scripts/prod/cloudflare/email-worker/README.md
#    - Email Routing + Email Sending onboarding for pagepocket.app (auto DNS)
#    - deploy pagepocket-mail-worker (worker.js + wrangler.toml in that dir)
#    - npx wrangler secret put INGEST_TOKEN   # paste MAIL_INGEST_TOKEN from $PP_ENV
#    - npx wrangler secret put SENDER_TOKEN   # paste MAIL_SENDER_TOKEN from $PP_ENV
#    - routing rule: hello@pagepocket.app -> the worker

# 3. set the operator keys in $PP_ENV (0600), then restart the backend
#    (siim runs docker — no sudo):
#      CF_MAIL_SENDER_URL=https://pagepocket-mail-worker.<account>.workers.dev
#      MAIL_FROM=hello@pagepocket.app
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d admin-service

# 4. sudo (user step): add the exact-match ingest location to the LIVE
#    /etc/nginx/sites-available/admin.pagepocket.app — copy it verbatim from
#    scripts/prod/nginx/site-admin-example.conf (basic auth OFF for that one
#    location; the worker authenticates by X-Mail-Ingest-Token), then:
sudo nginx -t && sudo systemctl reload nginx

# 5. probes — runbook §19: ingest 401 without/with wrong token, personal
#    mail -> hello@ shows in mail_db + unread badge, dashboard reply
#    delivers, SPF/DKIM/DMARC pass on the outbound side.
CHECKLIST
log "==================== end checklist ===================="
log "token values were never printed — read $PP_ENV (0600) when copying into"
log "wrangler secret put; backup of the env: ${PP_ENV}.bak-${TS}"
