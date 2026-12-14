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
- Plus tightly scoped write surfaces, all inside existing schemas:
  SELECT/INSERT/UPDATE on `auth_db.migration_tokens` (one-time Google
  migration links), on `auth_db.pro_grant_tokens` (one-time free-Pro-month
  gift links, pro-admin), on `mail_db.emails` (the admin mail inbox,
  provisioned by `scripts/prod/create-mail-db.sh`) and
  SELECT/INSERT/UPDATE/DELETE on `mail_db.email_templates` (reusable mail
  templates — the DELETE grant is required by the template delete route;
  sent-history rows in `mail_db.emails` are never deleted).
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
  `has_password`, `has_google`, `plan`, `plan_expires_at` — NULL when no
  Pro grant is active) + stats (`pages_this_month`, `quota_reset_at`,
  same aggregates). `404 {"detail":"not found"}` for unknown ids.
- `GET /api/admin/users/{user_id}/pages` — the user's archived pages,
  `archived_at` DESC, with `count`. `404` for unknown ids.
- Mail inbox (admin-mail-inbox, Cloudflare-native; a Cloudflare Email
  Worker delivers inbound `hello@pagepocket.app` mail, replies are sent
  DIRECTLY via SMTP submission by the service's own `mailer.py` — the
  auth-service mailer pattern, no relay worker):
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
    validates shape/lengths (400). Sends DIRECTLY via SMTP submission
    (synchronously, 15 s timeout) through `SMTP_HOST` (Cloudflare Email
    Service) using the service-local `mailer.py`: the MIME message is a
    single text part, or multipart/alternative when `html` is present,
    with `From:` defaulting to `PagePocket <hello@pagepocket.app>`
    (a `MAIL_FROM` value containing `<` is used verbatim). Success →
    row `direction='out', status='sent'` + a fresh UUID as
    `provider_message_id` (SMTP exposes no provider id), answers
    `{"id", "status":"sent"}`. Any failure (SMTP error / timeout /
    connection refused) → row `status='failed'` with the error detail,
    answers `502 {"detail":"send failed"}`.
    `503 "mail sending not configured"` when `SMTP_HOST` is unset (dev
    without SMTP configured).
- Mail templates (template-send-from-user; `mail_db.email_templates`,
  provisioned by `scripts/prod/create-mail-db.sh`): reusable
  subject/body texts with `{{variable}}` placeholders (the substitution
  engine is the service-local `templates.py` — flat variable lookup
  only, no expressions; matching is case-insensitive and
  whitespace-tolerant, `{{ Name }}` == `{{name}}`; variables missing
  from the context stay AS-IS in the output, so typos stay visible).
  Templates carry `sent_count` — the count of email rows attributed to
  the template, failed sends included.
  - `GET /api/admin/mail/templates` — summary rows, newest-first by
    `updated_at`: `{id, name, subject_template, variables, sent_count,
    updated_at}` in `{"templates": [...]}`.
  - `POST /api/admin/mail/templates` — body `{name, subject_template,
    body_template}`; validation 400s (name non-empty ≤255, subject
    non-empty ≤998, body non-empty ≤500 000). Answers the FULL row 200
    (`{id, name, subject_template, body_template, variables,
    sent_count, created_at, updated_at}` — `variables` sorted distinct
    from subject+body).
  - `GET /api/admin/mail/templates/{id}` — full row; `404` unknown.
  - `PUT /api/admin/mail/templates/{id}` — replace name/subject/body
    (same validation), `updated_at` stamped by the database clock;
    answers the updated full row; `404` unknown. Sent-history rows are
    NOT rewritten.
  - `DELETE /api/admin/mail/templates/{id}` — deletes the DEFINITION
    only, answers `{"status":"deleted"}`; `404` unknown. Sent-history
    rows KEEP their denormalized `template_name`/`template_id` —
    history must not change retroactively (deleted templates simply
    stop counting new sends).
  - `POST /api/admin/mail/templates/preview` — body
    `{template_id, context}`; renders the STORED template
    server-side and answers `{"subject": ..., "body": ...}` (missing
    context vars stay visible); no row is written; `404` unknown
    template.
- `GET /api/admin/users/{user_id}/emails` — the user's mail history,
  newest first (`created_at` DESC, `id` DESC): `{id, direction,
  to_addr, subject, status, template_name, read_at, created_at}` in
  `{"emails": [...]}`. Matches rows attributed to the user (`user_id`)
  OR legacy manual compose sends that carry no `user_id` but went to
  the same address (case-insensitive, MySQL-collation parity).
  `404` for unknown users.
- `POST /api/admin/users/{user_id}/send-template` — body
  `{template_id}`. `404` unknown user / unknown template (checked in
  that order), then `503 "mail sending not configured"` when
  `SMTP_HOST` is unset — BEFORE any link is issued, keeping the
  plain-send "503 writes nothing" semantics. Builds the context
  (`email` = the account address; `name` = the account name, else the
  email local-part) and, iff the template text contains the matching
  placeholder, issues a fresh one-time link through the SAME code path
  as the dedicated route (pending links invalidated, 30-day expiry):
  `{{migration_link}}` → a Google migration link (`migration_link` +
  `migration_expires_at` join the context), `{{pro_link}}` → a
  free-Pro-month gift link (`pro_link` + `pro_expires_at`). The two are
  independent — a template may carry BOTH (two invalidations, two fresh
  tokens, all four variables echoed) or either alone; without a
  placeholder its variables pass through untouched. Sends the RENDERED
  text via the exact `POST /api/admin/mail/send` semantics
  (synchronous SMTP, 15 s timeout; SMTP failure → failed row + `502
  {"detail":"send failed"}`). The stored row carries direction='out',
  the rendered subject/body, the attribution triple (`user_id`,
  `template_id`, `template_name` — the name kept denormalized so
  history survives template deletion) and answers `200 {"id", "status":
  "sent", "migration_link": url-or-null, "migration_expires_at":
  iso-or-null, "pro_link": url-or-null, "pro_expires_at": iso-or-null}`.

  Template-variable contract (the variables the send route may inject;
  everything else comes from the caller/dashboard context):
  - `{{migration_link}}` — one-time Google migration link, minted PER
    SEND (not stored on the template); minting invalidates the user's
    previous unclaimed link (single-active policy, expiry kills it —
    `used_at` is redemption-only). Valid 30 days. Redemption endpoint:
    auth-service (the `/migrate` page → Google sign-in switch).
  - `{{migration_expires_at}}` — the minted link's expiry, UTC ISO
    (`...Z`), same instant as the response's `migration_expires_at`.
  - `{{pro_link}}` — one-time free-Pro-month gift link (pro-admin):
    minted per send, single-active (a new send invalidates the previous
    link), 30-day validity, points at `<PRO_URL_BASE>/pro?token=...`;
    redemption is the public (token-as-credential)
    `POST /api/v1/account/pro/redeem`, which flips `plan`/`plan_expires_at`.
  - `{{pro_expires_at}}` — the gift link's expiry, UTC ISO (`...Z`),
    same instant as the response's `pro_expires_at`.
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
| `SMTP_HOST` | SMTP submission host for outbound replies (Cloudflare Email Service: `smtp.mx.cloudflare.net`); required in prod (compose guard); unset in dev = send route 503s. Shared with auth-service's mailer, as are `SMTP_PORT` (default 465 = implicit TLS), `SMTP_USER` (literal `api_token`), `SMTP_PASSWORD`, `SMTP_TIMEOUT_SECS` (default 15) and `SMTP_STARTTLS` (ignored on 465) — read by the service-local `mailer.py` |
| `MAIL_FROM` | From value for outbound mail (default `hello@pagepocket.app`; a bare address is wrapped with the `PagePocket` display name, a value containing `<` is used verbatim); shared with auth-service's SMTP mailer |
| `PRO_URL_BASE` | Scheme+host one-time free-Pro-month gift links point at (`<base>/pro?token=...`; default `https://app.pagepocket.app`), stripped + trailing-slash-normalized like `MIGRATION_URL_BASE` |

Prod compose additionally guards `DB_PASSWORD_ADMIN`, `ADMIN_API_TOKEN`,
`MAIL_INGEST_TOKEN` and the SMTP credentials (`SMTP_HOST`,
`SMTP_PASSWORD`) with `${VAR:?}`, binds `127.0.0.1:8091`
(nginx's reach) and caps memory.

## Tests

```
cd services/admin-service
PYTHONPATH=../../shared:../../shared/proto_generated python3 -m pytest tests/
```

The suite runs the real SQL against in-memory SQLite with `ATTACH`ed
`auth_db`/`archive_db`/`mail_db` schemas (the queries are portable SQL —
the same statements MySQL executes), plus middleware/serialization edge
cases; the SMTP driver is the only mock (`mailer.set_mailer`, with the
mailer module's own port/TLS semantics asserted against mocked
`smtplib` in `test_mailer.py`).
