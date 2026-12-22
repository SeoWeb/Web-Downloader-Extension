#!/usr/bin/env bash
#
# smoke-admin.sh — GET-only smoke check of EVERY admin dashboard read surface
# (harden-admin-grants D4).
#
# The 2026-12-21 incident shipped with every admin mail endpoint returning
# 500 because the post-deploy probe hit only /api/admin/users. This script
# checks all read surfaces, plus the quota fields the dashboard renders:
#
#   1 users              GET /api/admin/users                 200, users[]
#   2 users-quota        (same body) every row has total_bytes, stored_bytes,
#                        pending_reservations, pending_reservation_bytes
#   3 user-detail        GET /api/admin/users/{id}            200
#   4 user-detail-quota  (same body) stats has pages_this_month,
#                        quota_reset_at + the four fields of check 2
#   5 user-pages         GET /api/admin/users/{id}/pages      200
#   6 user-emails        GET /api/admin/users/{id}/emails     200
#   7 mail               GET /api/admin/mail?limit=1          200
#   8 templates          GET /api/admin/mail/templates        200, templates[]
#   9 template-detail    GET /api/admin/mail/templates/{id}   200
#
# {id} in 3–6 is the first user of check 1; in 9 the first template of 8.
# NEVER called: GET /api/admin/mail/{email_id} (it marks inbound mail READ)
# and every POST/PUT/DELETE route. A route rename in admin-service must
# update this script in the same change.
#
# Zero data: no users -> checks 2–6 are SKIP with a WARNING; no templates ->
# check 9 is SKIP with a WARNING. SKIP never counts as a pass: the verdict is
# INCOMPLETE and the exit code 2.
#
# Config:
#   token   ADMIN_API_TOKEN from pagepocket/.env (or --env-file FILE), sent as
#           X-Admin-Token via a 0600 header file — never on argv.
#   target  --url URL, else $ADMIN_SMOKE_URL, else http://127.0.0.1:8091
#           (admin-service loopback; skips the nginx basic-auth hop).
#           .env's BASE_URL is the PUBLIC site URL and is deliberately
#           NOT used.
#
# Usage: smoke-admin.sh [--url URL] [--env-file FILE] [--json]
#
# Exit codes:
#   0   every check passed, none skipped
#   1   at least one check FAILED (non-200, missing field, transport error)
#   2   INCOMPLETE: no failure, but at least one check was skipped
#   64  usage / missing configuration (no request was sent)
#
# Run it after verify-admin-grants.sh, after every backend deploy and after
# every grant-script run (scripts/prod/README.md, "Admin DB grant
# convergence"). Read-only: it changes nothing.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

ENV_FILE="$REPO_ROOT/pagepocket/.env"
URL="${ADMIN_SMOKE_URL:-http://127.0.0.1:8091}"
JSON=0

usage() { echo "usage: $0 [--url URL] [--env-file FILE] [--json]" >&2; exit 64; }
while [ $# -gt 0 ]; do
  case "$1" in
    --url) [ $# -ge 2 ] || usage; URL="$2"; shift 2 ;;
    --env-file) [ $# -ge 2 ] || usage; ENV_FILE="$2"; shift 2 ;;
    --json) JSON=1; shift ;;
    -h|--help) sed -n '2,52p' "$0"; exit 0 ;;
    *) usage ;;
  esac
done
URL="${URL%/}"

for bin in curl python3; do
  command -v "$bin" >/dev/null 2>&1 || { echo "ERROR: $bin not found" >&2; exit 64; }
done

env_var() {
  local file="$1" key="$2" line=""
  [ -f "$file" ] && line="$(grep -E "^${key}=" "$file" | head -1 | cut -d= -f2- | tr -d '"'"'"'')"
  printf '%s' "$line"
}

TOKEN="$(env_var "$ENV_FILE" ADMIN_API_TOKEN)"
if [ -z "$TOKEN" ]; then
  echo "ERROR: ADMIN_API_TOKEN is missing from $ENV_FILE — no requests sent" >&2
  exit 64
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
chmod 700 "$WORK"
HDR="$WORK/hdr"
( umask 077; printf 'X-Admin-Token: %s\n' "$TOKEN" > "$HDR" )
unset TOKEN

ROWS="$WORK/rows.tsv"   # check<TAB>url<TAB>status<TAB>result<TAB>note
: > "$ROWS"
WARNINGS=()

row() { printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" "${5:-}" >> "$ROWS"; }

# fetch NAME PATH — GET into $WORK/NAME.body; prints the HTTP status
# (000 on transport error).
fetch() {
  local name="$1" path="$2" code
  code="$(curl -sS -o "$WORK/$name.body" -w '%{http_code}' --max-time 20 \
            -H @"$HDR" "${URL}${path}" 2>"$WORK/$name.err")" || code="000"
  printf '%s' "${code:-000}"
}

# jq-free JSON helper: pyjson FILE EXPR... evaluated with d = parsed body.
pyjson() {
  python3 -I -c '
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception as e:
    print("__BAD_JSON__ %s" % e); sys.exit(0)
print(eval(sys.argv[2], {"d": d}))
' "$@"
}

LIST_FIELDS="total_bytes stored_bytes pending_reservations pending_reservation_bytes"
DETAIL_FIELDS="pages_this_month quota_reset_at $LIST_FIELDS"

# missing_fields FILE PYEXPR FIELDS — PYEXPR yields a list of dicts to
# check; prints "" when all present, else the missing names (with row idx).
missing_fields() {
  python3 -I -c '
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    objs = eval(sys.argv[2], {"d": d})
except Exception as e:
    print("unreadable body (%s)" % e); sys.exit(0)
want = sys.argv[3].split()
miss = []
for i, o in enumerate(objs):
    if not isinstance(o, dict):
        miss.append("row %d not an object" % i); continue
    for f in want:
        if f not in o:
            miss.append("%s (row %d)" % (f, i) if len(objs) > 1 else f)
print(", ".join(miss[:10]) + (" ..." if len(miss) > 10 else ""))
' "$@"
}

err_note() { # err_note NAME CODE — short reason for a non-200
  local name="$1" code="$2"
  if [ "$code" = "000" ]; then
    head -c 160 "$WORK/$name.err" | tr '\n\t' '  '
  else
    head -c 160 "$WORK/$name.body" 2>/dev/null | tr '\n\t' '  '
  fi
}

# --- 1/2 users ---------------------------------------------------------------
P="/api/admin/users"
code="$(fetch users "$P")"
user_id=""
if [ "$code" = "200" ] && [ "$(pyjson "$WORK/users.body" 'isinstance(d.get("users"), list)')" = "True" ]; then
  row users "$P" "$code" PASS
  nusers="$(pyjson "$WORK/users.body" 'len(d["users"])')"
  if [ "$nusers" -gt 0 ]; then
    miss="$(missing_fields "$WORK/users.body" 'd["users"]' "$LIST_FIELDS")"
    if [ -z "$miss" ]; then
      row users-quota "$P" "$code" PASS "$nusers rows"
    else
      row users-quota "$P" "$code" FAIL "missing: $miss"
    fi
    user_id="$(pyjson "$WORK/users.body" 'd["users"][0].get("id") or ""')"
  else
    WARNINGS+=("WARNING: no users — user detail/pages/emails/quota checks NOT run")
    row users-quota "$P" "$code" SKIP "no users"
  fi
else
  if [ "$code" = "200" ]; then
    row users "$P" "$code" FAIL "body has no users array"
  else
    row users "$P" "$code" FAIL "$(err_note users "$code")"
  fi
  row users-quota "$P" "-" SKIP "users check failed"
fi

# --- 3–6 user-scoped -----------------------------------------------------------
UP="/api/admin/users/{id}"
if [ -n "$user_id" ]; then
  uid_enc="$(python3 -I -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$user_id")"
  P="/api/admin/users/${uid_enc}"
  code="$(fetch detail "$P")"
  if [ "$code" = "200" ]; then
    row user-detail "$P" "$code" PASS
    miss="$(missing_fields "$WORK/detail.body" '[d.get("stats")]' "$DETAIL_FIELDS")"
    if [ -z "$miss" ]; then
      row user-detail-quota "$P" "$code" PASS
    else
      row user-detail-quota "$P" "$code" FAIL "stats missing: $miss"
    fi
  else
    row user-detail "$P" "$code" FAIL "$(err_note detail "$code")"
    row user-detail-quota "$P" "-" SKIP "user-detail failed"
  fi
  for pair in "user-pages:/pages" "user-emails:/emails"; do
    name="${pair%%:*}"; sub="${pair#*:}"
    code="$(fetch "$name" "${P}${sub}")"
    if [ "$code" = "200" ]; then
      row "$name" "${P}${sub}" "$code" PASS
    else
      row "$name" "${P}${sub}" "$code" FAIL "$(err_note "$name" "$code")"
    fi
  done
else
  why="no users"
  [ "$(awk -F'\t' '$1=="users"{print $4}' "$ROWS")" = "PASS" ] || why="users check failed"
  for name in user-detail user-detail-quota; do row "$name" "$UP" "-" SKIP "$why"; done
  row user-pages "$UP/pages" "-" SKIP "$why"
  row user-emails "$UP/emails" "-" SKIP "$why"
fi

# --- 7 mail list (NOT the /mail/{email_id} detail: it marks mail read) ---------
P="/api/admin/mail?limit=1"
code="$(fetch mail "$P")"
if [ "$code" = "200" ]; then
  row mail "$P" "$code" PASS
else
  row mail "$P" "$code" FAIL "$(err_note mail "$code")"
fi

# --- 8/9 templates ---------------------------------------------------------------
P="/api/admin/mail/templates"
code="$(fetch templates "$P")"
tpl_id=""
if [ "$code" = "200" ] && [ "$(pyjson "$WORK/templates.body" 'isinstance(d.get("templates"), list)')" = "True" ]; then
  row templates "$P" "$code" PASS
  tpl_id="$(pyjson "$WORK/templates.body" '(d["templates"][0].get("id") or "") if d["templates"] else ""')"
  if [ -z "$tpl_id" ]; then
    WARNINGS+=("WARNING: no templates — template detail check NOT run")
    row template-detail "$P/{id}" "-" SKIP "no templates"
  fi
else
  if [ "$code" = "200" ]; then
    row templates "$P" "$code" FAIL "body has no templates array"
  else
    row templates "$P" "$code" FAIL "$(err_note templates "$code")"
  fi
  row template-detail "$P/{id}" "-" SKIP "templates check failed"
fi
if [ -n "$tpl_id" ]; then
  tid_enc="$(python3 -I -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$tpl_id")"
  P="/api/admin/mail/templates/${tid_enc}"
  code="$(fetch tdetail "$P")"
  if [ "$code" = "200" ]; then
    row template-detail "$P" "$code" PASS
  else
    row template-detail "$P" "$code" FAIL "$(err_note tdetail "$code")"
  fi
fi

# --- verdict ------------------------------------------------------------------------
nfail="$(awk -F'\t' '$4=="FAIL"' "$ROWS" | wc -l | tr -d ' ')"
nskip="$(awk -F'\t' '$4=="SKIP"' "$ROWS" | wc -l | tr -d ' ')"
npass="$(awk -F'\t' '$4=="PASS"' "$ROWS" | wc -l | tr -d ' ')"
if [ "$nfail" -gt 0 ]; then
  verdict="FAIL"; rc=1
elif [ "$nskip" -gt 0 ]; then
  verdict="INCOMPLETE"; rc=2
else
  verdict="PASS"; rc=0
fi

if [ "$JSON" -eq 1 ]; then
  for w in "${WARNINGS[@]+"${WARNINGS[@]}"}"; do echo "$w" >&2; done
  W="$(printf '%s\n' "${WARNINGS[@]+"${WARNINGS[@]}"}")" \
  python3 -I -c '
import json, os, sys
rows = []
for line in open(sys.argv[1]):
    c, u, s, r, n = line.rstrip("\n").split("\t")
    rows.append({"check": c, "url": u, "status": s, "result": r, "note": n})
print(json.dumps({
    "target": sys.argv[2],
    "rows": rows,
    "warnings": [w for w in os.environ.get("W", "").splitlines() if w],
    "verdict": sys.argv[3],
    "passed": int(sys.argv[4]), "failed": int(sys.argv[5]), "skipped": int(sys.argv[6]),
}, indent=2))
' "$ROWS" "$URL" "$verdict" "$npass" "$nfail" "$nskip"
else
  echo "admin smoke: $URL (GET-only)"
  printf '  %-18s %-6s %-5s %s\n' "CHECK" "STATUS" "RESULT" "URL / NOTE"
  while IFS=$'\t' read -r c u s r n; do
    printf '  %-18s %-6s %-5s %s%s\n' "$c" "$s" "$r" "$u" "${n:+  — $n}"
  done < "$ROWS"
  for w in "${WARNINGS[@]+"${WARNINGS[@]}"}"; do echo "$w"; done
  echo "VERDICT: $verdict — $npass passed, $nfail failed, $nskip skipped"
fi
exit "$rc"
