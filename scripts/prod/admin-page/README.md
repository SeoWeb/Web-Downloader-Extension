# Admin page — static, read-only admin console

Plain HTML + CSS + vanilla JS (ES module). **No build step, no frameworks, no external
assets** — works fully offline. Hash-based routing (`#/` = users list,
`#/user/{id}` = detail), so refresh/back/forward and deep links work.

| File         | Purpose                                                   |
| ------------ | --------------------------------------------------------- |
| `index.html` | Page shell: topbar, users-list skeleton, detail container |
| `style.css`  | Light, dense admin-console theme (system font stack)      |
| `app.js`     | State, API calls, hash router, rendering (all logic)      |

## How it's served

- nginx vhost for `admin.pagepocket.app` serves this directory as a **static root**
  and protects it with HTTP basic auth (nginx-side; the browser requests carry no
  app credentials).
- Same-origin `/api/admin/*` is proxied to admin-service (`127.0.0.1:8091`), with
  nginx injecting the auth token server-side:
  `proxy_set_header X-Admin-Token $ADMIN_TOKEN;`
  The JS only ever does relative `fetch('/api/admin/...')` with
  `credentials: 'same-origin'` — the token never reaches the browser.

## API contract (consumed here, implemented by the admin API service)

- `GET /api/admin/users` — all users + `generated_at`; each user carries
  `created_via` (`"google"` | `"password"` | `null` = legacy/unknown) and the
  derived `needs_migration` boolean (`password_hash` set AND `google_sub` NULL —
  the UI shows an amber `migrate` badge for those users)
- `GET /api/admin/users/{id}` — user + auth flags (incl. `created_via`,
  `needs_migration`) + usage stats
- `GET /api/admin/users/{id}/pages` — downloaded pages
- `POST /api/admin/users/{id}/migration-link` — no request body needed;
  returns `{"url": "<base>/migrate?token=<raw>", "expires_at": "<utc iso>",
"user_email": "..."}`. Generates a one-time Google migration link
  (google-only-auth): regenerating expires any still-unclaimed previous link
  for that user. 404 `{"detail": "user not found"}` for unknown ids; wrong
  methods answer 405.
- Errors are JSON `{"detail": "..."}` with 401/404/405/500; datetimes are UTC
  ISO-8601 `Z` strings or null. All UI timestamps are rendered as
  `YYYY-MM-DD HH:MM` UTC.

`created_via` is the explicit sign-up origin stamped at account creation
(password form vs Google button). It is NOT derived from `google_sub`:
Google sign-in auto-links onto existing password accounts, so those stay
`"password"` (legacy accounts are `null`). The list shows it as a Sign-up
badge; the detail panel as "Created via".

`needs_migration` IS derived: `password_hash IS NOT NULL AND google_sub IS
NULL`. Those password-only accounts are the targets for one-time Google
migration links; the list marks them with an amber `migrate` badge and the
detail panel shows a "Generate migration link" action (small modal: readonly
URL, Copy, expiry, ops explainer). Accounts that already have Google — or
have no password — never show the action.

DB access behind this UI: `pagepocket_admin` is SELECT-only on
`auth_db.users`, `auth_db.refresh_tokens`, `archive_db.pages`,
`archive_db.user_quotas`, plus SELECT+INSERT+UPDATE on
`auth_db.migration_tokens` (the migration-link rows — the service's only
write surface). Provisioned by `scripts/prod/create-admin-db-user.sh`;
re-run it with `--yes` after deploying this feature BEFORE generating
links (the older grant set cannot INSERT).

## Deployment

Copy the three files to the host web root (Contabo host, see
`scripts/prod/README.md`):

```sh
scp scripts/prod/admin-page/{index.html,style.css,app.js} \
    siim@185.213.25.5:/var/www/admin.pagepocket.app/
```

There is no cache busting yet — hard-refresh (Ctrl+F5) after updating.

## Local preview

```sh
python3 -m http.server 8080   # in this directory → http://localhost:8080/#/
```

`/api/*` will 404 locally; loading/error/401 states are rendered gracefully, so
the UI shell is still testable. The pure helpers (sort comparators, date
formatting) are exported from `app.js` and unit-tested in Node (see
`/tmp`-based test run in the implementing session).
