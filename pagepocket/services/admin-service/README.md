# admin-service

Admin data API for the password-protected admin dashboard
(`admin.pagepocket.app`, served by nginx on the host, which proxies to
`127.0.0.1:8091`). HTTP-only (no gRPC, no Redis, no mTLS — the only hop is
host nginx → loopback).

## What it is

- Owns **NO tables** and runs **SELECT** queries against `auth_db.users`,
  `auth_db.refresh_tokens`, `archive_db.pages` and `archive_db.user_quotas`
  (same MySQL server; statements use fully qualified schema names, so the
  connection URL just names `auth_db` as pymysql's default schema).
- Plus TWO tightly scoped write surfaces, both inside existing schemas:
  SELECT/INSERT/UPDATE on `auth_db.migration_tokens` (one-time Google
  migration links) and on `mail_db.emails` (the admin mail inbox,
  provisioned by `scripts/prod/create-mail-db.sh`).
- Connects as the least-privilege `pagepocket_admin` MySQL user
  (`DB_PASSWORD_ADMIN`): the grants above, nothing else. Fresh datadirs are
  seeded by `pagepocket/init-users.sh`; existing hosts are
  provisioned/rotated by `scripts/prod/rotate-db-users.sh`.
- Authorization: every `/api/admin/*` request must carry the shared secret
  in the `X-Admin-Token` header, matched against `ADMIN_API_TOKEN` with
  `hmac.compare_digest` (constant time). The ONE exception is
  `POST /api/admin/mail/ingest` (its caller is the Cloudflare Email
  Worker, not the dashboard): it requires `X-Mail-Ingest-Token` matching
  `MAIL_INGEST_TOKEN` instead, the same constant-time comparison. Either
  way → `401 {"detail":"unauthorized"}`. No CORS: the dashboard is
  same-origin through the nginx proxy.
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
- Mail inbox (admin-mail-inbox, Cloudflare-native; a Cloudflare Email
  Worker delivers inbound `hello@pagepocket.app` mail, replies relay
  through a Cloudflare send-worker):
  - `POST /api/admin/mail/ingest` — worker delivery. Body
    `{from, to, subject?, text?, html?, message_id?, attachments?}`.
    Validates address shape (400), truncates to the storage caps
    (subject ≤998, text/html ≤500 000 chars, ≤10 attachment entries with
    ≤255-char filenames), dedupes on `message_id` (`200
    {"status":"duplicate"}`, exactly one row). Stores
    `direction='in', status='received'`; answers `{"status":"received",
    "id": ...}`.
  - `GET /api/admin/mail` — inbox list, newest first
    (`created_at` DESC, `id` DESC). Rows are
    `{id, direction, counterparty, subject, preview(≤200 chars),
    read_at, created_at}`; envelope is `{"emails": [...],
    "unread_count": N}` (unread = inbound with `read_at` NULL, matching
    the `address` filter, ignoring the pagination cursor). Params:
    `address` (counterparty match, either direction,
    case-insensitive), `before` (ISO datetime keyset cursor) +
    `before_id` (tiebreak for rows sharing the cursor's second), `limit`
    (default 50, clamped 1–200).
  - `GET /api/admin/mail/{id}` — full record (bodies, parsed
    `attachments`, `status`, `error`, `provider_message_id`). Side
    effect for inbound mail: a NULL `read_at` is stamped with the
    database's `UTC_TIMESTAMP()` — opening a mail IS reading it.
    `404` for unknown ids.
  - `POST /api/admin/mail/send` — body `{to, subject, text, html?}`;
    validates shape/lengths (400). Relays synchronously (15 s timeout)
    to `CF_MAIL_SENDER_URL` with `X-Mail-Sender-Token:
    MAIL_SENDER_TOKEN` and `{from, to, subject, text, html?}` where
    `from` is the full `From:` header (default
    `PagePocket <hello@pagepocket.app>`). 2xx → row
    `direction='out', status='sent'` + the worker's message id as
    `provider_message_id`, answers `{"id", "status":"sent"}`. Any
    failure (non-2xx / timeout / unreachable) → row `status='failed'`
    with the error detail, answers `502 {"detail":"send failed"}`.
    `503 "mail sending not configured"` when `CF_MAIL_SENDER_URL` is
    unset (dev without a deployed worker).
- All datetimes serialize as UTC ISO-8601 with a `Z` suffix (DB values are
  naive UTC; drivers that hand back aware datetimes/strings are handled
  defensively).

## Configuration

| Var | Meaning |
| --- | --- |
| `DB_URL` | SQLAlchemy URL (required in every environment — clear boot error otherwise) |
| `ADMIN_API_TOKEN` | `X-Admin-Token` shared secret; required (and must not be the dev default) when `ENVIRONMENT=production`; unset in dev = every admin route 401s (fail closed) |
| `ENVIRONMENT` | `production` arms the fail-fast checks above |
| `MAIL_INGEST_TOKEN` | `X-Mail-Ingest-Token` secret for the ingest route; required in prod (compose `${:?}` guard); unset in dev = ingest 401s (fail closed) |
| `CF_MAIL_SENDER_URL` | Cloudflare send-worker URL; required in prod (compose guard); unset in dev = send route 503s |
| `MAIL_SENDER_TOKEN` | `X-Mail-Sender-Token` secret presented TO the send-worker; required in prod (compose guard) |
| `MAIL_FROM` | From value for outbound mail (default `hello@pagepocket.app`; a bare address is wrapped with the `PagePocket` display name, a value containing `<` is used verbatim); shared with auth-service's SMTP mailer |

Prod compose additionally guards `DB_PASSWORD_ADMIN`, `ADMIN_API_TOKEN`
and the three mail secrets with `${VAR:?}`, binds `127.0.0.1:8091`
(nginx's reach) and caps memory.

## Tests

```
cd services/admin-service
PYTHONPATH=../../shared:../../shared/proto_generated python3 -m pytest tests/
```

The suite runs the real SQL against in-memory SQLite with `ATTACH`ed
`auth_db`/`archive_db`/`mail_db` schemas (the queries are portable SQL —
the same statements MySQL executes), plus middleware/serialization edge
cases; the send-worker HTTP call is the only mock.
