# Admin page — static admin console (users + mail templates + inbox)

Plain HTML + CSS + vanilla JS (ES module). **No build step, no frameworks, no external
assets** — works fully offline. Hash-based routing (`#/` = users list,
`#/user/{id}` = user detail, `#/templates` = mail templates, `#/inbox` = mail
inbox, `#/inbox/{id}` = single message), so refresh/back/forward and deep
links work.

| File         | Purpose                                                   |
| ------------ | --------------------------------------------------------- |
| `index.html` | Page shell: topbar, users-list skeleton, detail container |
| `style.css`  | Light, dense admin-console theme (system font stack)      |
| `app.js`     | State, API calls, hash router, rendering (all logic)      |

The topbar carries the section nav (Users / Templates / Inbox) with the unread
badge — it is built by `app.js`, as are the whole templates view
(`#view-templates`) and inbox view (`#view-inbox`, `#view-mail` sections are
appended to `main#app` at init).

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

Users:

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

Mail templates:

- `GET /api/admin/mail/templates` — list rows `{id, name, subject_template,
  variables, sent_count, updated_at}` (no `body_template`); `variables` are
  the `{{…}}` placeholders the template actually uses.
- `POST /api/admin/mail/templates` — `{name, subject_template, body_template}`
  → full row (incl. `body_template`).
- `GET /api/admin/mail/templates/{id}` — full row.
- `PUT /api/admin/mail/templates/{id}` — `{name, subject_template,
  body_template}` → full row (`sent_count` is preserved).
- `DELETE /api/admin/mail/templates/{id}` — `{"status": "deleted"}`; already
  sent emails keep their history (deleting never rewrites the archive).
- `POST /api/admin/mail/templates/preview` — `{template_id, context}` →
  `{subject, body}`. **The page renders previews client-side** and never
  calls this endpoint; it exists for parity.
- Placeholder rules (page and service identical): `{{var}}` is replaced when
  the context carries a non-null value; unknown/absent placeholders stay
  visible (`{{nope}}` remains `{{nope}}` — a typo should be noticeable).
  Supported: `{{email}} {{name}} {{migration_link}} {{migration_expires_at}}
  {{pro_link}} {{pro_expires_at}}`.
- `POST /api/admin/users/{id}/send-template` — `{template_id}` →
  `{"id", "status": "sent", "migration_link": url|null,
  "migration_expires_at": iso|null, "pro_link": url|null,
  "pro_expires_at": iso|null}`; `502 {"detail": "send failed"}` on
  upstream failure; `503` plain text `mail sending not configured`; `404` for
  unknown user/template. Sends the rendered mail from the admin mailbox to
  the user; migration-link templates mint a fresh one-time link and
  pro-link templates mint a fresh one-time free-Pro-month gift link (each
  invalidates any previous link of its kind for that user; a template may
  carry both).
- `GET /api/admin/users/{id}/emails` — the user's email history, newest
  first: `{emails: [{id, direction, to_addr, subject, status, template_name,
  read_at, created_at}]}`.

Mail inbox (all scoped to `hello@pagepocket.app`):

- `GET /api/admin/mail?address=&before=&limit=` — newest-first list page;
  rows are `{id, direction: "in"|"out", counterparty, subject, preview,
  read_at, created_at}` plus `unread_count` (unread inbound for the badge).
  `address=` filters server-side on the counterparty address; `before=` is the
  created_at cursor for "Load more"; `limit=` defaults to 25 (the UI page size).
- `GET /api/admin/mail/{id}` — full row `{id, direction, from_addr, to_addr,
  subject, text_body, html_body, attachments, status, error, read_at,
  created_at}`. **Reading a message marks it read server-side** (inbound only,
  `read_at` stamped) — the UI just reflects the payload.
- `POST /api/admin/mail/send` — `{to, subject, text, html?}` → `{"id",
  "status"}`; `502 {"detail": "send failed"}` on upstream failure; `503`
  plain text `mail sending not configured` when no send worker is configured.
  The compose UI sends plain text only (`html` is never generated here).
- Mail ingest (Cloudflare Email Worker → admin-service) is server-to-server;
  the dashboard never touches it.
- Errors are JSON `{"detail": "..."}` with 401/404/405/500 (mail send also
  uses 400/502/503); datetimes are UTC ISO-8601 `Z` strings or null. All UI
  timestamps are rendered as `YYYY-MM-DD HH:MM` UTC.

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

DB access behind this UI: `pagepocket_admin` holds the canonical grant set
defined once in `scripts/prod/lib-admin-grants.sh` — read-only on user
data, plus SELECT+INSERT+UPDATE on `auth_db.migration_tokens` and
`auth_db.pro_grant_tokens` (the migration- and free-Pro-gift-link rows) and
the mail inbox grants (`scripts/prod/README.md` §19a). Provisioned by
`scripts/prod/create-admin-db-user.sh`; after any run, check with
`verify-admin-grants.sh` + `smoke-admin.sh`.

**Missing-grant errors.** When admin-service hits a MySQL permission denial
it answers a JSON 500 `{"error":"admin_grant_missing","table",...,"hint"}`;
`errorMessageFromBody` in `app.js` turns that into the panel's error text
("admin DB user missing grants — run scripts/prod/create-admin-db-user.sh
--yes on the host (table: …)") instead of `Internal Server Error`. Focused
test (no dependencies, not deployed):
`node scripts/prod/admin-page/error-message.test.mjs`. Manual check with
the harness mock server: make a mail route answer 500 with that JSON body
and confirm the users and mail panels show the fix command.

## Mail templates + send-from-user

- **Templates list** (`#/templates`): one row per template — name, the
  template's variable chips (`{{email}}` …), `sent N×`, last-updated UTC and
  Edit/Delete buttons; "New template" in the header; Refresh reloads. Delete
  is confirm-then-DELETE; for templates with `sent_count > 0` the confirm
  text notes that **emails already sent keep their history**.
- **Template editor** (modal, same pattern as the migration-link modal):
  Name / Subject / Body (monospace textarea), a variable cheat-sheet whose
  chips **insert `{{var}}` at the body textarea's cursor** (selectionStart
  splice), and a **Preview toggle** that renders subject + body client-side
  against sample data (`user@example.com`, `Sample User`, sample migration
  link, sample Pro gift link, `2027-01-13`) with the same placeholder rules
  as the server — unknown placeholders stay visible. Save POSTs/PUTs `{name,
  subject_template, body_template}` with inline validation errors (Name /
  Subject / Body required); the Save button is disabled while in flight.
  Closing with unsaved changes asks for confirmation (pristine modals close
  silently). Edits fetch the full row first — list rows lack `body_template`.
- **Send email panel** (user detail, after the account/migration metadata):
  a template `<select>` (options carry name + sent count), a **live preview**
  of the rendered subject/body against the REAL user data (name falls back to
  the email local-part; `{{migration_link}}` / `{{migration_expires_at}}` and
  `{{pro_link}}` / `{{pro_expires_at}}` stay visible as-is — they are minted
  on send, which the notes below the panel cover — one per link kind, shown
  only while the selected template references it). List rows omit
  `body_template`, so selecting a template fetches the
  full row from `GET /api/admin/mail/templates/{id}` (per-id cache in
  `state.templates.full`, kept fresh at the template save/delete sites);
  Send stays disabled until the row resolves, fetch failures render inline
  (re-selecting retries). Send POSTs `{template_id}`; success
  shows a toast (with a link-generated note when a migration link and/or a
  Pro gift link was minted), refreshes the email history panel and the inbox unread badge;
  404/502/503 details render inline and re-enable the button (disabled while
  in flight — no double POSTs).
- **Email history panel** (user detail): newest-first rows from
  `GET /api/admin/users/{id}/emails` — direction arrow, subject, status dot
  (red for failed sends), template badge when sent from a template, recipient
  and UTC date; every row links to `#/inbox/{id}`; empty state when the user
  has received no mail. Refreshed after each send.
- **Inbox detail**: when the message was sent from a template, a small
  `Template: X` line appears in the meta area (`template_name` comes with the
  detail payload).

## Mail inbox

- **List** (`#/inbox`): newest-first rows with a direction arrow (`←` inbound,
  `→` outbound), the counterparty (sender for inbound, recipient for outbound),
  subject (fallback `(no subject)`), a muted preview and the UTC date.
  Unread inbound mail (`read_at == null`) renders bold with an accent dot.
  The search box refetches with `?address=` (debounced); "Load more" appends
  the next page using the `before=` cursor; Refresh reloads. Every visit to
  `#/inbox` refetches the list and the badge.
- **Unread badge**: shown on the Inbox nav item, taken from `unread_count` in
  the list payload; refreshed when the inbox is visited, after reading an
  inbound message and after sending.
- **Detail** (`#/inbox/{id}`): full subject, direction badge, From/To/date
  meta line, a red failure line for outbound sends that failed (`status` /
  `error`), the attachment list (filename + size — **attachments are stored as
  metadata only in v1**, they cannot be downloaded from the console), and the
  message body. Buttons: Reply and Back to inbox.
- **XSS-safe body rendering** — email content is attacker-controlled, so it is
  never `innerHTML`'d into the page: `text_body` is rendered in a `<pre>` via
  text nodes; if only `html_body` exists, the HTML is rendered inside a fully
  sandboxed iframe (`sandbox` attribute with **no** `allow-scripts` and no
  `allow-same-origin` — opaque origin, scripts disabled), content passed via
  `srcdoc`. When both bodies exist the text version wins.
- **Compose / Reply**: Compose button in the list header; Reply (in the
  detail) prefills To with the counterparty and the subject as `Re: …`
  (canonical prefix, no `Re: Re:`). Send POSTs `{to, subject, text}` and — on
  success — shows a toast and navigates to the sent item. The send button is
  disabled while in flight; 400/502/503 details render inline in the modal
  (the 503 body is plain text and is surfaced as-is).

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
the UI shell is still testable. For a full smoke test including the mail and
template endpoints, run the `/tmp`-based harness mock server (`mock_server.py`)
— it serves the same JSON contracts (users, migration links, the mail inbox,
the template store with CRUD + preview, per-user send-template with
controllable send failures, and email history) plus the static page on port
8619. The pure helpers, row builders, modal builders, preview renderer and
panel builders are exported from `app.js` and unit-tested in Node (`test.mjs`
in that harness).
