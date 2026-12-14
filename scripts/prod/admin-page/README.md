# Admin page — static, read-only admin console

Plain HTML + CSS + vanilla JS (ES module). **No build step, no frameworks, no external
assets** — works fully offline. Hash-based routing (`#/` = users list,
`#/user/{id}` = detail), so refresh/back/forward and deep links work.

| File        | Purpose                                                       |
| ----------- | ------------------------------------------------------------- |
| `index.html`| Page shell: topbar, users-list skeleton, detail container      |
| `style.css` | Light, dense admin-console theme (system font stack)           |
| `app.js`    | State, API calls, hash router, rendering (all logic)           |

## How it's served

- nginx vhost for `admin.pagepocket.app` serves this directory as a **static root**
  and protects it with HTTP basic auth (nginx-side; the browser requests carry no
  app credentials).
- Same-origin `/api/admin/*` is proxied to the monolith (`127.0.0.1:8000`), with
  nginx injecting the auth token server-side:
  `proxy_set_header X-Admin-Token $ADMIN_TOKEN;`
  The JS only ever does relative `fetch('/api/admin/...')` with
  `credentials: 'omit'` — the token never reaches the browser.

## API contract (consumed here, implemented by the admin API service)

- `GET /api/admin/users` — all users + `generated_at`
- `GET /api/admin/users/{id}` — user + auth flags + usage stats
- `GET /api/admin/users/{id}/pages` — downloaded pages
- Errors are JSON `{"detail": "..."}` with 401/404/500; datetimes are UTC ISO-8601
  `Z` strings or null. All UI timestamps are rendered as `YYYY-MM-DD HH:MM` UTC.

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
