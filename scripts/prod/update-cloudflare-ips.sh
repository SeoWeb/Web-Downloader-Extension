#!/usr/bin/env bash
#
# update-cloudflare-ips.sh — regenerate the Cloudflare-only origin config
# (pagepocket-edge-and-share-fixes tasks 1.1 + 1.3; design D1/D2, capability
# `origin-access-control`).
#
# The production origin (nginx :443 on the host) must accept HTTP(S) ONLY from
# Cloudflare. This script fetches Cloudflare's published ranges, validates
# every line as a strict CIDR, and generates FOUR artifacts into a staging
# (temp) dir:
#
#   cloudflare-geo.conf     http{}-context map (install in conf.d/):
#                             geo $realip_remote_addr $from_cloudflare {
#                                 default 0;  <cidr> 1; ... }
#                           $realip_remote_addr is the ORIGINAL TCP peer, i.e.
#                           still the connecting address after the realip
#                           module has rewritten $remote_addr.
#   cloudflare-gate.conf    server{}-context: `if ($from_cloudflare = 0) {
#                           return 444; }` — include in EVERY public server{}.
#   cloudflare-realip.conf  one `set_real_ip_from <cidr>;` per range +
#                           `real_ip_header CF-Connecting-IP;
#                           real_ip_recursive on;`
#                           (so $remote_addr becomes the verified client)
#   cloudflare-ufw.sh       ufw firewall script restricting ports 80,443/tcp
#                           to the same ranges (ensures SSH :22 is open first,
#                           enables ufw). GENERATED ONLY — this script NEVER
#                           executes it; the operator reviews + runs it by
#                           hand per the runbook (§1b rollout order).
#
# WHY a geo gate and not allow/deny: realip rewrites $remote_addr BEFORE the
# access phase, so `allow <CF ranges>; deny all;` in the same server{} would
# test the VISITOR address and block everyone. The geo map keys on the
# pre-rewrite peer instead, so real_ip restoration and the Cloudflare-only
# gate coexist. (Alternative with no nginx involvement: the ufw script.)
#
# Default install paths (env-overridable, documented here by contract):
#   /etc/nginx/conf.d/cloudflare-geo.conf       (http{} — conf.d is included there)
#   /etc/nginx/snippets/cloudflare-gate.conf
#   /etc/nginx/snippets/cloudflare-realip.conf
#   /usr/local/sbin/cloudflare-ufw.sh      (installed by --apply, never run)
#
# Validation BEFORE anything is touched: `nginx -t` runs against a SYNTHETIC
# minimal config inside the staging dir that `include`s the generated files
# (geo at http level; realip + gate inside a server{}) — they are syntax- AND
# range-checked without involving the live config. A failed synthetic test exits non-zero with no change.
#
# Usage:
#   update-cloudflare-ips.sh               # DRY-RUN (default): fetch, validate,
#                                          # generate to staging, print diffs vs
#                                          # the installed copies; changes nothing
#   update-cloudflare-ips.sh --dry-run     # same, spelled out
#   sudo update-cloudflare-ips.sh --apply  # backup → atomic install → nginx -t on
#                                          # the FULL live config → reload ONLY on
#                                          # success; on ANY failure restore the
#                                          # backups, never reload, exit non-zero
#   update-cloudflare-ips.sh --help        # this header
#
# Behavior contract (spec scenario "Range list update is safe"): ANY failure —
# fetch, CIDR validation, synthetic nginx -t, install, live nginx -t, reload —
# exits non-zero AND leaves the live configuration unchanged (backups restored;
# `systemctl reload nginx` runs strictly LAST, after everything else succeeded).
#
# Exit codes: 0 success; 1 failure (fetch / validation / nginx / install /
# reload); 64 bad usage.
#
# Run weekly on the host by systemd (task 1.4's weekly refresh, installed by
# task 2.5): scripts/prod/systemd/cloudflare-ips-update.{service,timer}.
# Results land in the journal via `logger -t cloudflare-ips-update` — hook
# external alerting to that tag (the range files gate ALL web traffic).
#
# Env overrides (defaults shown):
#   NGINX_BIN=nginx                    SYSTEMCTL_BIN=systemctl
#   NGINX_SNIPPET_DIR=/etc/nginx/snippets
#   NGINX_CONFD_DIR=/etc/nginx/conf.d
#   UFW_INSTALL_PATH=/usr/local/sbin/cloudflare-ufw.sh
#   CF_IPS_V4_URL=https://www.cloudflare.com/ips-v4
#   CF_IPS_V6_URL=https://www.cloudflare.com/ips-v6
#   CURL_MAX_TIME=30
#   MIN_CF_RANGES_V4=10   MIN_CF_RANGES_V6=3
#   # ^ floor sanity: an EMPTY or truncated body that still passes CIDR
#   #   validation must never become a bare `deny all;` (that would lock out
#   #   100% of web traffic). Cloudflare currently publishes ~2x these floors.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

NGINX_BIN="${NGINX_BIN:-nginx}"
SYSTEMCTL_BIN="${SYSTEMCTL_BIN:-systemctl}"
NGINX_SNIPPET_DIR="${NGINX_SNIPPET_DIR:-/etc/nginx/snippets}"
NGINX_CONFD_DIR="${NGINX_CONFD_DIR:-/etc/nginx/conf.d}"
UFW_INSTALL_PATH="${UFW_INSTALL_PATH:-/usr/local/sbin/cloudflare-ufw.sh}"
CF_IPS_V4_URL="${CF_IPS_V4_URL:-https://www.cloudflare.com/ips-v4}"
CF_IPS_V6_URL="${CF_IPS_V6_URL:-https://www.cloudflare.com/ips-v6}"
CURL_MAX_TIME="${CURL_MAX_TIME:-30}"
MIN_CF_RANGES_V4="${MIN_CF_RANGES_V4:-10}"
MIN_CF_RANGES_V6="${MIN_CF_RANGES_V6:-3}"

GEO_CONF="cloudflare-geo.conf"
GATE_CONF="cloudflare-gate.conf"
REALIP_CONF="cloudflare-realip.conf"
UFW_SCRIPT="cloudflare-ufw.sh"
TAG="cloudflare-ips-update"

log()  { printf '%s\n' "$*"; }
syslog_err()  { logger -t "$TAG" -p err "$1" 2>/dev/null || true; }
syslog_info() { logger -t "$TAG" -p info "$1" 2>/dev/null || true; }
die() { printf 'ERROR: %s\n' "$*" >&2; syslog_err "$*"; exit 1; }

# --- usage -------------------------------------------------------------------
case "${1-}" in
  ""|--dry-run) APPLY=0 ;;
  --apply)      APPLY=1 ;;
  -h|--help)
    # exit-pattern FIRST: the sub() below mutates $0, and an exit-pattern
    # evaluated after it would see the stripped line and stop too early.
    awk 'NR > 1 && !/^#/ { exit } NR > 1 && /^#/ { sub(/^#[ ]?/, ""); print }' "$0"
    exit 0
    ;;
  *) echo "unknown argument: $1 (usage: update-cloudflare-ips.sh [--apply]|--help)" >&2; exit 64 ;;
esac

# --- staging -----------------------------------------------------------------
STAGING="$(mktemp -d "${TMPDIR:-/tmp}/cloudflare-ips.XXXXXX")"
trap 'rm -rf -- "$STAGING"' EXIT

# --- pre-flight --------------------------------------------------------------
need() { command -v "$1" >/dev/null 2>&1 || die "required command not found: $1"; }
need curl
need python3
need diff
# The synthetic `nginx -t` validation is mandatory — no nginx binary, no run.
command -v "$NGINX_BIN" >/dev/null 2>&1 \
  || die "nginx not found ('$NGINX_BIN'): the mandatory synthetic nginx -t validation cannot run (set NGINX_BIN if nginx is not on PATH)"

if [ "$APPLY" -eq 1 ]; then
  [ "$(id -u)" -eq 0 ] \
    || die "--apply requires root (writes $NGINX_CONFD_DIR + $NGINX_SNIPPET_DIR + $UFW_INSTALL_PATH, runs nginx -t, reloads nginx). Re-run as: sudo $0 --apply   (dry-run needs no root: $0)"
  command -v "$SYSTEMCTL_BIN" >/dev/null 2>&1 \
    || die "required command not found: $SYSTEMCTL_BIN (--apply reloads nginx via systemctl)"
  # Gate BEFORE touching anything: if the live config already fails nginx -t,
  # backup/restore semantics get ambiguous — stop here instead.
  if ! "$NGINX_BIN" -t >"$STAGING/live-nginx-t-preflight.log" 2>&1; then
    sed 's/^/  /' "$STAGING/live-nginx-t-preflight.log" >&2
    die "live 'nginx -t' already fails BEFORE any change — fix the existing config first (nothing was modified)"
  fi
fi

mode="DRY-RUN (no changes; re-run with --apply to install + reload)"
[ "$APPLY" -eq 1 ] && mode="APPLY"
log "update-cloudflare-ips.sh — $mode"
log "  install targets:"
log "    $NGINX_CONFD_DIR/$GEO_CONF"
log "    $NGINX_SNIPPET_DIR/$GATE_CONF"
log "    $NGINX_SNIPPET_DIR/$REALIP_CONF"
log "    $UFW_INSTALL_PATH        (installed by --apply, NEVER executed here)"
log ""

# --- fetch (any failure = abort) ---------------------------------------------
fetch() { # fetch URL OUT_FILE LABEL
  if ! curl -fsS --max-time "$CURL_MAX_TIME" -o "$2" "$1"; then
    die "fetch FAILED: $1 (curl -fsS --max-time $CURL_MAX_TIME) — refusing to generate anything from a partial/failed fetch"
  fi
}
log "fetching Cloudflare range lists ..."
fetch "$CF_IPS_V4_URL" "$STAGING/ips-v4.raw" "ips-v4"
fetch "$CF_IPS_V6_URL" "$STAGING/ips-v6.raw" "ips-v6"

# --- validate every line as a strict CIDR (empty/garbage line = abort) -------
validate() { # validate RAW_FILE OUT_FILE VERSION_LABEL SOURCE_LABEL
  local rc=0 n=0
  python3 - "$1" "$3" "$2" <<'PY' || rc=$?
import ipaddress
import sys

src, want_ver, out_path = sys.argv[1], int(sys.argv[2]), sys.argv[3]
with open(src, encoding="utf-8") as fh:
    lines = fh.read().splitlines()

errors: list[str] = []
ranges: list[str] = []
for lineno, raw_line in enumerate(lines, 1):
    line = raw_line.strip()
    if not line:
        errors.append(
            f"  line {lineno}: EMPTY line (Cloudflare publishes exactly one CIDR "
            "per line — refusing to guess what a blank line means)"
        )
        continue
    try:
        net = ipaddress.ip_network(line, strict=True)
    except ValueError as exc:
        errors.append(f"  line {lineno}: not a proper CIDR: {line!r} ({exc})")
        continue
    if net.version != want_ver:
        errors.append(f"  line {lineno}: {line} is IPv{net.version}, expected IPv{want_ver}")
        continue
    ranges.append(str(net))

if errors:
    sys.stderr.write(f"validation FAILED for {src} — {len(errors)} bad line(s):\n")
    sys.stderr.write("\n".join(errors) + "\n")
    sys.exit(1)
if not ranges:
    sys.stderr.write(f"validation FAILED for {src}: zero valid ranges\n")
    sys.exit(1)
with open(out_path, "w", encoding="utf-8") as fh:
    fh.write("\n".join(ranges) + "\n")
print(f"  {src}: {len(ranges)} valid IPv{want_ver} ranges (strict CIDR)")
PY
  [ "$rc" -eq 0 ] || die "CIDR validation failed for $4 — no artifact will be generated"
  n="$(wc -l < "$2")"
  case "$3" in
    4) [ "$n" -ge "$MIN_CF_RANGES_V4" ] \
      || die "$4: only $n valid IPv4 ranges (floor $MIN_CF_RANGES_V4) — an empty/truncated list must never become a bare 'deny all;' that locks out all traffic" ;;
    6) [ "$n" -ge "$MIN_CF_RANGES_V6" ] \
      || die "$4: only $n valid IPv6 ranges (floor $MIN_CF_RANGES_V6) — an empty/truncated list must never become a bare 'deny all;' that locks out all traffic" ;;
  esac
}
log "validating ..."
validate "$STAGING/ips-v4.raw" "$STAGING/ips-v4.validated" 4 "ips-v4 ($CF_IPS_V4_URL)"
validate "$STAGING/ips-v6.raw" "$STAGING/ips-v6.validated" 6 "ips-v6 ($CF_IPS_V6_URL)"

# --- generate the three artifacts --------------------------------------------
GEN_NOTE="# GENERATED by scripts/prod/update-cloudflare-ips.sh at $(date -u '+%Y-%m-%d %H:%M:%S UTC') — DO NOT EDIT; re-run the generator (weekly: cloudflare-ips-update.timer)."

# (a) http{}-level geo map keyed on the ORIGINAL peer address.
{
  echo "$GEN_NOTE"
  echo "# Source: $CF_IPS_V4_URL + $CF_IPS_V6_URL (each line strict-CIDR validated)."
  echo "# http{} context ONLY (conf.d/ is included there). \$realip_remote_addr is the"
  echo "# TCP peer BEFORE realip rewrote \$remote_addr, so this stays correct when"
  echo "# cloudflare-realip.conf is active in the same server{}."
  echo "geo \$realip_remote_addr \$from_cloudflare {"
  echo "    default 0;"
  while IFS= read -r cidr; do printf '    %s 1;\n' "$cidr"; done < "$STAGING/ips-v4.validated"
  while IFS= read -r cidr; do printf '    %s 1;\n' "$cidr"; done < "$STAGING/ips-v6.validated"
  echo "}"
} > "$STAGING/$GEO_CONF"

# (a2) server{}-level gate.
{
  echo "$GEN_NOTE"
  echo "# Include inside EVERY public server{} block (pagepocket.app, app.pagepocket.app,"
  echo "# server.pagepocket.app) AFTER cloudflare-realip.conf. Requires the geo map in"
  echo "# conf.d/$GEO_CONF. 444 = close the connection without a response."
  echo "if (\$from_cloudflare = 0) {"
  echo "    return 444;"
  echo "}"
} > "$STAGING/$GATE_CONF"

# (b) nginx real-IP restoration: trust CF-Connecting-IP only from CF ranges.
{
  echo "$GEN_NOTE"
  echo "# Restore the real client address from Cloudflare's CF-Connecting-IP, but ONLY for"
  echo "# connections from Cloudflare ranges — after this, \$remote_addr IS the verified"
  echo "# client, and scripts/prod/nginx/header-overwrites.conf propagates it upstream."
  echo "# Include once per public server{} block (or once at http{} level). Do NOT pair"
  echo "# it with allow/deny in the same server{} — use the geo gate (cloudflare-gate.conf)."
  while IFS= read -r cidr; do printf 'set_real_ip_from %s;\n' "$cidr"; done < "$STAGING/ips-v4.validated"
  while IFS= read -r cidr; do printf 'set_real_ip_from %s;\n' "$cidr"; done < "$STAGING/ips-v6.validated"
  echo "real_ip_header CF-Connecting-IP;"
  echo "real_ip_recursive on;"
} > "$STAGING/$REALIP_CONF"

# (c) ufw firewall script: 80,443/tcp Cloudflare-only (task 1.3). Generated
# here, installed by --apply, EXECUTED only by the operator by hand.
{
  cat <<'UFW_HDR'
#!/usr/bin/env bash
# GENERATED by scripts/prod/update-cloudflare-ips.sh — DO NOT EDIT; re-run the
# generator instead (weekly: cloudflare-ips-update.timer refreshes this file).
#
# Host firewall: ports 80,443/tcp accept ONLY Cloudflare (origin-access-control
# task 1.3 / design D1 layer 3). Review + run BY HAND as root, AFTER the nginx
# rollout is verified — no automation ever executes this script (runbook §1b
# rollout order step "firewall"; verify your SSH session survives before
# disconnecting).
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "ERROR: run with sudo" >&2; exit 1; }

# 1. SSH safety FIRST: pin :22 open before anything restrictive runs
#    (key-only access per the runbook; the explicit allow is idempotent).
ufw allow 22/tcp comment 'SSH - pinned open before CF-only web rules'

# 2. Delete stale rules from the previous run (both comment variants — ufw
#    releases differ on whether delete matches a commented rule), then re-add
#    the current ranges. Idempotent: safe to re-run any time.
while IFS= read -r cidr; do
  [ -n "$cidr" ] || continue
  ufw delete allow from "$cidr" to any port 80,443 proto tcp >/dev/null 2>&1 || true
  ufw delete allow from "$cidr" to any port 80,443 proto tcp comment 'cloudflare-web' >/dev/null 2>&1 || true
  ufw allow from "$cidr" to any port 80,443 proto tcp comment 'cloudflare-web'
done <<'__CF_RANGES__'
UFW_HDR
  cat "$STAGING/ips-v4.validated" "$STAGING/ips-v6.validated"
  cat <<'UFW_FTR'
__CF_RANGES__

# 3. Enable the firewall (idempotent; --force skips the interactive prompt).
ufw --force enable

# 4. Airtight catch-all deny for the web ports, placed AFTER the allows (ufw
#    evaluates first-match): even if the default incoming policy is ever
#    relaxed to allow, 80/443 stay Cloudflare-only.
ufw delete deny from any to any port 80,443 proto tcp >/dev/null 2>&1 || true
ufw deny from any to any port 80,443 proto tcp comment 'web-cf-only-catchall-deny'

echo
echo "=== ufw status (verify: SSH 22 allowed; 80/443 only via cloudflare-web rules) ==="
ufw status verbose
UFW_FTR
} > "$STAGING/$UFW_SCRIPT"
chmod 0755 "$STAGING/$UFW_SCRIPT"

# --- synthetic nginx -t over the generated files (mandatory, always) ---------
log "validating generated nginx files with 'nginx -t' (synthetic config — live config untouched) ..."
TEST_CONF="$STAGING/nginx-synthetic.conf"
{
  echo "error_log $STAGING/nginx-test-error.log;"
  echo "pid $STAGING/nginx-test.pid;"
  echo "events { worker_connections 16; }"
  echo "http {"
  echo "    access_log off;"
  echo "    include $STAGING/$GEO_CONF;"
  echo "    server {"
  echo "        listen 127.0.0.1:18443;"
  echo "        include $STAGING/$REALIP_CONF;"
  echo "        include $STAGING/$GATE_CONF;"
  echo "        return 204;"
  echo "    }"
  echo "}"
} > "$TEST_CONF"
if ! NGINX_T_OUT="$("$NGINX_BIN" -t -c "$TEST_CONF" 2>&1)"; then
  printf '%s\n' "$NGINX_T_OUT" >&2
  die "nginx -t FAILED on the synthetic config that includes the generated files — no change was made"
fi
printf '%s\n' "$NGINX_T_OUT" | sed 's/^/  /'

# --- dry-run: diff against the installed copies ------------------------------
print_diff() { # print_diff INSTALLED_PATH STAGED_PATH LABEL
  if [ ! -e "$1" ]; then
    log "--- $3: NOT INSTALLED YET ($1) — full staged content:"
    sed 's/^/    /' "$2"
  else
    log "--- $3 diff (installed $1 vs staged):"
    diff -u --label "installed/$3" --label "staged/$3" "$1" "$2" || true
  fi
}

if [ "$APPLY" -eq 0 ]; then
  log ""
  log "=== DRY-RUN result (staging dir $STAGING is temp — diffs below are the record) ==="
  print_diff "$NGINX_CONFD_DIR/$GEO_CONF" "$STAGING/$GEO_CONF" "$GEO_CONF"
  print_diff "$NGINX_SNIPPET_DIR/$GATE_CONF" "$STAGING/$GATE_CONF" "$GATE_CONF"
  print_diff "$NGINX_SNIPPET_DIR/$REALIP_CONF" "$STAGING/$REALIP_CONF" "$REALIP_CONF"
  print_diff "$UFW_INSTALL_PATH" "$STAGING/$UFW_SCRIPT" "$UFW_SCRIPT"
  log ""
  log "Next steps (runbook §1b):"
  log "  sudo $0 --apply                  # backup → install → live nginx -t → reload (only on success)"
  log "  sudo bash $UFW_INSTALL_PATH      # firewall — review first, run AFTER nginx verification"
  syslog_info "dry-run OK: ranges fetched + validated; no changes made"
  exit 0
fi

# --- apply: backup → atomic install → live nginx -t → reload (last) ----------
# NOTE on set -e: these helpers run inside `if apply_sequence`, where bash
# SUSPENDS errexit — so every fallible command is checked explicitly and each
# helper returns 1 on the first failure. Nothing relies on implicit exits here.

TS="$(date +%Y%m%d_%H%M%S)"

declare -a DESTS=() MODES=() SRCS=() BACKUPS=() TMPS=()

# Three phases so the live files change in ONE short burst of same-directory
# renames (each atomic), never interleaved with slow work:
#   1. prepare: copy every new file to <dest>.tmp.$$ in its destination dir
#      (same filesystem → rename is atomic) and back up the existing files;
#   2. swap: rename all tmp files into place back-to-back;
#   3. verify with the FULL live `nginx -t`; only then install ufw + reload.
# Any failure → restore_all puts every backup back (or removes new files).
add_target() { # add_target SRC DEST MODE
  SRCS+=("$1"); DESTS+=("$2"); MODES+=("$3"); TMPS+=("${2}.tmp.$$"); BACKUPS+=("")
}

prepare_all() {
  local i
  for i in "${!DESTS[@]}"; do
    if ! mkdir -p -- "$(dirname -- "${DESTS[$i]}")"; then log "  cannot create dir for ${DESTS[$i]}"; return 1; fi
    if ! cp -- "${SRCS[$i]}" "${TMPS[$i]}" || ! chmod "${MODES[$i]}" "${TMPS[$i]}"; then
      log "  prepare FAILED: ${DESTS[$i]}"; return 1
    fi
    if [ -e "${DESTS[$i]}" ]; then
      local bak="${DESTS[$i]}.bak-$TS"
      if ! cp -p -- "${DESTS[$i]}" "$bak"; then log "  backup FAILED: ${DESTS[$i]}"; return 1; fi
      BACKUPS[$i]="$bak"
      log "  backup  : ${DESTS[$i]} -> $bak"
    fi
  done
}

swap_all() {
  local i
  for i in "${!DESTS[@]}"; do
    if ! mv -f -- "${TMPS[$i]}" "${DESTS[$i]}"; then log "  install FAILED: ${DESTS[$i]}"; return 1; fi
    log "  installed: ${DESTS[$i]}"
  done
}

restore_all() {
  local i
  for i in "${!DESTS[@]}"; do
    rm -f -- "${TMPS[$i]}"
    if [ -n "${BACKUPS[$i]}" ] && [ -e "${BACKUPS[$i]}" ]; then
      if mv -f -- "${BACKUPS[$i]}" "${DESTS[$i]}"; then
        log "  restored : ${DESTS[$i]} (from ${BACKUPS[$i]})"
      else
        log "  RESTORE FAILED for ${DESTS[$i]} — backup still at ${BACKUPS[$i]}, fix by hand"
      fi
    else
      rm -f -- "${DESTS[$i]}"
      log "  removed  : ${DESTS[$i]} (newly-installed file, no previous version existed)"
    fi
  done
}

apply_sequence() {
  add_target "$STAGING/$GEO_CONF"    "$NGINX_CONFD_DIR/$GEO_CONF"      0644
  add_target "$STAGING/$GATE_CONF"   "$NGINX_SNIPPET_DIR/$GATE_CONF"   0644
  add_target "$STAGING/$REALIP_CONF" "$NGINX_SNIPPET_DIR/$REALIP_CONF" 0644
  add_target "$STAGING/$UFW_SCRIPT"  "$UFW_INSTALL_PATH"               0755
  prepare_all || return 1
  swap_all || return 1
  # Full LIVE config test with the new files in place — strictly before reload.
  if ! "$NGINX_BIN" -t >"$STAGING/live-nginx-t.log" 2>&1; then
    sed 's/^/  /' "$STAGING/live-nginx-t.log" >&2
    log "  live 'nginx -t' FAILED with the new files installed"
    return 1
  fi
  log "  live nginx -t: OK (full config incl. the new files)"
  log "  ufw script installed but NOT run — review + execute by hand (runbook §1b)"
  # Reload is the ONLY live-affecting step — it runs strictly last.
  if ! "$SYSTEMCTL_BIN" reload nginx; then
    log "  'systemctl reload nginx' FAILED (old config is still what nginx loaded)"
    return 1
  fi
  log "  nginx reloaded with the new Cloudflare ranges"
  if [ -e "$NGINX_SNIPPET_DIR/cloudflare-allow.conf" ]; then
    log "  NOTE: legacy $NGINX_SNIPPET_DIR/cloudflare-allow.conf still exists. It is no longer"
    log "        generated; if any server{} still includes it TOGETHER with realip it blocks"
    log "        everyone — replace that include with cloudflare-gate.conf (runbook §1b)."
  fi
  return 0
}

log ""
log "=== APPLY: backup → atomic install → live nginx -t → reload ==="
N4="$(wc -l < "$STAGING/ips-v4.validated")"
N6="$(wc -l < "$STAGING/ips-v6.validated")"

if apply_sequence; then
  syslog_info "OK: Cloudflare ranges refreshed ($N4 IPv4 + $N6 IPv6); nginx reloaded; ufw script refreshed at $UFW_INSTALL_PATH (not run)"
  log ""
  log "=== done: $N4 IPv4 + $N6 IPv6 ranges installed, nginx reloaded ==="
  log "Now run the §1b probes (direct-origin + spoof) and record them in the runbook:"
  log "  curl -sk --resolve pagepocket.app:443:<origin-ip> https://pagepocket.app/  # expect refused/403/444/TLS failure"
  exit 0
fi

log ""
log "APPLY FAILED — restoring backups (live config must stay unchanged; nginx NOT reloaded)"
restore_all
if "$NGINX_BIN" -t >"$STAGING/restored-nginx-t.log" 2>&1; then
  log "post-restore 'nginx -t': OK (disk matches what nginx has loaded)"
else
  sed 's/^/  /' "$STAGING/restored-nginx-t.log" >&2
  syslog_err "post-restore 'nginx -t' FAILED — the restored config does not parse; operator action required"
  log "post-restore 'nginx -t' FAILED — INSPECT $NGINX_SNIPPET_DIR IMMEDIATELY (see log above)" >&2
fi
die "apply failed — backups restored, nginx NOT reloaded (live config unchanged)"
