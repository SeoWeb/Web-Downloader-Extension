#!/usr/bin/env bash
#
# setup-mail-inbox.sh — provision the admin mail inbox env keys (runbook §19).
# Runs on the HOST checkout as siim; performs only the env-file step itself
# and prints the operator checklist for everything else (house rule: sudo
# steps belong to the user — this script never calls sudo itself).
#
# Architecture (§19): the worker is INBOUND-only; OUTBOUND mail is sent by
# the backend (admin-service) directly via Cloudflare Email Service SMTP —
# hence ONE generated token (ingest) and NO relay keys.
#
# What it does (in order):
#   1. ensure pagepocket/.env has MAIL_INGEST_TOKEN
#      (0600; a missing key is generated with openssl rand -hex 24 = 48 hex
#      chars and appended; an EXISTING value is reused, never rotated — the
#      Cloudflare worker secret (INGEST_TOKEN) pins to it, so silent
#      rotation would break ingest until `wrangler secret put` runs again).
#      Backs the env file up as .bak-<ts> first.
#   2. check the OUTBOUND SMTP keys and remind about the rest — this script
#      NEVER generates SMTP keys:
#        - SMTP_PASSWORD is owner-provided (Cloudflare API token, "Email
#          Sending: Edit" permission) → WARN LOUDLY if missing; sending
#          will not work until the owner supplies it.
#        - SMTP_HOST/SMTP_PORT/SMTP_USER/MAIL_FROM: warn if the minimum
#          (SMTP_HOST, MAIL_FROM) is missing; Cloudflare reference values
#          are in runbook §19 + the §2 env table (smtp.mx.cloudflare.net,
#          port 465, SMTP_USER=api_token, MAIL_FROM=hello@pagepocket.app).
#   3. print the post-steps checklist (no sudo needed for most of it):
#        a. run scripts/prod/create-mail-db.sh --yes (mail_db schema, §19)
#        b. deploy the Cloudflare worker per
#           scripts/prod/cloudflare/email-worker/README.md (Email Routing
#           onboarding, worker deploy, `wrangler secret put` for the ingest
#           token, hello@ routing rule)
#        c. operator-ensure the SMTP_* keys + MAIL_FROM in pagepocket/.env
#           (never generated here) and restart admin-service:
#             docker compose -f docker-compose.yml -f docker-compose.prod.yml \
#               up -d admin-service
#           (siim runs docker; no sudo)
#        d. sudo: add the exact-match ingest location to the LIVE
#           /etc/nginx/sites-available/admin.pagepocket.app per
#           scripts/prod/nginx/site-admin-example.conf (basic auth OFF for
#           that one location — the worker authenticates by its own token),
#           nginx -t, reload
#        e. probes: §19 checklist (ingest 401 wrong token, test mail →
#           mail_db row + unread badge, SMTP auth probe, dashboard reply →
#           real delivery)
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
warn() { printf '%s WARNING: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >&2; } # loud: stderr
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
SMTP_PASSWORD="$(env_var "$PP_ENV" SMTP_PASSWORD)"
SMTP_HOST="$(env_var "$PP_ENV" SMTP_HOST)"
SMTP_USER="$(env_var "$PP_ENV" SMTP_USER)"
MAIL_FROM="$(env_var "$PP_ENV" MAIL_FROM)"
LEFTOVER_SENDER_TOKEN="$(env_var "$PP_ENV" MAIL_SENDER_TOKEN)"

log "mail inbox provisioning plan (${MODE}):"
log "  env file          : $PP_ENV (0600)"
if [ -n "$INGEST_TOKEN" ]; then
  log "  MAIL_INGEST_TOKEN : reuse existing ($(mask "$INGEST_TOKEN")) — never rotated by re-runs"
else
  log "  MAIL_INGEST_TOKEN : GENERATE (openssl rand -hex 24) + append"
fi
log "  outbound (NOT generated here — backend sends via Cloudflare Email"
log "  Service SMTP; runbook §19 + §2 env table):"
if [ -n "$SMTP_PASSWORD" ]; then
  log "    SMTP_PASSWORD   : present ($(mask "$SMTP_PASSWORD")) — owner-provided, never rotated by this script"
else
  warn "SMTP_PASSWORD missing in $PP_ENV — outbound mail will NOT send. It is OWNER-PROVIDED (Cloudflare API token, 'Email Sending: Edit'); this script never generates it. Ask the owner, then restart admin-service."
fi
if [ -n "$SMTP_HOST" ]; then
  log "    SMTP_HOST       : present (outbound SMTP endpoint)"
else
  warn "SMTP_HOST missing in $PP_ENV — without it the admin-service mailer is LOG-ONLY (mail skipped). Reference: SMTP_HOST=smtp.mx.cloudflare.net, SMTP_PORT=465, SMTP_USER=api_token, MAIL_FROM=hello@pagepocket.app (runbook §19 + §2)."
fi
if [ -n "$SMTP_USER" ]; then
  log "    SMTP_USER       : present"
else
  log "    SMTP_USER       : MISSING (required for real SMTP auth — reference value: api_token)"
fi
if [ -n "$MAIL_FROM" ]; then
  log "    MAIL_FROM       : present ($(mask "$MAIL_FROM")) — should be hello@pagepocket.app"
else
  log "    MAIL_FROM       : MISSING (set hello@pagepocket.app — the visible sender of outbound mail)"
fi
if [ -n "$LEFTOVER_SENDER_TOKEN" ]; then
  warn "leftover MAIL_SENDER_TOKEN in $PP_ENV ($(mask "$LEFTOVER_SENDER_TOKEN")) is UNUSED since the worker became inbound-only (no relay; outbound goes via SMTP). Safe to delete manually — this script leaves it alone."
fi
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
[ -n "$SMTP_PASSWORD" ] || warn "still no SMTP_PASSWORD — outbound sending stays broken until the owner adds it (never generated by this script)."

# --- 2. post-steps checklist (print only — operator acts) ----------------------
log "==================== post-steps (in order) ===================="
cat <<CHECKLIST

# 1. mail schema + admin grants (siim, no sudo):
bash scripts/prod/create-mail-db.sh          # dry-run, review
bash scripts/prod/create-mail-db.sh --yes    # mail_db.emails + pagepocket_admin grants

# 2. Cloudflare worker (operator, dashboard/CLI) — THE runbook:
#    scripts/prod/cloudflare/email-worker/README.md
#    - Email Routing onboarding for pagepocket.app (auto DNS; error-2008
#      pitfall documented there)
#    - deploy pagepocket-mail-worker (worker.js + wrangler.toml in that dir)
#    - npx wrangler secret put INGEST_TOKEN   # paste MAIL_INGEST_TOKEN from $PP_ENV
#    - routing rule: hello@pagepocket.app -> the worker

# 3. OUTBOUND is backend-side SMTP (NO worker relay, NO relay keys): make
#    sure $PP_ENV (0600) has the SMTP keys, then restart the backend
#    (siim runs docker — no sudo):
#      SMTP_HOST=smtp.mx.cloudflare.net
#      SMTP_PORT=465
#      SMTP_USER=api_token                      # literal string, NOT an address
#      SMTP_PASSWORD=<owner-provided Cloudflare API token, Email Sending: Edit>
#      MAIL_FROM=hello@pagepocket.app
#    (this script NEVER generates SMTP_PASSWORD — owner-provided only)
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d admin-service

# 4. sudo (user step): add the exact-match ingest location to the LIVE
#    /etc/nginx/sites-available/admin.pagepocket.app — copy it verbatim from
#    scripts/prod/nginx/site-admin-example.conf (basic auth OFF for that one
#    location; the worker authenticates by X-Mail-Ingest-Token), then:
sudo nginx -t && sudo systemctl reload nginx

# 5. probes — runbook §19: ingest 401 without/with wrong token, worker
#    /healthz -> {"ok":true} (anything else -> 404), personal mail ->
#    hello@ shows in mail_db + unread badge, SMTP auth probe, dashboard
#    reply -> real delivery, SPF/DKIM/DMARC pass on the outbound side.
CHECKLIST
log "==================== end checklist ===================="
log "token values were never printed — read $PP_ENV (0600) when copying into"
log "wrangler secret put; backup of the env: ${PP_ENV}.bak-${TS}"
