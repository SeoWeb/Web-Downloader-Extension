#!/usr/bin/env bash
#
# install-root-scripts.sh — install ROOT-OWNED copies of the scripts that
# systemd runs, plus their units (run with sudo).
#
# Why: pagepocket-frontend-health.service / cloudflare-ips-update.service used
# to ExecStart scripts inside the siim-owned git checkout. Anyone who can
# write that checkout (the deploy user, a compromised CI key) could then get
# root. The units now exec fixed root:root 0755 copies under /usr/local/sbin:
#
#   scripts/prod/frontend-health.sh      -> /usr/local/sbin/pagepocket-frontend-health
#   scripts/prod/update-cloudflare-ips.sh-> /usr/local/sbin/update-cloudflare-ips
#   scripts/prod/monolith-health-check.sh -> /usr/local/sbin/pagepocket-monolith-health
#
# Re-run after ANY change to those three scripts or the units (the installed
# copies do not follow the checkout — that is the point). REVIEW the diff
# first: this copies whatever is in the checkout, with root's blessing.
#
# Usage:
#   sudo scripts/prod/install-root-scripts.sh            # install scripts + units, daemon-reload
#   sudo scripts/prod/install-root-scripts.sh --enable   # ... and enable --now both timers
#   scripts/prod/install-root-scripts.sh --help
#
# Refuses to run with uncommitted changes to the two scripts/units (install
# what was reviewed and committed). Override: ALLOW_DIRTY=1.
#
# Also verifies /etc/sudoers.d/pagepocket-frontend exists and passes visudo -c:
# the health unit runs as siim and restarts the frontend via
# `sudo -n systemctl restart pagepocket-frontend` (see the health unit header
# for the exact rule). It does NOT create the sudoers file.

set -euo pipefail

case "${1-}" in
  -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
  ""|--enable) ENABLE=0; [ "${1-}" = "--enable" ] && ENABLE=1 ;;
  *) echo "unknown argument: $1" >&2; exit 64 ;;
esac

[ "$(id -u)" -eq 0 ] || { echo "ERROR: run with sudo" >&2; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
UNIT_SRC="$SCRIPT_DIR/systemd"
SBIN=/usr/local/sbin
UNIT_DST=/etc/systemd/system

FILES=(
  "$SCRIPT_DIR/frontend-health.sh"
  "$SCRIPT_DIR/update-cloudflare-ips.sh"
  "$SCRIPT_DIR/monolith-health-check.sh"
  "$UNIT_SRC/pagepocket-frontend-health.service"
  "$UNIT_SRC/pagepocket-frontend-health.timer"
  "$UNIT_SRC/cloudflare-ips-update.service"
  "$UNIT_SRC/cloudflare-ips-update.timer"
  "$UNIT_SRC/pagepocket-monolith-health.service"
  "$UNIT_SRC/pagepocket-monolith-health.timer"
)
for f in "${FILES[@]}"; do [ -f "$f" ] || { echo "ERROR: missing $f" >&2; exit 1; }; done

if [ "${ALLOW_DIRTY:-0}" != "1" ] && command -v git >/dev/null 2>&1; then
  # root running git in a siim-owned repo: be explicit about safe.directory
  dirty="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" status --porcelain -- "${FILES[@]}" 2>/dev/null || true)"
  if [ -n "$dirty" ]; then
    echo "ERROR: uncommitted changes in files about to be installed as root:" >&2
    echo "$dirty" >&2
    echo "Commit/review them or re-run with ALLOW_DIRTY=1." >&2
    exit 1
  fi
fi

# ExecStart targets must be the installed copies, not the checkout.
grep -q '^ExecStart=/usr/local/sbin/pagepocket-frontend-health$' "$UNIT_SRC/pagepocket-frontend-health.service" \
  || { echo "ERROR: health unit does not ExecStart the installed copy" >&2; exit 1; }
grep -q '^ExecStart=/usr/local/sbin/update-cloudflare-ips --apply$' "$UNIT_SRC/cloudflare-ips-update.service" \
  || { echo "ERROR: cloudflare unit does not ExecStart the installed copy" >&2; exit 1; }
grep -q '^ExecStart=/usr/local/sbin/pagepocket-monolith-health$' "$UNIT_SRC/pagepocket-monolith-health.service" \
  || { echo "ERROR: monolith health unit does not ExecStart the installed copy" >&2; exit 1; }

install -d -o root -g root -m 0755 "$SBIN"
install -o root -g root -m 0755 "$SCRIPT_DIR/frontend-health.sh"      "$SBIN/pagepocket-frontend-health"
install -o root -g root -m 0755 "$SCRIPT_DIR/update-cloudflare-ips.sh" "$SBIN/update-cloudflare-ips"
install -o root -g root -m 0755 "$SCRIPT_DIR/monolith-health-check.sh" "$SBIN/pagepocket-monolith-health"
for u in pagepocket-frontend-health.service pagepocket-frontend-health.timer \
         cloudflare-ips-update.service cloudflare-ips-update.timer \
         pagepocket-monolith-health.service pagepocket-monolith-health.timer; do
  install -o root -g root -m 0644 "$UNIT_SRC/$u" "$UNIT_DST/$u"
done
systemctl daemon-reload
echo "installed:"
ls -l "$SBIN/pagepocket-frontend-health" "$SBIN/update-cloudflare-ips" "$SBIN/pagepocket-monolith-health"

SUDOERS=/etc/sudoers.d/pagepocket-frontend
if [ -f "$SUDOERS" ]; then
  if visudo -cf "$SUDOERS" >/dev/null; then
    echo "sudoers: $SUDOERS present and valid"
  else
    echo "WARNING: $SUDOERS fails visudo -c — the health unit's restart will not work" >&2
  fi
else
  echo "WARNING: $SUDOERS missing — create it (rule text in the health unit header) or the" >&2
  echo "         health unit (User=siim) cannot restart the frontend and the deploy's sudo restart fails." >&2
fi

if [ "$ENABLE" -eq 1 ]; then
  systemctl enable --now pagepocket-frontend-health.timer cloudflare-ips-update.timer pagepocket-monolith-health.timer
  systemctl list-timers pagepocket-frontend-health.timer cloudflare-ips-update.timer pagepocket-monolith-health.timer --no-pager
else
  echo "timers NOT (re-)enabled; to enable: systemctl enable --now pagepocket-frontend-health.timer cloudflare-ips-update.timer pagepocket-monolith-health.timer"
fi
