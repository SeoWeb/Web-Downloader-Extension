#!/usr/bin/env bash
#
# setup-admin-page.sh — provision the admin dashboard page (admin.pagepocket.app,
# runbook §18). Runs on the HOST checkout as siim; performs every non-sudo step
# itself and prints the exact sudo command bundle for the user (house rule:
# sudo steps belong to the user — this script never calls sudo itself).
#
# What it does (in order):
#   1. ensure pagepocket/.env has ADMIN_API_TOKEN + DB_PASSWORD_ADMIN (0600;
#      missing keys are generated with openssl rand -hex 24 and appended;
#      EXISTING values are reused, never rotated — the nginx token file and
#      the pagepocket_admin DB user pin to them, so silent rotation would
#      break the vhost). Backs the env file up as .bak-<ts> first.
#   2. stage ~/.admin-page-staging/admin-api-token.conf (0600) — a copy of the
#      future /etc/nginx/admin-api-token.conf (single directive:
#      proxy_set_header X-Admin-Token <token>;) so the sudo install step never
#      puts the token in argv or terminal scrollback
#   3. print the sudo bundle for the user, in order:
#        a. rsync scripts/prod/admin-page/ -> /var/www/admin.pagepocket.app/
#        b. install the token conf (0600 root:root) from the staging file
#        c. htpasswd (INTERACTIVE — the user picks the admin password; it is
#           never generated or stored by scripts or in the repo)
#        d. port-80 server_name edit + certbot expand (runbook §15b recipe)
#        e. 443 site install per scripts/prod/nginx/site-admin-example.conf
#        f. nginx -t + reload, Cloudflare DNS reminder
#
# Dry-run by default (house convention): prints the plan + bundle, changes
# NOTHING. --yes performs steps 1-2. Idempotent — safe to re-run.
#
# NEVER run against prod without the coordinator's explicit go-ahead.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

PP_ENV="$REPO_ROOT/pagepocket/.env"
UI_SRC="$REPO_ROOT/scripts/prod/admin-page"
UI_DEST="/var/www/admin.pagepocket.app"
NGINX_TOKEN_CONF="/etc/nginx/admin-api-token.conf"
STAGING_DIR="$HOME/.admin-page-staging"
STAGING_TOKEN_CONF="$STAGING_DIR/admin-api-token.conf"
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

TOKEN="$(env_var "$PP_ENV" ADMIN_API_TOKEN)"
DB_PW="$(env_var "$PP_ENV" DB_PASSWORD_ADMIN)"

log "admin page provisioning plan (${MODE}):"
log "  env file : $PP_ENV (0600)"
if [ -n "$TOKEN" ]; then
  log "  ADMIN_API_TOKEN   : reuse existing ($(mask "$TOKEN")) — never rotated by re-runs"
else
  log "  ADMIN_API_TOKEN   : GENERATE (openssl rand -hex 24) + append"
fi
if [ -n "$DB_PW" ]; then
  log "  DB_PASSWORD_ADMIN : reuse existing ($(mask "$DB_PW")) — never rotated by re-runs"
else
  log "  DB_PASSWORD_ADMIN : GENERATE (openssl rand -hex 24) + append"
fi
log "  staging  : $STAGING_TOKEN_CONF (0600) -> sudo-installed to $NGINX_TOKEN_CONF (0600 root:root)"
if [ ! -f "$UI_SRC/index.html" ]; then
  log "  WARN     : $UI_SRC/index.html not found — the rsync step fails until the"
  log "             admin-page UI files land in scripts/prod/admin-page/ (separate change)"
fi
log "  printed  : sudo bundle (rsync UI, token conf, htpasswd, port-80 + certbot, 443 site, reload, DNS)"

if [ "$MODE" != "yes" ]; then
  log "DRY-RUN — re-run with --yes to write env keys + staging file. Nothing was changed."
  exit 0
fi

command -v openssl >/dev/null 2>&1 || { echo "openssl not found" >&2; exit 1; }

# --- 1. env keys (idempotent; existing values are pinned) ---------------------
cp -p "$PP_ENV" "${PP_ENV}.bak-${TS}" 2>/dev/null || true
if [ -z "$TOKEN" ]; then
  set_env_var "$PP_ENV" ADMIN_API_TOKEN "$(openssl rand -hex 24)"
  log "generated ADMIN_API_TOKEN -> $PP_ENV"
fi
if [ -z "$DB_PW" ]; then
  set_env_var "$PP_ENV" DB_PASSWORD_ADMIN "$(openssl rand -hex 24)"
  log "generated DB_PASSWORD_ADMIN -> $PP_ENV"
fi
# Re-read AFTER the writes (the plan above may have shown empty values).
TOKEN="$(env_var "$PP_ENV" ADMIN_API_TOKEN)"

# --- 2. stage the nginx token conf (0600; installed by the sudo bundle) -------
install -d -m 700 "$STAGING_DIR"
install -m 600 /dev/null "$STAGING_TOKEN_CONF"
{
  printf '# GENERATED by scripts/prod/setup-admin-page.sh at %s — DO NOT COMMIT.\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  printf '# Included INSIDE the admin vhost location /api/ (scripts/prod/nginx/site-admin-example.conf).\n'
  printf '# Install target: %s (0600 root:root); the nginx MASTER reads config as root.\n' "$NGINX_TOKEN_CONF"
  printf 'proxy_set_header X-Admin-Token %s;\n' "$TOKEN"
} > "$STAGING_TOKEN_CONF"
chmod 600 "$STAGING_TOKEN_CONF"
log "staged $STAGING_TOKEN_CONF (0600) — token value $(mask "$TOKEN") is never printed"
log "env keys + staging done; run the sudo bundle below IN ORDER"

# --- 3. sudo bundle for the user (exact commands, in order) --------------------
log "==================== sudo bundle (user-run, in order) ===================="
cat <<BUNDLE

# 1. static UI (rsync from the HOST checkout — run this script there so the
#    paths below resolve to the host's repo)
sudo mkdir -p $UI_DEST
sudo rsync -rc --delete --delete-excluded --exclude '*.test.*' --chmod=D755,F644 $UI_SRC/ $UI_DEST/

# 2. admin API token — nginx include for location /api/ (0600 root:root;
#    installed from the 0600 staging file so the token never hits argv/scrollback)
sudo install -o root -g root -m 600 $STAGING_TOKEN_CONF $NGINX_TOKEN_CONF
rm -f $STAGING_TOKEN_CONF

# 3. basic-auth password file — INTERACTIVE, you type the password (never a
#    script/env/repo value). Use -c ONLY the first time; it TRUNCATES the file
#    (re-runs/additional users: sudo htpasswd /etc/nginx/.htpasswd-admin <user>)
command -v htpasswd >/dev/null 2>&1 || sudo apt-get install -y apache2-utils
sudo htpasswd -c /etc/nginx/.htpasswd-admin <user>
sudo chown root:www-data /etc/nginx/.htpasswd-admin && sudo chmod 640 /etc/nginx/.htpasswd-admin

# 4. port-80: name the vhost for ACME — CRITICAL (the §15b failure path):
#    without the name here, http://admin.pagepocket.app hits the 444 default
#    server and Cloudflare answers 520, and certbot --expand cannot verify.
#    Edit the port-80 pagepocket.app block (leave it UNGATED for ACME):
#        server_name pagepocket.app app.pagepocket.app admin.pagepocket.app;
#    and add one redirect if next to the existing ones (certbot style):
#        if (\$host = admin.pagepocket.app) {
#            return 301 https://\$host\$request_uri;
#        }

# 5. cert expand (runbook §15b) — REPEAT ALL EXISTING -d NAMES: --expand sets
#    the complete SAN list; naming only the new host would drop the others.
sudo tar -czf /root/letsencrypt-backup-$TS.tgz /etc/letsencrypt /etc/nginx
sudo certbot certonly --nginx --cert-name pagepocket.app --expand \\
     -d pagepocket.app -d app.pagepocket.app -d admin.pagepocket.app

# 6. 443 site — house rule: repo nginx/ files are REFERENCE copies; copy the
#    directives into the host's site file per scripts/prod/nginx/site-admin-example.conf:
sudo cp $REPO_ROOT/scripts/prod/nginx/site-admin-example.conf /etc/nginx/sites-available/admin.pagepocket.app
sudo ${EDITOR:-nano} /etc/nginx/sites-available/admin.pagepocket.app   # review vs the host's real layout
sudo ln -sf /etc/nginx/sites-available/admin.pagepocket.app /etc/nginx/sites-enabled/admin.pagepocket.app

# 7. check + reload (fails safe: nginx -t gates the reload)
sudo nginx -t && sudo systemctl reload nginx

# 8. Cloudflare DNS (dashboard, user step — no API token on file): add a
#    PROXIED A/CNAME record  admin  ->  the same target as app./pagepocket
BUNDLE
log "==================== after the bundle ===================="
log "verify with the §18 probe matrix, then run scripts/prod/create-admin-db-user.sh"
log "(SELECT-only pagepocket_admin user; needs DB_PASSWORD_ADMIN written above)."
