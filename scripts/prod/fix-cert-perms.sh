#!/usr/bin/env bash
#
# fix-cert-perms.sh — host-side mTLS key protection (deploy-pipeline-hardening
# 7A.1 / D10, production-runtime "Private Key File Protection").
#
# Fixes the finding that every pagepocket/certs/*-key.pem on the host is 0644
# (world-readable) and ca-key.pem sits inside the directory that is bind-
# mounted read-only into every mTLS container. End state:
#
#   pagepocket/certs/                 -> 0750  root:pagepocket-certs
#   pagepocket/certs/*-key.pem        -> 0640  root:pagepocket-certs
#   pagepocket/certs/*.pem (non-key)  -> 0644  root:pagepocket-certs
#   ca-key.pem                        -> MOVED to /root/pagepocket-ca/ca-key.pem
#                                        0600 root:root (dir 0700 root:root)
#
# OWNERSHIP THINKING (documented per the task): non-key certs are 0644, i.e.
# world-readable — the group ownership on those files is therefore NOT what
# grants container access; it is applied for uniformity and so the files stay
# readable if certs are ever tightened to 0640 later. The access gate that
# actually matters is the DIRECTORY: 0750 root:pagepocket-certs grants
# group-execute (traverse) to group members only. Containers traverse it only
# if compose grants them the group:
#
#   >>> REQUIRED COMPANION CHANGE: every service that mounts certs/ needs
#   >>> group_add: ["10002"] in the prod compose (7A.2). Apply this script
#   >>> and the compose change TOGETHER and recreate the stack — applying
#   >>> this alone makes every mTLS container unable to read its certs.
#
# ca-key.pem leaves every container-mounted path (the spec's hard requirement);
# the cert-generation script reads it from the new location
# (pagepocket/generate-certs.sh, PAGEPOCKET_CA_KEY override) and fails loudly
# if it is absent.
#
# Usage:
#   fix-cert-perms.sh [--apply]        # default: DRY-RUN (prints every action)
#
# Dry-run is safe on any machine, needs no root, changes nothing, and prints
# the exact plan. --apply requires root (groupadd/chown/write to /root):
#   sudo ./scripts/prod/fix-cert-perms.sh --apply
#
# Exit codes: 0 plan printed / changes applied; 1 environment error
# (GID taken, group name/GID mismatch, certs dir missing, apply without root);
# 64 bad usage.
#
# After applying, verify (7A.4):
#   stat -c '%a %U:%G %n' pagepocket/certs pagepocket/certs/*-key.pem
#   sudo ls -la /root/pagepocket-ca/
#   docker compose ... up -d --force-recreate   # with group_add landed
#   # monolith: cd server && docker compose -f docker-compose.yml \
#   #     -f docker-compose.pagepocket.yml up -d --force-recreate app
#   # (the overlay carries the monolith's group_add + cert mounts)
#   # then: gateway<->service mTLS + backend health gate + monolith client cert

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

CERTS_DIR="${CERTS_DIR:-$REPO_ROOT/pagepocket/certs}"
GROUP_NAME="pagepocket-certs"
GROUP_GID=10002
CA_DIR="${PAGEPOCKET_CA_DIR:-/root/pagepocket-ca}"
CA_KEY_SRC="$CERTS_DIR/ca-key.pem"
CA_KEY_DEST="$CA_DIR/ca-key.pem"

APPLY=0
if [ $# -gt 0 ]; then
  [ "$1" = "--apply" ] || { echo "unknown argument: $1 (usage: fix-cert-perms.sh [--apply])" >&2; exit 64; }
  APPLY=1
fi

log() { printf '%s\n' "$*"; }

apply_perm() { # apply_perm MODE OWNER GROUP FILE — the executor behind run()
  chown "$2:$3" "$4"
  chmod "$1" "$4"
}

run() { # run DESCRIPTION CMD ARGS... — dry-run prints only, apply executes
  if [ "$APPLY" -eq 1 ]; then
    log "  + $1"
    "${@:2}"
  else
    log "  (dry-run) $1"
  fi
}

declare -a ACTIONS=()   # planned/executed changes
declare -a NOCHANGE=()  # already-correct / untouched items
record()    { ACTIONS+=("$1"); }
record_ok() { NOCHANGE+=("$1"); }

# ---------------------------------------------------------------------------
# Pre-flight
# ---------------------------------------------------------------------------
[ -d "$CERTS_DIR" ] || { echo "ERROR: certs directory not found: $CERTS_DIR" >&2; exit 1; }

if [ "$APPLY" -eq 1 ] && [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: --apply requires root (groupadd, chown root:..., writing $CA_DIR)." >&2
  echo "  Re-run as:  sudo $0 --apply" >&2
  echo "  (dry-run works without root:  $0)" >&2
  exit 1
fi

group_line="$(getent group "$GROUP_NAME" || true)"
gid_line="$(getent group "$GROUP_GID" || true)"

# The compose overlays pin group_add: ["10002"] — the name and the GID must
# land exactly, or containers lose access to their certs.
if [ -n "$gid_line" ] && [ "${gid_line%%:*}" != "$GROUP_NAME" ]; then
  echo "ERROR: GID $GROUP_GID is already taken by another group: $gid_line" >&2
  echo "  '$GROUP_NAME' needs this EXACT GID (compose group_add pins [\"$GROUP_GID\"])." >&2
  echo "  Free the GID, or change it in BOTH this script and every compose overlay that" >&2
  echo "  references it." >&2
  exit 1
fi
if [ -n "$group_line" ] && [ "$(getent group "$GROUP_NAME" | cut -d: -f3)" != "$GROUP_GID" ]; then
  echo "ERROR: group '$GROUP_NAME' exists with the WRONG GID: $group_line" >&2
  echo "  Expected GID $GROUP_GID (compose group_add pins it). Fix with:" >&2
  echo "    sudo groupmod -g $GROUP_GID $GROUP_NAME   # check the GID is free first" >&2
  exit 1
fi
GROUP_EXISTS=0
[ -n "$group_line" ] && GROUP_EXISTS=1

if [ ! -f "$CA_KEY_SRC" ] && [ ! -f "$CA_KEY_DEST" ]; then
  echo "ERROR: CA key not found at $CA_KEY_SRC (and none at $CA_KEY_DEST)." >&2
  echo "  Nothing to relocate — check the certs layout before applying." >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# Plan / apply
# ---------------------------------------------------------------------------
mode="DRY-RUN (no changes; re-run with --apply to execute)"
[ "$APPLY" -eq 1 ] && mode="APPLY"
log "fix-cert-perms.sh — $mode"
log "  certs dir : $CERTS_DIR"
log "  group     : $GROUP_NAME (fixed GID $GROUP_GID)"
log "  CA key to : $CA_KEY_DEST (0600 root:root)"
log ""

# 1. group -------------------------------------------------------------------
if [ "$GROUP_EXISTS" -eq 1 ]; then
  record_ok "group already exists: $(getent group "$GROUP_NAME")"
else
  record "groupadd -g $GROUP_GID $GROUP_NAME"
  run "create group $GROUP_NAME with fixed GID $GROUP_GID" groupadd -g "$GROUP_GID" "$GROUP_NAME"
fi

# 2. CA key OUT of the container-mounted directory ----------------------------
if [ -f "$CA_KEY_SRC" ]; then
  record "install -d -m 0700 -o root -g root $CA_DIR"
  run "create $CA_DIR (0700 root:root)" install -d -m 0700 -o root -g root "$CA_DIR"
  record "mv $CA_KEY_SRC $CA_KEY_DEST"
  run "move CA key out of the bind-mounted certs dir" mv "$CA_KEY_SRC" "$CA_KEY_DEST"
  record "chmod 0600 + chown root:root $CA_KEY_DEST"
  run "set $CA_KEY_DEST to 0600 root:root" apply_perm 0600 root root "$CA_KEY_DEST"
elif [ -f "$CA_KEY_DEST" ]; then
  cur="$(stat -c '%a %U:%G' "$CA_KEY_DEST")"
  if [ "$cur" = "600 root:root" ]; then
    record_ok "CA key already relocated: $CA_KEY_DEST ($cur)"
  else
    record "chmod 0600 + chown root:root $CA_KEY_DEST"
    run "fix relocated CA key (currently $cur, want 0600 root:root)" apply_perm 0600 root root "$CA_KEY_DEST"
  fi
fi
cur="$(stat -c '%a' "$CA_DIR" 2>/dev/null || true)"
if [ -d "$CA_DIR" ] && [ "$cur" != "700" ]; then
  record "chmod 0700 $CA_DIR"
  run "tighten CA dir $CA_DIR (currently ${cur:-?}, want 0700)" chmod 0700 "$CA_DIR"
fi

# 3. directory itself (+ any subdirectories) ----------------------------------
while IFS= read -r -d '' d; do
  cur="$(stat -c '%a %U:%G' "$d")"
  if [ "$cur" = "750 root:$GROUP_NAME" ]; then
    record_ok "dir already 0750 root:$GROUP_NAME: ${d#"$REPO_ROOT"/}"
  else
    record "chown root:$GROUP_NAME + chmod 0750 $d (currently $cur)"
    run "chown root:$GROUP_NAME + chmod 0750 $d (currently $cur)" apply_perm 0750 root "$GROUP_NAME" "$d"
  fi
done < <(find "$CERTS_DIR" -type d -print0)

# 4. keys 0640, certs 0644 -----------------------------------------------------
shopt -s nullglob
keys=("$CERTS_DIR"/*-key.pem)
shopt -u nullglob

for f in "${keys[@]}"; do
  case "$(basename "$f")" in ca-key.pem) continue ;; esac   # handled by the CA-relocation step above
  cur="$(stat -c '%a %U:%G' "$f")"
  if [ "$cur" = "640 root:$GROUP_NAME" ]; then
    record_ok "key already 0640 root:$GROUP_NAME: $(basename "$f")"
  else
    record "chown root:$GROUP_NAME + chmod 0640 $(basename "$f") (currently $cur)"
    run "chown root:$GROUP_NAME + chmod 0640 $f (currently $cur)" apply_perm 0640 root "$GROUP_NAME" "$f"
  fi
done

for f in "$CERTS_DIR"/*.pem; do
  [ -f "$f" ] || continue
  case "$(basename "$f")" in *-key.pem) continue ;; esac   # keys handled above
  cur="$(stat -c '%a %U:%G' "$f")"
  if [ "$cur" = "644 root:$GROUP_NAME" ]; then
    record_ok "cert already 0644 root:$GROUP_NAME: $(basename "$f")"
  else
    record "chown root:$GROUP_NAME + chmod 0644 $(basename "$f") (currently $cur)"
    run "chown root:$GROUP_NAME + chmod 0644 $f (currently $cur)" apply_perm 0644 root "$GROUP_NAME" "$f"
  fi
done

# Non-pem leftovers (e.g. *.csr, ca.srl): reported, not touched.
for f in "$CERTS_DIR"/*; do
  [ -f "$f" ] || continue
  case "$(basename "$f")" in *.pem) continue ;; esac
  record_ok "left untouched (not a .pem): $(basename "$f")"
done

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
log ""
log "=== summary ==="
if [ "${#ACTIONS[@]}" -gt 0 ]; then
  for a in "${ACTIONS[@]}"; do log "  CHANGE : $a"; done
fi
if [ "${#NOCHANGE[@]}" -gt 0 ]; then
  for a in "${NOCHANGE[@]}"; do log "  OK     : $a"; done
fi
if [ "${#ACTIONS[@]}" -eq 0 ]; then
  log "  nothing to change — all permissions already correct"
fi
log ""
log "REMINDER (7A.2/7A.4): this only fixes the host side. Every service mounting certs/"
log "needs group_add: [\"$GROUP_GID\"] in the prod compose, then recreate the stack and verify"
log "mTLS end-to-end (gateway<->service, monolith client cert, backend health gate)."
log "Cert rotation now reads the CA key from $CA_KEY_DEST (pagepocket/generate-certs.sh,"
log "env override PAGEPOCKET_CA_KEY)."
[ "$APPLY" -eq 0 ] && log "DRY-RUN ONLY — nothing was changed."
exit 0
