// PagePocket admin console — dependency-free static page (ES module, vanilla JS).
// Sections: 1) pure helpers  2) API  3) state & columns  4) rendering  5) router/init.
// All user-originated strings go through createElement/textContent — never innerHTML.

/* ================= 1. Pure helpers (exported for unit tests) ================= */

const missing = (v) => v === null || v === undefined || v === "";

/** ISO-8601 string (Z or offset) → epoch ms, or null for null/blank/invalid. */
export function parseMs(v) {
  if (missing(v)) return null;
  const t = Date.parse(v);
  return Number.isNaN(t) ? null : t;
}

/** ISO-8601 UTC datetime → "YYYY-MM-DD HH:MM" (UTC), or "—". */
export function fmtDateTime(v) {
  const t = parseMs(v);
  if (t === null) return "—";
  const d = new Date(t);
  const p = (n) => String(n).padStart(2, "0");
  return (
    `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())}` +
    ` ${p(d.getUTCHours())}:${p(d.getUTCMinutes())}`
  );
}

/** Epoch ms → "42s ago" style relative time; falls back to the absolute date after 30 days. */
export function fmtRelAgo(ms, now = Date.now()) {
  if (ms === null) return "—";
  const s = Math.max(0, Math.round((now - ms) / 1000));
  if (s < 5) return "just now";
  const ago = (n, u) => `${Math.floor(n)}${u} ago`;
  if (s < 60) return ago(s, "s");
  if (s < 3600) return ago(s / 60, "m");
  if (s < 86400) return ago(s / 3600, "h");
  if (s < 86400 * 30) return ago(s / 86400, "d");
  return fmtDateTime(new Date(ms).toISOString());
}

export function fmtNumber(v) {
  if (missing(v)) return "—";
  const n = Number(v);
  return Number.isFinite(n) ? n.toLocaleString("en-US") : "—";
}

/** MB value → display string, 2 decimals below 100, 1 decimal above. */
export function fmtMb(v) {
  if (missing(v)) return "—";
  const n = Number(v);
  return Number.isFinite(n) ? `${n.toFixed(n >= 100 ? 1 : 2)} MB` : "—";
}

/** Byte count → "512 B" / "2.0 KB" / "3.00 MB". */
export function fmtSize(bytes) {
  if (missing(bytes)) return "—";
  const b = Number(bytes);
  if (!Number.isFinite(b) || b < 0) return "—";
  return b < 1024
    ? `${Math.round(b)} B`
    : b < 1024 * 1024
      ? `${(b / 1024).toFixed(1)} KB`
      : `${(b / (1024 * 1024)).toFixed(2)} MB`;
}

/** |meter − actual| in MB; 0 (i.e. "no verdict") when either side is missing/non-numeric. */
export function mbDiff(a, b) {
  if (missing(a) || missing(b)) return 0;
  const x = Number(a),
    y = Number(b);
  return Number.isFinite(x) && Number.isFinite(y) ? Math.abs(x - y) : 0;
}

function typedValue(row, key, type) {
  let v = row?.[key];
  if (type === "bool") v = v === true ? 1 : v === false ? 0 : null;
  if (type === "date") v = parseMs(v);
  return v;
}

const isBlank = (v) => v === null || v === undefined;

/** Comparator factory: dir 1 = asc, -1 = desc. Dates by epoch ms, numbers/bools
 *  numerically, strings locale-aware case-insensitively. Null/invalid values
 *  always sort LAST, in both directions. */
export function makeComparator(key, type = "string", dir = 1) {
  return (a, b) => {
    const va = typedValue(a, key, type);
    const vb = typedValue(b, key, type);
    const blankA = isBlank(va),
      blankB = isBlank(vb);
    if (blankA && blankB) return 0;
    if (blankA) return 1;
    if (blankB) return -1;
    const c =
      type === "number" || type === "bool" || type === "date"
        ? va - vb
        : String(va).localeCompare(String(vb), undefined, {
            sensitivity: "base",
            numeric: true,
          });
    return c * dir;
  };
}

export function sortRows(rows, key, type = "string", dir = 1) {
  return [...rows].sort(makeComparator(key, type, dir));
}

/** Client-side filter: substring match on email or name, case-insensitive, null-safe. */
export function matchesFilter(u, q) {
  const needle = String(q ?? "")
    .trim()
    .toLowerCase();
  if (!needle) return true;
  return [u?.email, u?.name].some((f) =>
    String(f ?? "")
      .toLowerCase()
      .includes(needle),
  );
}

/** Sign-up origin (users.created_via) → badge spec { label, cls, title },
 *  or null for null/unknown values (legacy accounts) — rendered as "—". */
export function originBadgeSpec(v) {
  if (v === "google")
    return {
      label: "Google",
      cls: "origin-google",
      title: "Account created via Google sign-in",
    };
  if (v === "password")
    return {
      label: "Password",
      cls: "origin-password",
      title: "Account created via the password form",
    };
  return null;
}

/* ================= 2. API ================= */

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

/** GET a relative /api/admin path; same-origin credentials so the browser replays nginx basic auth. The admin token is injected by nginx (X-Admin-Token) — never sent by JS. */
async function apiGet(path) {
  let res;
  try {
    res = await fetch(path, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" },
    });
  } catch {
    throw new ApiError("Network error — could not reach the API.", 0);
  }
  return parseJsonResponse(res);
}

/** POST a JSON body to a relative /api/admin path (exported for the Node UI
 *  harness). Same auth posture as apiGet: the X-Admin-Token comes from nginx,
 *  the browser only replays basic auth via same-origin credentials. */
export async function apiPost(path, body) {
  let res;
  try {
    res = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify(body ?? {}),
    });
  } catch {
    throw new ApiError("Network error — could not reach the API.", 0);
  }
  return parseJsonResponse(res);
}

/** Shared response handling: JSON body if present, ApiError(detail) on !ok. */
async function parseJsonResponse(res) {
  let body = null;
  try {
    body = await res.json();
  } catch {
    /* non-JSON body */
  }
  if (!res.ok) {
    const detail =
      body && typeof body.detail === "string" && body.detail
        ? body.detail
        : null;
    throw new ApiError(
      detail || `Request failed (HTTP ${res.status}).`,
      res.status,
    );
  }
  return body;
}

const api = {
  users: () => apiGet("/api/admin/users"),
  user: (id) => apiGet(`/api/admin/users/${encodeURIComponent(id)}`),
  userPages: (id) => apiGet(`/api/admin/users/${encodeURIComponent(id)}/pages`),
  migrationLink: (id) =>
    apiPost(`/api/admin/users/${encodeURIComponent(id)}/migration-link`),
};

/* ================= 3. State & column definitions ================= */

const FREE_QUOTA_MB = 500;
const HOT_MB = 400; // ≥80% of the free quota
const DRIFT_MB = 1; // meter vs actual tolerance
// users.created_via → detail-panel wording (null/unknown → "Unknown").
const CREATED_VIA_LABELS = {
  google: "Google login",
  password: "Password form",
};

const USER_COLS = [
  { key: "email", label: "Email", type: "string" },
  { key: "name", label: "Name", type: "string" },
  { key: "created_via", label: "Sign-up", type: "string" },
  { key: "created_at", label: "Created", type: "date" },
  { key: "last_login_at", label: "Last Login", type: "date" },
  { key: "last_download_at", label: "Last Download", type: "date" },
  { key: "total_downloads", label: "Downloads", type: "number" },
  { key: "total_mb", label: "MB Used", type: "number" },
];

const PAGE_COLS = [
  { key: "title", label: "Title", type: "string" },
  { key: "url", label: "URL", type: "string" },
  { key: "size_mb", label: "Size", type: "number" },
  { key: "archived_at", label: "Archived", type: "date" },
  { key: "search_indexed", label: "Indexed", type: "bool" },
];

const state = {
  users: [],
  usersStatus: "loading", // loading | ready | error
  usersError: null,
  usersLoadedAt: null,
  sort: { key: "created_at", dir: -1 }, // default: Created desc
  filter: "",
  detail: {
    userId: null,
    user: null, // endpoint 2 body: { user, stats }
    pages: null, // endpoint 3 pages array
    status: "idle", // idle | loading | ready | error
    error: null,
    pagesError: null,
    pageSort: { key: "archived_at", dir: -1 }, // default: Archived desc
  },
};

/* ================= 4. Rendering ================= */

const $ = (id) => document.getElementById(id);

/** DOM builder — every child becomes a text node or an element; data is never parsed as HTML. */
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on") && typeof v === "function")
      node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return node;
}

function colType(cols, key) {
  return cols.find((c) => c.key === key)?.type ?? "string";
}

function relSpan(ms, prefix = "") {
  const title = ms === null ? null : `${fmtDateTime(ms)} UTC`;
  return el(
    "span",
    {
      class: "rel",
      "data-rel-epoch": ms === null ? "" : String(ms),
      "data-rel-prefix": prefix,
      title,
    },
    prefix + fmtRelAgo(ms),
  );
}

function tickRelTimes() {
  const now = Date.now();
  document.querySelectorAll("[data-rel-epoch]").forEach((n) => {
    if (!n.dataset.relEpoch) return;
    const ms = Number(n.dataset.relEpoch);
    if (Number.isFinite(ms))
      n.textContent = (n.dataset.relPrefix || "") + fmtRelAgo(ms, now);
  });
}

function errorContent(err, retry) {
  const unauthorized = err instanceof ApiError && err.status === 401;
  const msg = unauthorized
    ? "Unauthorized — check admin auth."
    : err?.message || "Something went wrong.";
  return el(
    "div",
    { class: "error-inner" },
    el("p", { class: "error-msg" }, msg),
    el("button", { type: "button", class: "btn", onclick: retry }, "Retry"),
  );
}

function copyBtn(text) {
  const btn = el(
    "button",
    { type: "button", class: "btn btn-sm", title: "Copy to clipboard" },
    "Copy",
  );
  btn.addEventListener("click", async () => {
    let ok = true;
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // execCommand fallback for non-secure contexts (local http preview).
      try {
        const ta = Object.assign(document.createElement("textarea"), {
          value: text,
        });
        ta.style.cssText = "position:fixed;opacity:0";
        document.body.append(ta);
        ta.select();
        ok = document.execCommand("copy");
        ta.remove();
      } catch {
        ok = false;
      }
    }
    btn.textContent = ok ? "Copied ✓" : "Copy failed";
    setTimeout(() => {
      btn.textContent = "Copy";
    }, 1500);
  });
  return btn;
}

function planBadge(plan) {
  const p = missing(plan) ? "unknown" : String(plan);
  return el(
    "span",
    { class: `badge plan-${p.toLowerCase()}`, title: `Plan: ${p}` },
    p,
  );
}

/* ----- one-time Google migration link (google-only-auth) ----- */

// Static explainer shown inside the link modal — wording owned by ops.
const MIGRATION_NOTE =
  "One-time link. The user opens it, signs in with Google, and their account (data included) " +
  "switches to Google sign-in. Their email becomes their Google email if it differs. " +
  "Send this link privately.";

/** Small modal for a generated migration link (or the failure to make one).
 *  Exported for the Node UI harness. Success payload: {url, expires_at,
 *  user_email}; failure payload: {error}. Build-only — closes itself. */
export function openMigrationLinkModal(payload) {
  const box = el("div", {
    class: "modal-box",
    role: "dialog",
    "aria-label": "Migration link",
  });
  box.append(el("h3", { class: "modal-title" }, "Migration link"));

  if (payload.url) {
    const urlInput = el("input", {
      type: "text",
      class: "migration-url mono",
      readonly: true,
      "aria-label": "Migration link URL",
      value: payload.url,
      onclick: (e) => e.target.select(),
    });
    box.append(
      payload.user_email
        ? el("p", { class: "modal-context" }, payload.user_email)
        : null,
      el("div", { class: "migration-url-row" }, urlInput, copyBtn(payload.url)),
      el(
        "p",
        { class: "modal-meta" },
        `Expires: ${fmtDateTime(payload.expires_at)} UTC`,
      ),
      el("p", { class: "modal-note" }, MIGRATION_NOTE),
    );
  } else {
    box.append(
      el(
        "p",
        { class: "modal-error" },
        payload.error || "Something went wrong.",
      ),
    );
  }

  const close = () => overlay.remove();
  box.append(
    el(
      "div",
      { class: "modal-actions" },
      el("button", { type: "button", class: "btn", onclick: close }, "Close"),
    ),
  );
  const overlay = el(
    "div",
    {
      class: "modal-overlay",
      onclick: (e) => {
        if (e.target === overlay) close();
      },
    },
    box,
  );
  document.body.append(overlay);
  return overlay;
}

/** Generate-link action for the detail panel: disables the button while the
 *  POST is in flight, then opens the modal with the link — or the error
 *  (404 detail / network / 5xx) inline inside the same modal. */
async function generateMigrationLink(user, btn) {
  const userId = String(user.id ?? "");
  btn.disabled = true;
  let payload;
  try {
    payload = await api.migrationLink(userId);
  } catch (err) {
    payload = { error: err?.message || "Something went wrong." };
  } finally {
    btn.disabled = false;
  }
  if (state.detail.userId !== userId) return; // navigated away meanwhile
  openMigrationLinkModal(payload);
}

function originBadge(createdVia) {
  const spec = originBadgeSpec(createdVia);
  if (!spec)
    return el(
      "span",
      { class: "muted", title: "Unknown sign-up origin (legacy account)" },
      "—",
    );
  return el(
    "span",
    { class: `badge ${spec.cls}`, title: spec.title },
    spec.label,
  );
}

function meter(mb) {
  const n = Number(mb);
  const pct = Number.isFinite(n)
    ? Math.max(0, Math.min(100, (n / FREE_QUOTA_MB) * 100))
    : 0;
  const cls =
    pct >= 80 ? "meter-fill hot" : pct >= 60 ? "meter-fill warm" : "meter-fill";
  const attrs = {
    class: "meter",
    role: "img",
    "aria-label": `${pct.toFixed(0)}% of ${FREE_QUOTA_MB} MB free quota used`,
  };
  return el(
    "div",
    attrs,
    el("div", { class: cls, style: `width:${pct.toFixed(1)}%` }),
  );
}

/** Sortable table head shared by both tables. */
function renderHead(thead, cols, sort, onToggle) {
  const tr = el("tr");
  for (const c of cols) {
    const active = sort.key === c.key;
    const arrow = active ? (sort.dir === 1 ? " ▲" : " ▼") : "";
    const th = el(
      "th",
      {
        scope: "col",
        class: active ? "sort-active" : "sortable",
        title: `Sort by ${c.label}`,
        role: "button",
        tabindex: "0",
        "aria-sort": active
          ? sort.dir === 1
            ? "ascending"
            : "descending"
          : null,
        onclick: () => onToggle(c.key),
        onkeydown: (e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            onToggle(c.key);
          }
        },
      },
      c.label + (c.type === "date" ? " (UTC)" : ""),
      arrow ? el("span", { class: "arrow" }, arrow) : null,
    );
    tr.append(th);
  }
  thead.replaceChildren(tr);
}

/* ----- users list ----- */

// Exported for the Node UI harness (needs_migration badge + row-link wiring).
export function userRow(u) {
  const href = `#/user/${encodeURIComponent(u.id)}`;
  const drift = mbDiff(u.total_mb, u.stored_mb);
  const hot = Number(u.total_mb) >= HOT_MB;

  const emailCell = el(
    "td",
    {},
    el("a", { class: "rowlink", href }, u.email || "(no email)"),
    u.is_verified
      ? el("span", { class: "dot dot-ok", title: "Email verified" }, "✓")
      : el("span", { class: "dot dot-no", title: "Not verified" }, "?"),
  );

  const nameCell = el(
    "td",
    {},
    u.name || "—",
    planBadge(u.plan),
    // Password-only account: eligible for a one-time Google migration link.
    u.needs_migration
      ? el(
          "span",
          {
            class: "badge badge-warn",
            title:
              "Password-only account — can be switched to Google sign-in via a one-time migration link",
          },
          "migrate",
        )
      : null,
  );

  const mbCell = el(
    "td",
    { class: hot ? "num mb-hot" : "num" },
    fmtMb(u.total_mb),
    hot
      ? el(
          "span",
          {
            class: "warn",
            title: `≥80% of the ${FREE_QUOTA_MB} MB free quota used`,
          },
          " ⚠",
        )
      : null,
    drift > DRIFT_MB
      ? el(
          "span",
          {
            class: "warn",
            title: `Meter/actual drift: meter ${fmtMb(u.total_mb)} vs stored ${fmtMb(u.stored_mb)}`,
          },
          " ⚠",
        )
      : null,
  );

  const tr = el(
    "tr",
    { class: "user-row" },
    emailCell,
    nameCell,
    el("td", {}, originBadge(u.created_via)),
    el("td", { class: "mono" }, fmtDateTime(u.created_at)),
    el("td", { class: "mono" }, fmtDateTime(u.last_login_at)),
    el("td", { class: "mono" }, fmtDateTime(u.last_download_at)),
    el("td", { class: "num" }, fmtNumber(u.total_downloads)),
    mbCell,
  );

  // The Email anchor carries the real hash href, so middle/⌘/ctrl/shift-click
  // work natively on it; the row handlers extend the same behaviour to the row.
  tr.addEventListener("click", (e) => {
    if (e.target.closest("a")) return; // anchor handles everything natively
    if (e.metaKey || e.ctrlKey || e.shiftKey)
      window.open(href, "_blank", "noopener");
    else location.hash = href;
  });
  tr.addEventListener("auxclick", (e) => {
    if (e.button === 1 && !e.target.closest("a"))
      window.open(href, "_blank", "noopener");
  });
  return tr;
}

function renderSummary() {
  const users = state.users;
  const filtered = users.filter((u) => matchesFilter(u, state.filter));
  const sum = (k) => users.reduce((acc, u) => acc + (Number(u?.[k]) || 0), 0);
  const parts = [`${fmtNumber(users.length)} users`];
  if (filtered.length !== users.length)
    parts.push(`${fmtNumber(filtered.length)} shown`);
  parts.push(
    `Σ downloads ${fmtNumber(sum("total_downloads"))}`,
    `Σ metered ${fmtMb(sum("total_mb"))}`,
    `Σ actual stored ${fmtMb(sum("stored_mb"))}`,
  );
  const nodes = parts.flatMap((p, i) =>
    i ? [el("span", { class: "sep" }, "·"), p] : [p],
  );
  nodes.push(
    el("span", { class: "sep" }, "·"),
    relSpan(state.usersLoadedAt, "updated "),
  );
  $("list-summary").replaceChildren(...nodes);
}

function toggleListSort(key) {
  const s = state.sort;
  if (s.key === key) s.dir = -s.dir;
  else {
    s.key = key;
    s.dir = colType(USER_COLS, key) === "string" ? 1 : -1;
  }
  renderList();
}

function renderList() {
  const { usersStatus, usersError, filter, sort } = state;
  const ready = usersStatus === "ready";

  $("list-loading").hidden = usersStatus !== "loading";
  $("list-error").hidden = usersStatus !== "error";
  $("users-table").hidden = !ready;
  $("list-empty").hidden = true;
  $("list-summary").hidden = !ready;
  $("refresh-btn").disabled = usersStatus === "loading";

  if (usersStatus === "error") {
    $("list-error").replaceChildren(
      errorContent(usersError, () => loadUsers()),
    );
    return;
  }
  if (!ready) return;

  renderSummary();
  renderHead($("users-thead"), USER_COLS, sort, toggleListSort);

  const rows = sortRows(
    state.users.filter((u) => matchesFilter(u, filter)),
    sort.key,
    colType(USER_COLS, sort.key),
    sort.dir,
  );
  $("users-tbody").replaceChildren(...rows.map(userRow));

  const empty = $("list-empty");
  empty.hidden = rows.length > 0;
  if (!rows.length) {
    empty.replaceChildren(
      el("p", {}, filter ? "No users match the filter." : "No users."),
    );
  }
}

async function loadUsers() {
  state.usersStatus = "loading";
  renderList();
  try {
    const body = await api.users();
    if (!body || !Array.isArray(body.users))
      throw new ApiError("Unexpected API response (missing users array).", 0);
    state.users = body.users;
    state.usersLoadedAt = Date.now();
    state.usersStatus = "ready";
  } catch (err) {
    state.usersError = err;
    state.usersStatus = "error";
  }
  renderList();
}

/* ----- user detail ----- */

function safeHref(u) {
  if (typeof u !== "string") return null;
  try {
    const parsed = new URL(u);
    return parsed.protocol === "http:" || parsed.protocol === "https:"
      ? u
      : null;
  } catch {
    return null;
  }
}

function detailHeader(user) {
  const chips = [
    user.has_google &&
      el("span", { class: "chip", title: "Has Google account" }, "Google"),
    user.has_password &&
      el("span", { class: "chip", title: "Has password" }, "Password"),
  ].filter(Boolean);
  if (!chips.length)
    chips.push(
      el(
        "span",
        { class: "chip chip-muted", title: "No auth method on record" },
        "No auth method",
      ),
    );
  return el(
    "header",
    { class: "detail-head" },
    el("a", { class: "backlink", href: "#/" }, "← All users"),
    el("h1", {}, user.email || "(no email)"),
    el(
      "div",
      { class: "detail-sub" },
      el("span", {}, user.name || "—"),
      planBadge(user.plan),
      user.is_verified
        ? el(
            "span",
            { class: "badge badge-ok", title: "Email verified" },
            "verified",
          )
        : el(
            "span",
            { class: "badge badge-warn", title: "Email not verified" },
            "unverified",
          ),
      ...chips,
    ),
  );
}

function metaPanel(user, stats) {
  const s = stats ?? {};
  const dd = (label, ...nodes) => [el("dt", {}, label), el("dd", {}, ...nodes)];
  const utc = (v) => [
    el("span", { class: "mono" }, fmtDateTime(v)),
    el("span", { class: "tz" }, "UTC"),
  ];
  const id = String(user.id ?? "");
  const drift = mbDiff(s.total_mb, s.stored_mb);

  const dl = el(
    "dl",
    { class: "meta" },
    ...dd("User ID", el("span", { class: "mono" }, id), copyBtn(id)),
    ...dd("Created via", CREATED_VIA_LABELS[user.created_via] ?? "Unknown"),
    // Password-only accounts only: issue a one-time Google migration link.
    ...(user.needs_migration
      ? [
          ...dd(
            "Migration",
            el(
              "button",
              {
                type: "button",
                class: "btn btn-sm",
                title:
                  "Generate a one-time link that switches this account to Google sign-in",
                onclick: (e) => generateMigrationLink(user, e.currentTarget),
              },
              "Generate migration link",
            ),
          ),
        ]
      : []),
    ...dd("Created", ...utc(user.created_at)),
    ...dd("Last login", ...utc(user.last_login_at)),
    ...dd(
      "Token version",
      el("span", { class: "mono" }, String(user.token_version ?? "—")),
    ),
    ...dd("Total downloads", fmtNumber(s.total_downloads)),
    ...dd("Last download", ...utc(s.last_download_at)),
    ...dd("Pages this month", fmtNumber(s.pages_this_month)),
    ...dd("Quota reset", ...utc(s.quota_reset_at)),
    ...dd(
      "MB used (meter)",
      meter(s.total_mb),
      el(
        "span",
        { class: "muted" },
        `${fmtMb(s.total_mb)} of ${FREE_QUOTA_MB} MB free quota`,
      ),
    ),
    ...dd("MB stored (actual)", fmtMb(s.stored_mb)),
  );

  const panel = el(
    "section",
    { class: "panel" },
    el("h2", {}, "Account & usage"),
    dl,
  );
  if (drift > DRIFT_MB) {
    panel.append(
      el(
        "p",
        {
          class: "warnline",
          title:
            "The usage meter can drift from the true sum of stored page sizes.",
        },
        `⚠ Meter shows ${fmtMb(s.total_mb)} but actual stored size is ${fmtMb(s.stored_mb)} (difference ${drift.toFixed(2)} MB).`,
      ),
    );
  }
  return panel;
}

function togglePageSort(key) {
  const s = state.detail.pageSort;
  if (s.key === key) s.dir = -s.dir;
  else {
    s.key = key;
    s.dir = colType(PAGE_COLS, key) === "string" ? 1 : -1;
  }
  renderDetail();
}

function pageRow(p) {
  const href = safeHref(p.url);
  const title = p.title || p.url || "(untitled)";
  return el(
    "tr",
    {},
    el("td", { class: "page-title", title }, title),
    el(
      "td",
      { class: "page-url" },
      href
        ? el(
            "a",
            {
              href,
              target: "_blank",
              rel: "noopener noreferrer",
              title: p.url,
            },
            p.url,
          )
        : el("span", { class: "muted", title: p.url }, p.url ?? "—"),
    ),
    el("td", { class: "num" }, fmtSize(p.size_bytes)),
    el("td", { class: "mono" }, fmtDateTime(p.archived_at)),
    p.search_indexed
      ? el("td", { class: "ok", title: "Search-indexed" }, "✓")
      : el("td", { class: "muted", title: "Not indexed" }, "–"),
  );
}

function pagesPanel() {
  const d = state.detail;
  const panel = el("section", { class: "panel" });

  if (d.pagesError) {
    panel.append(
      el("h2", {}, "Downloaded websites"),
      el(
        "div",
        { class: "errorbox" },
        errorContent(d.pagesError, () => loadDetail(d.userId)),
      ),
    );
    return panel;
  }

  const pages = Array.isArray(d.pages) ? d.pages : [];
  panel.append(el("h2", {}, `Downloaded websites (${pages.length})`));
  if (!pages.length) {
    panel.append(el("p", { class: "empty" }, "No downloads yet."));
    return panel;
  }

  const table = el("table", { class: "data" });
  const thead = el("thead");
  renderHead(thead, PAGE_COLS, d.pageSort, togglePageSort);
  const rows = sortRows(
    pages,
    d.pageSort.key,
    colType(PAGE_COLS, d.pageSort.key),
    d.pageSort.dir,
  );
  const tbody = el("tbody");
  for (const r of rows) tbody.append(pageRow(r));
  table.append(thead, tbody);
  panel.append(table);
  return panel;
}

function renderDetail() {
  const root = $("view-detail");
  const d = state.detail;

  if (d.status === "loading" || d.status === "idle") {
    root.replaceChildren(el("p", { class: "loading" }, "Loading user…"));
    return;
  }
  if (d.status === "error") {
    root.replaceChildren(
      el("a", { class: "backlink", href: "#/" }, "← All users"),
      el(
        "div",
        { class: "errorbox" },
        errorContent(d.error, () => loadDetail(d.userId)),
      ),
    );
    return;
  }

  const { user = {}, stats = null } = d.user ?? {};
  root.replaceChildren(
    detailHeader(user),
    metaPanel(user, stats ?? {}),
    pagesPanel(),
  );
}

async function loadDetail(userId) {
  const d = state.detail;
  Object.assign(d, {
    userId,
    status: "loading",
    error: null,
    pagesError: null,
    user: null,
    pages: null,
  });
  renderDetail();

  // Endpoint 2 and 3 in parallel; each failure handled independently.
  const [userRes, pagesRes] = await Promise.allSettled([
    api.user(userId),
    api.userPages(userId),
  ]);

  if (d.userId !== userId) return; // user navigated away meanwhile

  if (userRes.status === "fulfilled") {
    d.user = userRes.value;
    d.status = "ready";
  } else {
    d.error = userRes.reason;
    d.status = "error";
  }
  if (pagesRes.status === "fulfilled") {
    d.pages = Array.isArray(pagesRes.value?.pages) ? pagesRes.value.pages : [];
  } else {
    d.pagesError = pagesRes.reason;
  }
  renderDetail();
}

/* ================= 5. Router & init ================= */

function parseRoute() {
  const h = location.hash || "#/";
  const m = h.match(/^#\/user\/([^/?#]+)\/?$/);
  return m
    ? { view: "detail", userId: decodeURIComponent(m[1]) }
    : { view: "list" };
}

function onRouteChange() {
  const r = parseRoute();
  $("view-list").hidden = r.view !== "list";
  $("view-detail").hidden = r.view !== "detail";
  document.title =
    r.view === "detail"
      ? `User ${r.userId} — PagePocket Admin`
      : "PagePocket Admin";
  if (r.view === "detail" && state.detail.userId !== r.userId)
    loadDetail(r.userId);
}

function init() {
  $("refresh-btn").addEventListener("click", () => loadUsers());
  $("search").addEventListener("input", (e) => {
    state.filter = e.target.value;
    renderList();
  });
  renderHead($("users-thead"), USER_COLS, state.sort, toggleListSort);
  window.addEventListener("hashchange", onRouteChange);
  setInterval(tickRelTimes, 30000);
  onRouteChange();
  if (parseRoute().view === "list") loadUsers();
}

// Guard so the pure helpers can be imported (and unit-tested) in Node.
if (typeof document !== "undefined") {
  if (document.readyState === "loading")
    document.addEventListener("DOMContentLoaded", init);
  else init();
}
