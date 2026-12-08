#!/usr/bin/env bash
#
# frontend-health.sh — three-probe health check for the production Next.js
# frontend (deploy-pipeline-hardening 0.3 / D2's probe set).
#
# Probes (all against 127.0.0.1:3000 — nginx is the only public entry):
#   (a) GET /            -> any 2xx/3xx (server answers at all)
#   (b) GET /login       -> 200 AND body contains the SSR marker ">Sign in</a>"
#                           (the SAME marker, check and grep flags as the deploy
#                           workflow's health_frontend gate in deploy.yml — keep
#                           the two in sync)
#                           — the marketing nav's /login anchor inner text.
#                           The login FORM itself is a "use client" component
#                           inside <Suspense>: its strings ("Welcome back to
#                           PagePocket", "Email", "Password") never appear in
#                           served HTML (verified against the freshly built
#                           pagepocket/frontend/.next/server/app/login.html —
#                           only the marketing shell + nav are server-rendered).
#                           If the header renames "Sign in", this probe fails
#                           VISIBLY and the marker must be updated here.
#                           Catches a running-but-broken Next runtime that a
#                           cached static / would hide.
#   (c) GET /api/session -> 200 AND JSON body has an "authenticated" key
#                           (Next route handler, src/app/api/session/route.ts).
#                           Note: the GET handler decodes the session cookie
#                           locally and answers {"authenticated":false} without
#                           one — it proves the Node server + route handlers
#                           work; gateway reachability is gated separately by
#                           the backend deploy's /api/v1/health poll.
#
# On ANY failure:
#   - log one clear error line:  logger -t pagepocket-frontend-health -p err
#   - restart the unit ONCE:     systemctl restart pagepocket-frontend
#     (the service runs as User=siim from the ROOT-OWNED installed copy
#     /usr/local/sbin/pagepocket-frontend-health; the restart goes through
#     `sudo -n systemctl restart pagepocket-frontend`, covered by the narrow
#     /etc/sudoers.d/pagepocket-frontend rule the deploy workflow also uses.
#     When run as root the sudo is skipped.)
#   - exit 1 (the failing unit run is visible to the timer/journal)
# On success: log one info line via logger (journal evidence for the
# post-boot requirement) and exit 0. Silence was considered; the info line
# makes `journalctl -t pagepocket-frontend-health` self-explanatory.
#
# Run by pagepocket-frontend-health.timer (every 2 min, OnBootSec=2min).

set -euo pipefail

BASE_URL="${FRONTEND_HEALTH_BASE_URL:-http://127.0.0.1:3000}"
# SSR emits the nav anchor exactly as: href="/login">Sign in</a>. Matching
# ">Sign in</a>" (not the full tag) stays robust if attributes around the
# anchor churn; the </a> requirement rules out non-anchor "Sign in" text.
LOGIN_MARKER='>Sign in</a>'
CURL_TIMEOUT=5
UNIT="pagepocket-frontend"
TAG="pagepocket-frontend-health"

PROBE_CODE=""
PROBE_BODY=""

declare -a FAILURES=()
RESTARTED=0

fail() { FAILURES+=("$1"); }

# restart_unit: root restarts directly; any other user needs the narrow
# NOPASSWD sudoers rule (non-interactive: never hang on a password prompt).
restart_unit() {
  if [ "$(id -u)" -eq 0 ]; then systemctl restart "$UNIT"; else sudo -n systemctl restart "$UNIT"; fi
}

# --- unit-active guard -------------------------------------------------------
# 2026-12-08 incident: a manually restored nohup next-server (old seed build)
# grabbed :3000 while the unit sat in an EADDRINUSE restart-loop — every
# probe PASSED against the stray process, so a probes-only check never
# noticed the supervisor was down. Probes verify the SITE; this verifies
# the UNIT (production-runtime spec: "Deploy uses the unit" / ad-hoc
# process management must not take over).
if ! systemctl is-active --quiet "$UNIT"; then
  logger -t "$TAG" -p err "${UNIT} unit is NOT active while ${BASE_URL} may answer — stray/ad-hoc server suspected on the port; restarting ${UNIT} once"
  restart_unit || logger -t "$TAG" -p err "systemctl restart ${UNIT} FAILED — operator action required"
  RESTARTED=1
  fail "${UNIT} unit not active (restart issued; probes below report the resulting state)"
fi

# fetch URL -> sets PROBE_CODE (may be 000/empty on connection failure) and
# PROBE_BODY; one curl per probe, bounded by --max-time. Returns non-zero on
# curl-level failure (still fills PROBE_CODE when a status was received).
fetch() {
  local url="$1" body_file rc
  body_file="$(mktemp)"
  PROBE_CODE="$(curl -sS -o "$body_file" --max-time "$CURL_TIMEOUT" -w '%{http_code}' "$url" 2>/dev/null)" && rc=0 || rc=$?
  PROBE_BODY="$(cat "$body_file" 2>/dev/null || true)"
  rm -f "$body_file"
  return "$rc"
}

# --- (a) GET / -> 2xx/3xx ---------------------------------------------------
fetch "$BASE_URL/" || true
if [[ ! "$PROBE_CODE" =~ ^[23][0-9][0-9]$ ]]; then
  fail "(a) GET / answered '${PROBE_CODE:-<no response>}' (want 2xx/3xx) on $BASE_URL/"
fi

# --- (b) GET /login -> 200 with expected marker ------------------------------
fetch "$BASE_URL/login" || true
if [[ "$PROBE_CODE" != "200" ]]; then
  fail "(b) GET /login answered '${PROBE_CODE:-<no response>}' (want 200) on $BASE_URL/login"
elif ! grep -qF -- "$LOGIN_MARKER" <<<"$PROBE_BODY"; then
  fail "(b) GET /login is 200 but marker '$LOGIN_MARKER' missing (broken SSR render?)"
fi

# --- (c) GET /api/session -> 200 JSON with an `authenticated` key ------------
fetch "$BASE_URL/api/session" || true
if [[ "$PROBE_CODE" != "200" ]]; then
  fail "(c) GET /api/session answered '${PROBE_CODE:-<no response>}' (want 200; route handler error / connection refused?)"
elif ! grep -q '"authenticated"' <<<"$PROBE_BODY"; then
  fail "(c) GET /api/session is 200 but body has no \"authenticated\" key: ${PROBE_BODY:0:120}"
fi

# --- result ------------------------------------------------------------------
if [ "${#FAILURES[@]}" -eq 0 ]; then
  logger -t "$TAG" -p info "OK: all 3 probes passed on ${BASE_URL} (/, /login marker, /api/session)"
  exit 0
fi

# One restart ONCE per failed run (regardless of how many probes failed),
# then fail — Restart=always + the next 2-min tick cover a restart that
# itself comes up broken.
if [ "$RESTARTED" -eq 1 ]; then
  logger -t "$TAG" -p err "FRONTEND UNHEALTHY on ${BASE_URL}: ${FAILURES[*]} — unit already restarted this run"
else
  logger -t "$TAG" -p err "FRONTEND UNHEALTHY on ${BASE_URL}: ${FAILURES[*]} — restarting ${UNIT} once"
  if ! restart_unit; then
    logger -t "$TAG" -p err "systemctl restart ${UNIT} FAILED — operator action required"
  fi
fi
exit 1
