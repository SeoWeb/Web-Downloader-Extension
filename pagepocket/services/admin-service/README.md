# admin-service

Read-only admin data API for the password-protected admin dashboard
(`admin.pagepocket.app`, served by nginx on the host, which proxies to
`127.0.0.1:8091`). HTTP-only (no gRPC, no Redis, no mTLS — the only hop is
host nginx → loopback).

## What it is

- Owns **NO tables** and runs **SELECT-only** queries against
  `auth_db.users`, `auth_db.refresh_tokens`, `archive_db.pages` and
  `archive_db.user_quotas` (same MySQL server; statements use fully
  qualified schema names, so the connection URL just names `auth_db` as
  pymysql's default schema).
- Connects as the least-privilege `pagepocket_admin` MySQL user
  (`DB_PASSWORD_ADMIN`): SELECT on exactly those four tables, nothing else.
  Fresh datadirs are seeded by `pagepocket/init-users.sh`; existing hosts
  are provisioned/rotated by `scripts/prod/rotate-db-users.sh`.
- Authorization: every `/api/admin/*` request must carry the shared secret
  in the `X-Admin-Token` header, matched against `ADMIN_API_TOKEN` with
  `hmac.compare_digest` (constant time). Anything else →
  `401 {"detail":"unauthorized"}`. No CORS: the dashboard is same-origin
  through the nginx proxy.
- `GET /healthz` is unauthenticated (compose healthcheck / operator probes)
  and performs no DB probe (a DB blip must not flap the container health).

## API

- `GET /api/admin/users` — every user with aggregate stats
  (`total_downloads`, `last_download_at`, `total_bytes`/`total_mb` from
  `user_quotas`, `stored_bytes`/`stored_mb` from `pages`), ordered by
  `created_at` ASC. Single LEFT JOIN aggregation query.
- `GET /api/admin/users/{user_id}` — profile (`token_version`,
  `has_password`, `has_google`) + stats (`pages_this_month`, `quota_reset_at`,
  same aggregates). `404 {"detail":"not found"}` for unknown ids.
- `GET /api/admin/users/{user_id}/pages` — the user's archived pages,
  `archived_at` DESC, with `count`. `404` for unknown ids.
- All datetimes serialize as UTC ISO-8601 with a `Z` suffix (DB values are
  naive UTC; drivers that hand back aware datetimes/strings are handled
  defensively).

## Configuration

| Var | Meaning |
| --- | --- |
| `DB_URL` | SQLAlchemy URL (required in every environment — clear boot error otherwise) |
| `ADMIN_API_TOKEN` | `X-Admin-Token` shared secret; required (and must not be the dev default) when `ENVIRONMENT=production`; unset in dev = every admin route 401s (fail closed) |
| `ENVIRONMENT` | `production` arms the fail-fast checks above |

Prod compose additionally guards `DB_PASSWORD_ADMIN` + `ADMIN_API_TOKEN`
with `${VAR:?}`, binds `127.0.0.1:8091` (nginx's reach) and caps memory.

## Tests

```
cd services/admin-service
PYTHONPATH=../../shared:../../shared/proto_generated python3 -m pytest tests/
```

The suite runs the real SQL against in-memory SQLite with `ATTACH`ed
`auth_db`/`archive_db` schemas (the queries are portable SQL — the same
statements MySQL executes), plus middleware/serialization edge cases.
