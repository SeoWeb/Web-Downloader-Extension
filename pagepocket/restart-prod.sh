#!/bin/bash

# PagePocket Production Restart Script
# Rebuilds and restarts the backend with the production mTLS configuration,
# in the SAME order the CI-gated deploy uses (.github/workflows/deploy.yml,
# job deploy-backend; scripts/prod/README.md §4):
#   build images -> infra (mysql, redis) up -> wait for mysql HEALTHY ->
#   alembic upgrade head per service -> recreate services -> gateway
#   recreate + restart -> GET /api/v1/health gate.
# This does NOT git-reset the checkout; it deploys whatever is on disk.

set -euo pipefail

# Ensure we are in the pagepocket directory
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
cd "$SCRIPT_DIR"

COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)
MIGRATE_SERVICES=(auth-service archive-service library-service search-service share-service)
APP_SERVICES=("${MIGRATE_SERVICES[@]}" archive-maintenance)

echo "==> Building images (fail fast before touching the runtime)"
"${COMPOSE[@]}" build "${APP_SERVICES[@]}" api-gateway

echo "==> Ensuring infra (mysql, redis) is up for migrations"
"${COMPOSE[@]}" up -d --no-deps mysql redis

echo "==> Waiting for mysql to be HEALTHY (alembic one-shots have no retry)"
mysql_cid="$("${COMPOSE[@]}" ps -q mysql)"
mysql_ok=0
for i in $(seq 1 45); do
  st=$(docker inspect --format '{{.State.Health.Status}}' "$mysql_cid" 2>/dev/null || echo missing)
  if [ "$st" = "healthy" ]; then mysql_ok=1; echo "==> mysql healthy after ~$((i * 2))s"; break; fi
  sleep 2
done
if [ "$mysql_ok" != "1" ]; then
  echo "ERROR: mysql not healthy in 90s" >&2
  docker logs --tail=30 "$mysql_cid" || true
  exit 1
fi

echo "==> Alembic upgrade head per service (authoritative schema mechanism)"
for svc in "${MIGRATE_SERVICES[@]}"; do
  echo "---- alembic: $svc"
  "${COMPOSE[@]}" run --rm -T --no-deps "$svc" python -m alembic -c /app/alembic.ini upgrade head
done

echo "==> Recreating services"
"${COMPOSE[@]}" up -d --no-deps "${APP_SERVICES[@]}"

echo "==> Gateway: recreate (picks up env changes) + restart (re-dials gRPC channels)"
"${COMPOSE[@]}" up -d --no-deps api-gateway
"${COMPOSE[@]}" restart api-gateway

"${COMPOSE[@]}" ps

echo "==> Post-restart health gate (GET, 30 x 2s)"
code=000
for i in $(seq 1 30); do
  code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/api/v1/health || true)
  if [ "$code" = "200" ]; then echo "==> gateway healthy after $i attempt(s)"; break; fi
  sleep 2
done
if [ "$code" != "200" ]; then
  echo "ERROR: :8090/api/v1/health never returned 200 (last: $code) — see scripts/prod/README.md (rollback)" >&2
  "${COMPOSE[@]}" logs --tail=50 api-gateway || true
  exit 1
fi

echo "==> Backend restarted and healthy."
echo "    Logs: docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f"

# Frontend (host process, not in compose) — bind to loopback only; nginx
# proxies 127.0.0.1:3000:
#   cd frontend && HOSTNAME=127.0.0.1 PORT=3000 npm run start -- -H 127.0.0.1
