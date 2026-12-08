# Extension monolith (server/)

FastAPI + MySQL monolith serving the browser extension (`app/`, `127.0.0.1:8000`
behind nginx in production). Deployed ONLY by deliberate operator rebuilds —
CI never deploys it (see `scripts/prod/README.md`, §Monolith release).

## Standalone vs PagePocket mode (compose split)

Since `server-runtime-reliability` (D4) the compose project is split in two:

|                                                                | `docker-compose.yml` (BASE)                        | `docker-compose.pagepocket.yml` (OVERLAY)                                     |
| -------------------------------------------------------------- | -------------------------------------------------- | ----------------------------------------------------------------------------- |
| app + db services                                              | ✅                                                 | — (merges into the base services)                                             |
| `./storage` mount, credentials, loopback port `127.0.0.1:8000` | ✅                                                 | —                                                                             |
| `ARCHIVE_*` / `AUTH_*` service addresses + mTLS cert paths     | interpolated **empty** unless set in `server/.env` | ✅ hard-set (`archive-service:50052`, `auth-service:50051`, `/app/certs/*`)   |
| `PROTO_DIR`                                                    | empty unless set in `.env`                         | ✅ `/app/proto_generated`                                                     |
| `../pagepocket` mounts (proto bundle + certs)                  | ❌ none — works with no sibling checkout           | ✅ read-only proto mount + certs narrowed to the three files the app reads    |
| `pagepocket-monolith` external network                         | ❌                                                 | ✅ (confinement: carries ONLY archive-/auth-service)                          |
| cert `group_add: ["10002"]` (`pagepocket-certs`)               | ❌                                                 | ✅ (owned by `deploy-pipeline-hardening`; see its monolith release checklist) |

**Standalone (default).** A bare `docker compose up -d` in `server/` works on
a clean checkout — no pagepocket stack, no `pagepocket-monolith` network, no
`../pagepocket` directory. Cloud features are DISABLED: with empty service
addresses the startup validation passes ("not configured"), no gRPC
connection is attempted, and binding/push endpoints report the cloud services
as unavailable. The app and db come up healthy; `GET /api/v1/health` → 200.

**PagePocket mode (production).** The overlay is layered on top:

```bash
docker compose -f docker-compose.yml -f docker-compose.pagepocket.yml up -d
```

Production `server/.env` MUST pin

```
COMPOSE_FILE=docker-compose.yml:docker-compose.pagepocket.yml
```

Compose reads it from the project `.env`, so plain `docker compose …`
commands (runbook, scripts) keep the overlay applied without repeating the
flags. The overlay needs the pagepocket stack up once (its compose project
creates the `pagepocket-monolith` network) or
`docker network create pagepocket-monolith`.

### What breaks if the overlay is forgotten

Nothing crashes — that is the trap. The app boots healthy (health 200,
`mysql ok`) with cloud features **silently disabled**: `ARCHIVE_SERVICE_ADDR`
and `AUTH_SERVICE_ADDR` interpolate empty, cloud binding/push report the
services as not configured, and nothing in the logs shouts about it. The
operator's extension simply loses PagePocket sync. Sanity check that the
overlay is applied:

```bash
docker compose config | grep -E 'pagepocket-monolith|ARCHIVE_SERVICE_ADDR'
```

Both lines present = overlay applied. Runbook counterpart:
`scripts/prod/README.md` §2 (REQUIRED `COMPOSE_FILE`) and §10 (rollback:
remove the `COMPOSE_FILE` line when reverting to the old single compose
file).

## Other notes

- Credentials: `MYSQL_USER` / `MYSQL_PASSWORD` / `MYSQL_ROOT_PASSWORD` are
  REQUIRED in `server/.env` (0600, never committed) — compose refuses to
  render without them; there are no inline fallbacks. Rotate via
  `scripts/prod/rotate-credentials.sh`.
- Rootless runtime: the image runs uid/gid 10001 (`app`). The host
  `server/storage` dir must be writable by 10001, and mounted keys readable
  by it (0640 under group `pagepocket-certs` + the overlay's `group_add`).
  The app FAILS AT BOOT with an actionable message (path, uid, owner/mode,
  remedy) when this is violated — the remedy lives in the
  `deploy-pipeline-hardening` monolith release checklist
  (`scripts/prod/README.md` §Monolith release step 3 mirrors it).
- Development without Docker: `uvicorn app.main:app` from `server/` with
  `.env` pointing at a reachable MySQL; copy `.env.example` to `.env` first.
