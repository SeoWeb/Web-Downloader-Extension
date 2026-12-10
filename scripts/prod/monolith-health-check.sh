#!/usr/bin/env bash
#
# monolith-health-check.sh — health check for the production API monolith
# (docker compose container `server-app-1`, 127.0.0.1:8000).
#
# Modeled 1:1 on scripts/prod/frontend-health.sh (deploy-pipeline-hardening
# 0.3 / D9), with two deliberate deviations (see "vs frontend" below).
#
# Probe (against 127.0.0.1:8000 — nginx is the only public entry; the same
# endpoint the backend deploy workflow polls):
#   GET /api/v1/health (GET, never HEAD)
#     -> 200 {"status":"ok"}       healthy
#     -> 200 {"status":"degraded"} serving but MySQL/storage impaired inside
#                                  the monolith (see server/app/api/routes/
#                                  health.py: those are the only two public
#                                  statuses, both HTTP 200)
#     -> anything else (non-200, connection refused, timeout) = FAILURE
#
# vs frontend, deviation 1 — NO restart: the frontend script restarts
# `pagepocket-frontend` once on failure. The monolith is a compose container
# with RestartPolicy=always (docker inspect: restart-always) — it already
# self-heals process crashes. This script's job is DETECTION + ALERTING
# (the 2026-12-09 reboot outage went unnoticed for ~14h because nothing
# probed it); blindly restarting from a probe adds nothing and masks
# half-up states. So: log at err priority, exit 1, touch nothing.
#
# vs frontend, deviation 2 — `degraded` is WARN-ONLY: HTTP 200 + serving is
# not an outage. We log at warning priority and exit 0 so the oneshot unit
# stays green (a permanently failed unit would spam `systemctl list-jobs` /
# failed-unit views and drown the real failures). Hook alerting to the
# -p warning line for degraded, -p err line for down.
#
# Mirror of the frontend's unit-active guard: the frontend checks
# `systemctl is-active` to catch a stray process squatting on :3000 while
# the supervised unit is dead (2026-12-08 incident). Here the equivalent is
# `docker inspect server-app-1`: siim is in the docker group, so this needs
# NO sudo and NO sudoers rule (the frontend restart needed one; we do not).
# If probes PASS while the container is not running, a stray/ad-hoc process
# is suspected on :8000 — exactly the failure mode the frontend guard covers.
#
# On failure:
#   - log one clear error line:  logger -t pagepocket-monolith-health -p err
#   - exit 1 (the failing unit run is visible to the timer/journal)
# On degraded: log one warning line, exit 0.
# On success: log one info line (journal evidence for the post-boot
# requirement) and exit 0. Silence was considered; the info line makes
# `journalctl -t pagepocket-monolith-health` self-explanatory.
#
# Run by pagepocket-monolith-health.timer (every 2 min, OnBootSec=2min).

set -euo pipefail

BASE_URL="${MONOLITH_HEALTH_BASE_URL:-http://127.0.0.1:8000}"
# Overridable for testing the "not running" branch without touching prod
# (runbook §4b test plan): MONOLITH_HEALTH_CONTAINER=bogus-name ./script.
CONTAINER="${MONOLITH_HEALTH_CONTAINER:-server-app-1}"
CURL_TIMEOUT=5
TAG="pagepocket-monolith-health"

PROBE_CODE=""
PROBE_BODY=""

declare -a FAILURES=()
DEGRADED=0

fail() { FAILURES+=("$1"); }

# --- container-state guard (mirror of frontend's unit-active guard) ---------
# Probes verify the API answers; this verifies the CONTAINER is the thing
# running. If docker itself is unreachable, that text lands in the failure
# message too.
CONTAINER_STATE="$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>&1 || true)"
if [ "$CONTAINER_STATE" != "running" ]; then
  fail "container ${CONTAINER} is NOT running (docker inspect: ${CONTAINER_STATE:-<empty>})"
fi

# fetch probe -> sets PROBE_CODE (may be 000/empty on connection failure) and
# PROBE_BODY; one curl, bounded by --max-time. GET on purpose: some servers
# answer HEAD differently and the deploy gate polls GET.
body_file="$(mktemp)"
PROBE_CODE="$(curl -sS -o "$body_file" --max-time "$CURL_TIMEOUT" -w '%{http_code}' "$BASE_URL/api/v1/health" 2>/dev/null)" || true
PROBE_BODY="$(cat "$body_file" 2>/dev/null || true)"
rm -f "$body_file"

# --- GET /api/v1/health -> 200 with {"status":"ok"|"degraded"} ---------------
if [[ "$PROBE_CODE" != "200" ]]; then
  fail "GET /api/v1/health answered '${PROBE_CODE:-<no response>}' (want 200; monolith down / connection refused / timeout >${CURL_TIMEOUT}s?)"
elif grep -q '"status"[[:space:]]*:[[:space:]]*"ok"' <<<"$PROBE_BODY"; then
  : # healthy
elif grep -q '"status"[[:space:]]*:[[:space:]]*"degraded"' <<<"$PROBE_BODY"; then
  # Serving, but something inside is impaired (health.py: MySQL unavailable,
  # storage <100 MB, or storage not writable). WARN-ONLY: see header.
  DEGRADED=1
  logger -t "$TAG" -p warning "MONOLITH DEGRADED: GET ${BASE_URL}/api/v1/health is 200 {\"status\":\"degraded\"} — serving, but MySQL or storage is impaired; check authenticated /api/v1/health/details and container logs"
else
  fail "GET /api/v1/health is 200 but body is neither {\"status\":\"ok\"} nor degraded: ${PROBE_BODY:0:120}"
fi

# --- result ------------------------------------------------------------------
if [ "${#FAILURES[@]}" -eq 0 ]; then
  # Degraded already logged its own warning line — do NOT also print the OK
  # info line (a green run with a "degraded" body must not read as healthy).
  [ "$DEGRADED" -eq 1 ] && exit 0
  logger -t "$TAG" -p info "OK: container ${CONTAINER} running, GET ${BASE_URL}/api/v1/health -> 200 {\"status\":\"ok\"}"
  exit 0
fi

# NO restart here on purpose (see header, deviation 1): compose
# RestartPolicy=always owns recovery; we own detection/alerting.
logger -t "$TAG" -p err "MONOLITH UNHEALTHY on ${BASE_URL}: ${FAILURES[*]} — NOT restarting (compose restart:always should self-heal; investigate: docker inspect ${CONTAINER} && docker logs --tail 50 ${CONTAINER})"
exit 1
