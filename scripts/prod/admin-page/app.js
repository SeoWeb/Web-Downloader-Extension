// PagePocket admin console — dependency-free static page (ES module, vanilla JS).
// Sections: 1) pure helpers  2) API  3) state & columns  4) rendering
//           5) mail inbox  5b) mail templates  6) router/init.
// All user-originated strings (including email content) go through
// createElement/textContent — never innerHTML.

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

/* ----- mail inbox helpers (exported for unit tests) ----- */

/** The one mailbox this console serves; mail UI is scoped to it. */
export const MAILBOX_ADDRESS = "hello@pagepocket.app";

/** Server-side search/pagination query for GET /api/admin/mail — leading "?"
 *  included, empty values omitted, "" when nothing is set. before_id rides
 *  along with the before cursor so rows sharing the cursor's second (DATETIME
 *  granularity) cannot straddle pages (the backend's documented tie-break). */
export function mailQuery({ address, before, before_id, limit } = {}) {
  const p = new URLSearchParams();
  if (address) p.set("address", String(address));
  if (before) p.set("before", String(before));
  if (before_id) p.set("before_id", String(before_id));
  if (limit !== null && limit !== undefined && limit !== "")
    p.set("limit", String(limit));
  const s = p.toString();
  return s ? `?${s}` : "";
}

/** Who the mail is to/from from the dashboard's point of view: the sender for
 *  inbound, the recipient for outbound. List rows carry `counterparty`; full
 *  detail rows carry from_addr/to_addr — both supported, null-safe. */
export function mailCounterparty(m) {
  if (m?.counterparty) return m.counterparty;
  return m?.direction === "out" ? m?.to_addr : m?.from_addr;
}

/** Unread = inbound mail nobody opened yet (outbound always counts as read). */
export function isMailUnread(m) {
  return m?.direction === "in" && m?.read_at == null;
}

/** Pagination cursor: created_at of the last (oldest shown) row, else null. */
export function mailCursor(rows) {
  return Array.isArray(rows) && rows.length
    ? rows[rows.length - 1].created_at
    : null;
}

/** Reply prefill for a message: counterparty + canonical "Re:" subject
 *  (never "Re: Re: …", "(no subject)" fallback). */
export function replyPrefill(m) {
  const subj = String(m?.subject ?? "").trim();
  return {
    to: String(mailCounterparty(m) ?? ""),
    subject: subj
      ? /^re:/i.test(subj)
        ? subj
        : `Re: ${subj}`
      : "Re: (no subject)",
  };
}

/* ----- mail template helpers (exported for unit tests) ----- */

/** The six placeholders a template may use. Unknown `{{…}}` placeholders are
 *  left visible on purpose — a typo should be noticeable, not silently empty. */
export const TEMPLATE_VARIABLES = [
  "email",
  "name",
  "migration_link",
  "migration_expires_at",
  "pro_link",
  "pro_expires_at",
];

/** The SAME replacement rules as admin-service: `{{var}}` is replaced when
 *  the context carries a non-null value — matched case-insensitively (the
 *  server lowercases placeholder names AND context keys, so `{{Name}}`
 *  renders exactly like `{{name}}`); unknown/absent placeholders stay as-is. */
export function renderTemplate(str, ctx) {
  const raw = ctx && typeof ctx === "object" ? ctx : {};
  const context = {};
  for (const [k, v] of Object.entries(raw)) context[String(k).toLowerCase()] = v;
  return String(str ?? "").replace(
    /\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}/g,
    (m, key) => {
      const v = context[key.toLowerCase()];
      return v === null || v === undefined ? m : String(v);
    },
  );
}

/** Sample context for the template editor's client-side Preview. */
export const TEMPLATE_SAMPLE_CONTEXT = {
  email: "user@example.com",
  name: "Sample User",
  migration_link: "https://app.pagepocket.app/migrate?token=sample",
  migration_expires_at: "2027-01-13",
  pro_link: "https://app.pagepocket.app/pro?token=sample",
  pro_expires_at: "2027-01-13",
};

/** Real-data context for the per-user live preview: the name falls back to the
 *  email local-part. {{migration_link}} / {{migration_expires_at}} and the
 *  Pro gift pair {{pro_link}} / {{pro_expires_at}} are deliberately NOT in the
 *  context — renderTemplate leaves absent variables visible as-is (a fresh
 *  one-time link is minted on send; the link notes under the send panel
 *  explain that). */
export function userTemplateContext(user) {
  const email = String(user?.email ?? "");
  const local = email.includes("@") ? email.slice(0, email.indexOf("@")) : email;
  return {
    email,
    name: user?.name || local || "user",
  };
}

/** Does the template render a migration link (→ send invalidates the old one)? */
export function templateUsesMigrationLink(t) {
  const haystack = `${t?.subject_template ?? ""}\n${t?.body_template ?? ""}`;
  return /\{\{\s*migration_link\s*\}\}/.test(haystack);
}

/** Does the template render a Pro gift link (→ send invalidates the old one)? */
export function templateUsesProLink(t) {
  const haystack = `${t?.subject_template ?? ""}\n${t?.body_template ?? ""}`;
  return /\{\{\s*pro_link\s*\}\}/.test(haystack);
}

/** Splice `text` into a textarea at the cursor (selectionStart), replacing the
 *  selection when there is one. Node-stub safe: without selection metadata it
 *  appends at the end. Returns the new value. */
export function insertVarAtCursor(ta, text) {
  const value = String(ta?.value ?? "");
  const start =
    typeof ta?.selectionStart === "number" ? ta.selectionStart : value.length;
  const end =
    typeof ta?.selectionEnd === "number" && ta.selectionEnd >= start
      ? ta.selectionEnd
      : start;
  ta.value = value.slice(0, start) + text + value.slice(end);
  const caret = start + text.length;
  if (typeof ta.setSelectionRange === "function") {
    try {
      ta.setSelectionRange(caret, caret);
    } catch {
      /* stub without setSelectionRange */
    }
  }
  return ta.value;
}

/** Confirm text for deleting a template. Templates that have already been
 *  sent note that the sent emails keep their history — deleting the template
 *  never rewrites the archive. */
export function deleteConfirmText(t) {
  const name = String(t?.name ?? "").trim() || "this template";
  const n = Number(t?.sent_count) || 0;
  return n > 0
    ? `Delete template "${name}"? It has been sent ${fmtNumber(n)} time(s) — emails already sent keep their history.`
    : `Delete template "${name}"?`;
}

/** window.confirm when available (browser); auto-yes under the Node harness. */
function askConfirm(msg) {
  return typeof confirm === "function" ? confirm(msg) === true : true;
}

/* ================= 2. API ================= */

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

/** GET a relative /api/admin path; same-origin credentials so the browser replays nginx basic auth. The admin token is injected by nginx (X-Admin-Token) — never sent by JS. Exported for the Node UI harness, which passes absolute URLs. */
export async function apiGet(path) {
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

/** PUT a JSON body to a relative /api/admin path (template edits). Exported
 *  for the Node UI harness. Same auth posture as apiPost. */
export async function apiPut(path, body) {
  let res;
  try {
    res = await fetch(path, {
      method: "PUT",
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

/** DELETE a relative /api/admin path (template deletion). Exported for the
 *  Node UI harness. Same auth posture as apiPost; no request body. */
export async function apiDelete(path) {
  let res;
  try {
    res = await fetch(path, {
      method: "DELETE",
      credentials: "same-origin",
      cache: "no-store",
      headers: { Accept: "application/json" },
    });
  } catch {
    throw new ApiError("Network error — could not reach the API.", 0);
  }
  return parseJsonResponse(res);
}

/** Fallback fix message for an admin_grant_missing body without a hint
 *  (harden-admin-grants D5 — mirrors admin-service's GRANT_MISSING_HINT). */
export const ADMIN_GRANT_MISSING_HINT =
  "admin DB user missing grants — run scripts/prod/create-admin-db-user.sh --yes on the host";

/** Operator-visible message for an error response (exported for unit tests).
 *  `raw` is the response text, `body` its parsed JSON (or null).
 *  - admin-service's self-diagnosed grant failure
 *    ({"error":"admin_grant_missing","table","privilege","hint"}) shows the
 *    hint (or the constant fallback) naming the fix command, plus the table,
 *    instead of a bare "Internal Server Error";
 *  - other bodies: the `detail` string, else the raw text (≤300 chars);
 *  - null when there is nothing to show (caller falls back to the status). */
export function errorMessageFromBody(raw, body) {
  if (body && typeof body === "object" && body.error === "admin_grant_missing") {
    const hint =
      typeof body.hint === "string" && body.hint.trim()
        ? body.hint.trim()
        : ADMIN_GRANT_MISSING_HINT;
    const table =
      typeof body.table === "string" && body.table.trim() ? body.table.trim() : "";
    return table ? `${hint} (table: ${table})` : hint;
  }
  if (body && typeof body.detail === "string" && body.detail) return body.detail;
  return raw ? raw.trim().slice(0, 300) || null : null;
}

/** Shared response handling: JSON body if present, ApiError(detail) on !ok.
 *  Non-JSON error bodies (e.g. the 503 plain-text "mail sending not
 *  configured") surface their raw text as the error message. */
async function parseJsonResponse(res) {
  let raw = null;
  try {
    raw = await res.text();
  } catch {
    /* no body */
  }
  let body = null;
  if (raw) {
    try {
      body = JSON.parse(raw);
    } catch {
      /* non-JSON body */
    }
  }
  if (!res.ok) {
    const detail = errorMessageFromBody(raw, body);
    throw new ApiError(
      detail || `Request failed (HTTP ${res.status}).`,
      res.status,
    );
  }
  return body;
}

export const api = {
  users: () => apiGet("/api/admin/users"),
  user: (id) => apiGet(`/api/admin/users/${encodeURIComponent(id)}`),
  userPages: (id) => apiGet(`/api/admin/users/${encodeURIComponent(id)}/pages`),
  migrationLink: (id) =>
    apiPost(`/api/admin/users/${encodeURIComponent(id)}/migration-link`),
  // Mail inbox (admin-service). Ingest is server-to-server (Cloudflare Email
  // Worker → service) and is never called from this page.
  mailList: (params) => apiGet(`/api/admin/mail${mailQuery(params)}`),
  mailItem: (id) => apiGet(`/api/admin/mail/${encodeURIComponent(id)}`),
  mailSend: (body) => apiPost("/api/admin/mail/send", body),
  // Mail templates (admin-service). Preview is computed client-side — the
  // page never calls the server preview endpoint.
  templates: () => apiGet("/api/admin/mail/templates"),
  template: (id) =>
    apiGet(`/api/admin/mail/templates/${encodeURIComponent(id)}`),
  templateCreate: (body) => apiPost("/api/admin/mail/templates", body),
  templateUpdate: (id, body) =>
    apiPut(`/api/admin/mail/templates/${encodeURIComponent(id)}`, body),
  templateDelete: (id) =>
    apiDelete(`/api/admin/mail/templates/${encodeURIComponent(id)}`),
  sendTemplate: (userId, templateId) =>
    apiPost(`/api/admin/users/${encodeURIComponent(userId)}/send-template`, {
      template_id: templateId,
    }),
  userEmails: (id) =>
    apiGet(`/api/admin/users/${encodeURIComponent(id)}/emails`),
};

/* ================= 3. State & column definitions ================= */

const FREE_QUOTA_MB = 500;
const HOT_MB = 400; // ≥80% of the free quota
const DRIFT_MB = 1; // meter vs actual tolerance
// Page size for GET /api/admin/mail (first page + each "Load more" fetch).
const MAIL_PAGE_LIMIT = 25;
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
    emails: null, // GET /api/admin/users/{id}/emails rows (email history)
    status: "idle", // idle | loading | ready | error
    error: null,
    pagesError: null,
    emailsError: null,
    pageSort: { key: "archived_at", dir: -1 }, // default: Archived desc
  },
  templates: {
    list: [], // GET /api/admin/mail/templates rows (shared cache)
    status: "idle", // idle | loading | ready | error
    error: null,
    loadedAt: null,
    seq: 0, // guards against stale list responses
    full: new Map(), // template id → full row (GET /templates/{id}); list rows omit body_template — send-panel preview cache, kept fresh at the save/delete sites
  },
  mail: {
    emails: [], // accumulated list rows, newest first (incl. "Load more")
    unreadCount: null, // unread inbound, from the list payload → nav badge
    status: "idle", // idle | loading | ready | error
    error: null,
    address: "", // server-side ?address= filter (search box)
    loadedAt: null,
    hasMore: false, // last page filled the limit → "Load more" shown
    loadingMore: false,
    seq: 0, // guards against stale list responses
  },
  mailDetail: {
    id: null,
    mail: null, // full row from GET /api/admin/mail/{id}
    status: "idle", // idle | loading | ready | error
    error: null,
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
  // Pending quota reservations (fix-quota-meter-drift 4.5): the in-flight
  // ingest ledger. Splits "meter > stored" into in-flight vs leaked.
  const pending = Number(u.pending_reservations) || 0;
  const pendingBytes = Number(u.pending_reservation_bytes) || 0;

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

  const driftTitle =
    `Meter/actual drift: meter ${fmtMb(u.total_mb)} vs stored ${fmtMb(u.stored_mb)}` +
    (pending > 0
      ? ` — ${pending} pending reservation${pending === 1 ? "" : "s"} (${fmtSize(pendingBytes)}) in-flight, not leaked`
      : "");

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
            title: driftTitle,
          },
          " ⚠",
        )
      : null,
    pending > 0
      ? el(
          "span",
          {
            class: "muted",
            title: `Pending quota reservations (in-flight ingests): ${pending} / ${fmtSize(pendingBytes)}`,
          },
          ` ⏳${pending}`,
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
  // Pending reservation ledger (fix-quota-meter-drift 4.5): in-flight
  // ingests — part of the meter, NOT leaked bytes.
  const pending = Number(s.pending_reservations) || 0;
  const pendingBytes = Number(s.pending_reservation_bytes) || 0;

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
    // Granted Pro window only (free accounts have no expiry — nothing to show).
    ...(missing(user.plan_expires_at) ? [] : dd("Pro until", ...utc(user.plan_expires_at))),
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
    ...dd(
      "Pending reservations",
      pending > 0
        ? `${fmtNumber(pending)} (${fmtSize(pendingBytes)}) in-flight`
        : "0",
    ),
  );

  const panel = el(
    "section",
    { class: "panel" },
    el("h2", {}, "Account & usage"),
    dl,
  );
  if (drift > DRIFT_MB) {
    // meter − stored = leaked + in-flight reservations; name the in-flight
    // share so the warning is actionable before/after a drift repair.
    const split =
      pending > 0
        ? ` Of that, ${pending} pending reservation${pending === 1 ? " is" : "s are"} in-flight (${fmtSize(pendingBytes)}) — leaked ≈ ${Math.max(0, drift - pendingBytes / 1048576).toFixed(2)} MB.`
        : "";
    panel.append(
      el(
        "p",
        {
          class: "warnline",
          title:
            "The usage meter can drift from the true sum of stored page sizes.",
        },
        `⚠ Meter shows ${fmtMb(s.total_mb)} but actual stored size is ${fmtMb(s.stored_mb)} (difference ${drift.toFixed(2)} MB).${split}`,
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

/* ----- send email (template) + email history panels ----- */

/** Interactive "Send email" panel body for a ready user detail. `templates`
 *  is the already-loaded template list; opts.onSent(payload, template)
 *  overrides the default post-send wiring (the Node UI harness passes its
 *  own). Exported for the Node UI harness. */
export function buildSendEmailPanel(user, templates, opts = {}) {
  const list = Array.isArray(templates) ? templates : [];
  const userId = String(user?.id ?? "");
  const panel = el("section", { class: "panel", "data-panel": "send-email" });
  panel.append(
    el("h2", {}, "Send email"),
    user?.email
      ? el("p", { class: "muted send-to" }, `To: ${user.email}`)
      : null,
  );

  if (!list.length) {
    panel.append(
      el(
        "p",
        { class: "empty" },
        "No templates yet — create one on the Templates page.",
      ),
    );
    return panel;
  }

  const err = el("p", { class: "modal-error", id: "send-error", hidden: true });
  const previewBox = el("div", { class: "send-preview", hidden: true });
  const linkNote = el(
    "p",
    {
      class: "modal-note send-link-note",
      id: "send-link-note",
      hidden: true,
    },
    "A fresh one-time migration link is generated on send — sending will invalidate any previous link.",
  );
  const proLinkNote = el(
    "p",
    {
      class: "modal-note send-pro-note",
      id: "send-pro-note",
      hidden: true,
    },
    "A fresh one-time Pro link is generated on send — sending will invalidate any previous link.",
  );
  const select = el(
    "select",
    {
      class: "send-template-select",
      id: "send-template-select",
      "aria-label": "Email template",
    },
    el("option", { value: "" }, "Choose a template…"),
    ...list.map((t) =>
      el(
        "option",
        { value: String(t?.id ?? "") },
        `${t?.name ?? "(unnamed)"} — sent ${fmtNumber(Number(t?.sent_count) || 0)}×`,
      ),
    ),
  );
  const sendBtn = el(
    "button",
    {
      type: "button",
      class: "btn btn-primary",
      id: "send-template-btn",
      title: `Send the selected template to ${user?.email ?? "this user"}`,
    },
    "Send",
  );

  const currentTemplate = () =>
    list.find((t) => String(t?.id ?? "") === String(select.value ?? "")) ??
    null;

  /** FULL row for a template. List rows omit body_template by design, so the
   *  body preview (and the migration/Pro link notes) must come from
   *  GET /api/admin/mail/templates/{id}: rows that already carry a body
   *  resolve immediately, otherwise the per-id cache in state.templates.full
   *  serves repeats and dedups concurrent fetches (the in-flight promise is
   *  stored until it settles). Failures are never cached — re-selecting
   *  retries. */
  function fullTemplate(t) {
    if (t && typeof t.body_template === "string") return Promise.resolve(t);
    const id = String(t?.id ?? "");
    const hit = state.templates.full.get(id);
    if (hit) return Promise.resolve(hit); // cached row or shared in-flight fetch
    const p = api.template(id).then((full) => {
      state.templates.full.set(id, full); // resolved row replaces the promise
      return full;
    });
    p.catch(() => {
      if (state.templates.full.get(id) === p) state.templates.full.delete(id);
    });
    state.templates.full.set(id, p);
    return p;
  }

  /** Live preview of subject + body rendered against the REAL user data.
   *  Paints synchronously when the row already carries a body_template; list
   *  rows fetch the full row first (Send stays disabled until it lands).
   *  Migration/Pro placeholders stay visible as-is — they are minted on
   *  send, which the link notes under the panel cover. */
  let previewSeq = 0; // stale-guard: only the latest selection may paint

  function paintPreview(full) {
    const ctx = userTemplateContext(user);
    previewBox.hidden = false;
    previewBox.replaceChildren(
      el(
        "div",
        { class: "send-preview-row" },
        el("span", { class: "muted" }, "Subject: "),
        el(
          "span",
          { class: "send-preview-subject" },
          renderTemplate(full.subject_template, ctx),
        ),
      ),
      el(
        "pre",
        { class: "send-preview-body" },
        renderTemplate(full.body_template, ctx),
      ),
    );
    linkNote.hidden = !templateUsesMigrationLink(full);
    proLinkNote.hidden = !templateUsesProLink(full);
    sendBtn.disabled = false; // resolved — sending is possible again
  }

  function renderPreview() {
    const t = currentTemplate();
    if (!t) {
      previewBox.hidden = true;
      linkNote.hidden = true;
      proLinkNote.hidden = true;
      sendBtn.disabled = false; // back to the initial "no choice" state
      return;
    }
    if (typeof t.body_template === "string") {
      paintPreview(t); // already a full row — nothing to fetch
      return;
    }
    const seq = ++previewSeq;
    const id = String(t.id);
    sendBtn.disabled = true; // unresolved — nothing to send yet
    previewBox.hidden = false;
    linkNote.hidden = true;
    proLinkNote.hidden = true;
    previewBox.replaceChildren(
      el("p", { class: "muted" }, "Loading template…"),
    );
    fullTemplate(t).then(
      (full) => {
        if (seq !== previewSeq || String(select.value ?? "") !== id) return; // stale selection
        err.hidden = true;
        paintPreview(full);
      },
      (e) => {
        if (seq !== previewSeq || String(select.value ?? "") !== id) return;
        err.textContent = e?.message || "Could not load the template.";
        err.hidden = false;
        previewBox.hidden = true;
        // Send stays disabled — the template body never arrived.
      },
    );
  }

  select.addEventListener("change", () => {
    err.hidden = true;
    renderPreview();
  });

  async function send() {
    const t = currentTemplate();
    err.hidden = true;
    if (!t) {
      err.textContent = "Choose a template first.";
      err.hidden = false;
      return;
    }
    sendBtn.disabled = true; // one send per click — no double POSTs
    sendBtn.textContent = "Sending…";
    try {
      const full = await fullTemplate(t); // list rows lack body_template — resolve first
      const payload = await api.sendTemplate(userId, full.id);
      (opts.onSent ?? onTemplateSent)(payload, full);
    } catch (e) {
      err.textContent = e?.message || "Something went wrong.";
      err.hidden = false;
      sendBtn.disabled = false; // allow a retry (mirrors the compose modal)
      sendBtn.textContent = "Send";
    }
  }
  sendBtn.addEventListener("click", send);

  panel.append(el("div", { class: "send-row" }, select, sendBtn), err, previewBox, linkNote, proLinkNote);
  return panel;
}

/** Default post-send wiring for the send panel: status toast (with the
 *  link-generated notes when a migration link and/or a Pro gift link was
 *  minted), inbox badge and email-history refresh (the history reload
 *  re-renders the detail). */
function onTemplateSent(payload, template) {
  showToast(
    `Email sent ✓${template?.name ? ` (${template.name})` : ""}${
      payload?.migration_link ? " — a fresh migration link was generated" : ""
    }${payload?.pro_link ? " — a fresh Pro gift link was generated" : ""}`,
  );
  refreshMailBadge();
  const uid = String(state.detail.userId ?? "");
  if (uid) loadUserEmails(uid);
}

/** Page wrapper: reads the shared template cache (state.templates), kicks a
 *  lazy fetch on first use and re-renders the detail view when it lands. */
function sendEmailPanel(user) {
  const cache = state.templates;
  if (cache.status === "ready") return buildSendEmailPanel(user, cache.list);
  const userId = String(user?.id ?? "");

  if (cache.status === "error") {
    return el(
      "section",
      { class: "panel", "data-panel": "send-email" },
      el("h2", {}, "Send email"),
      el(
        "div",
        { class: "errorbox" },
        errorContent(cache.error, () => {
          cache.status = "idle";
          cache.error = null;
          renderDetail();
        }),
      ),
    );
  }

  // idle → start the fetch; loading → ride the in-flight one (deduped).
  const pending = cache.status === "idle" ? loadTemplates() : templatesInFlight;
  pending?.then(() => {
    if (state.detail.status === "ready" && state.detail.userId === userId)
      renderDetail();
  });
  return el(
    "section",
    { class: "panel", "data-panel": "send-email" },
    el("h2", {}, "Send email"),
    el("p", { class: "loading" }, "Loading templates…"),
  );
}

/** One email-history row: direction arrow, subject link (→ #/inbox/{id}),
 *  status dot (red when the send failed), template badge, recipient, date.
 *  Exported for the Node UI harness. */
export function historyRow(e) {
  const outgoing = e?.direction === "out";
  const href = `#/inbox/${encodeURIComponent(e?.id ?? "")}`;
  const subject = missing(e?.subject) ? "(no subject)" : String(e.subject);
  const status = String(e?.status ?? "").toLowerCase();
  const failed = OUT_FAILED.includes(status);
  return el(
    "tr",
    { class: "history-row" },
    el(
      "td",
      { class: "mail-dir" },
      el(
        "span",
        {
          class: outgoing ? "mail-arrow out" : "mail-arrow in",
          title: outgoing
            ? "Outgoing (sent to the user)"
            : "Inbound (from the user)",
        },
        outgoing ? "→" : "←",
      ),
    ),
    el(
      "td",
      { class: "history-subject", title: subject },
      el("a", { class: "rowlink", href }, subject),
      el("span", {
        class: `status-dot${failed ? " failed" : status ? " ok" : ""}`,
        title: failed
          ? `Status: ${e?.status} — send failed`
          : e?.status
            ? `Status: ${e?.status}`
            : "Status unknown",
      }),
      e?.template_name
        ? el(
            "span",
            { class: "badge tpl-badge", title: "Sent from a mail template" },
            e.template_name,
          )
        : null,
    ),
    el(
      "td",
      { class: "muted history-to", title: e?.to_addr },
      e?.to_addr || "—",
    ),
    el("td", { class: "mono" }, fmtDateTime(e?.created_at)),
  );
}

/** "Email history" panel body from an already-loaded rows array. Exported
 *  for the Node UI harness. */
export function buildEmailHistoryPanel(emails) {
  const list = Array.isArray(emails) ? emails : [];
  const panel = el("section", {
    class: "panel",
    "data-panel": "email-history",
  });
  panel.append(el("h2", {}, `Email history (${list.length})`));
  if (!list.length) {
    panel.append(el("p", { class: "empty" }, "No emails sent to this user yet."));
    return panel;
  }
  panel.append(
    el(
      "table",
      { class: "data" },
      el(
        "thead",
        {},
        el(
          "tr",
          {},
          el("th", { scope: "col", class: "mail-dir" }, ""),
          el("th", { scope: "col" }, "Subject"),
          el("th", { scope: "col" }, "To"),
          el("th", { scope: "col" }, "Date (UTC)"),
        ),
      ),
      el("tbody", {}, ...list.map(historyRow)),
    ),
  );
  return panel;
}

/** State-driven wrapper: renders the history panel from state.detail. */
function emailHistoryPanel() {
  const d = state.detail;
  if (d.emailsError) {
    return el(
      "section",
      { class: "panel", "data-panel": "email-history" },
      el("h2", {}, "Email history"),
      el(
        "div",
        { class: "errorbox" },
        errorContent(d.emailsError, () => loadUserEmails(d.userId)),
      ),
    );
  }
  if (!Array.isArray(d.emails)) {
    return el(
      "section",
      { class: "panel", "data-panel": "email-history" },
      el("h2", {}, "Email history"),
      el("p", { class: "loading" }, "Loading email history…"),
    );
  }
  return buildEmailHistoryPanel(d.emails);
}

/** (Re)fetch the user's email history; re-renders the detail when it lands. */
async function loadUserEmails(userId) {
  const d = state.detail;
  try {
    const body = await api.userEmails(userId);
    if (d.userId !== userId) return;
    d.emails = Array.isArray(body?.emails) ? body.emails : [];
    d.emailsError = null;
  } catch (err) {
    if (d.userId !== userId) return;
    d.emailsError = err;
  }
  if (d.status === "ready") renderDetail();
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
    sendEmailPanel(user),
    pagesPanel(),
    emailHistoryPanel(),
  );
}

async function loadDetail(userId) {
  const d = state.detail;
  Object.assign(d, {
    userId,
    status: "loading",
    error: null,
    pagesError: null,
    emailsError: null,
    user: null,
    pages: null,
    emails: null,
  });
  renderDetail();

  // Endpoints 2, 3 and the email history in parallel; each failure handled
  // independently.
  const [userRes, pagesRes, emailsRes] = await Promise.allSettled([
    api.user(userId),
    api.userPages(userId),
    api.userEmails(userId),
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
  if (emailsRes.status === "fulfilled") {
    d.emails = Array.isArray(emailsRes.value?.emails)
      ? emailsRes.value.emails
      : [];
  } else {
    d.emailsError = emailsRes.reason;
  }
  renderDetail();
}

/* ================= 5. Mail inbox (hello@pagepocket.app) ================= */

/** Unread-count badge for the Inbox nav item — hidden for 0/unknown.
 *  Exported for the Node UI harness. */
export function unreadBadgeNode(count) {
  const n = Number(count);
  const show = Number.isFinite(n) && n > 0;
  const b = el(
    "span",
    {
      class: "badge inbox-badge",
      title: `${Number.isFinite(n) ? n : 0} unread inbound message(s)`,
    },
    show ? String(n) : "",
  );
  b.hidden = !show;
  return b;
}

/** One list row: ←/→ direction arrow, counterparty, subject (+muted preview),
 *  date; bold + dot for unread inbound. Exported for the Node UI harness. */
export function mailRow(m) {
  const href = `#/inbox/${encodeURIComponent(m.id)}`;
  const unread = isMailUnread(m);
  const outgoing = m.direction === "out";
  const cp = mailCounterparty(m) || "—";
  const subject = missing(m.subject) ? "(no subject)" : String(m.subject);

  const tr = el(
    "tr",
    { class: `mail-row${unread ? " mail-unread" : ""}` },
    el(
      "td",
      { class: "mail-dir" },
      el(
        "span",
        {
          class: outgoing ? "mail-arrow out" : "mail-arrow in",
          title: outgoing
            ? "Outgoing (sent from hello@pagepocket.app)"
            : "Inbound (to hello@pagepocket.app)",
        },
        outgoing ? "→" : "←",
      ),
    ),
    el(
      "td",
      {},
      el("a", { class: "rowlink mail-subject", href, title: subject }, subject),
      unread ? el("span", { class: "unread-dot", title: "Unread" }) : null,
      el("div", { class: "mail-preview muted" }, m.preview || ""),
    ),
    el("td", { class: "mail-cp", title: cp }, cp),
    el("td", { class: "mono" }, fmtDateTime(m.created_at)),
  );

  // Same click model as userRow: the subject anchor carries the hash href for
  // native middle/⌘/ctrl/shift-click; row handlers extend it to the row.
  tr.addEventListener("click", (e) => {
    if (e.target.closest("a")) return;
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

/** XSS-SAFE body rendering — the one place email content is displayed, and
 *  email content is attacker-controlled:
 *  - text_body → <pre> with a text node (no parsing, ever);
 *  - html-only → <iframe sandbox="" srcdoc=…> — the sandbox attribute carries
 *    NO allow-scripts and NO allow-same-origin, so scripts are dead and the
 *    frame runs on an opaque origin; content is passed via srcdoc.
 *  Raw email HTML is never innerHTML'd into the page.
 *  Exported for the Node UI harness. */
export function mailBodyNodes(m) {
  const text = typeof m?.text_body === "string" ? m.text_body : "";
  if (text) return [el("pre", { class: "mail-body-text" }, text)];
  const html = typeof m?.html_body === "string" ? m.html_body : "";
  if (html)
    return [
      el("iframe", {
        class: "mail-body-frame",
        sandbox: "", // everything disallowed — in particular no allow-scripts
        referrerpolicy: "no-referrer",
        srcdoc: html,
        title: "HTML message (fully sandboxed)",
      }),
    ];
  return [el("p", { class: "muted" }, "(empty message body)")];
}

function mailAttachmentsPanel(attachments) {
  const items = Array.isArray(attachments) ? attachments : [];
  if (!items.length) return null;
  return el(
    "section",
    { class: "panel" },
    el("h2", {}, `Attachments (${items.length})`),
    el(
      "ul",
      { class: "mail-attachments" },
      ...items.map((a) => {
        const name = a?.filename ?? a?.name ?? "(unnamed)";
        const size = a?.size_bytes ?? a?.size ?? a?.bytes;
        return el(
          "li",
          {},
          el("span", { class: "mail-attach-name" }, String(name)),
          el("span", { class: "muted" }, ` · ${fmtSize(size)}`),
        );
      }),
    ),
    el(
      "p",
      { class: "muted mail-attach-note" },
      "Attachments are stored as metadata only in v1 — files can't be downloaded from the console.",
    ),
  );
}

// Outbound status values that mean "the send failed" (red line in the detail).
const OUT_FAILED = ["failed", "error", "bounced", "deferred", "rejected"];

/** Full detail view for one mail row (header + meta + failure line +
 *  attachments + XSS-safe body). Exported for the Node UI harness. */
export function mailDetailView(m) {
  const isIn = m?.direction !== "out";
  const status = String(m?.status ?? "").toLowerCase();
  const metaItem = (label, v) =>
    el(
      "span",
      { class: "mail-meta-item" },
      el("span", { class: "muted" }, `${label}: `),
      el("span", { class: "mono" }, v || "—"),
    );

  const header = el(
    "header",
    { class: "detail-head" },
    el("a", { class: "backlink", href: "#/inbox" }, "← Inbox"),
    el("h1", {}, missing(m?.subject) ? "(no subject)" : String(m.subject)),
    el(
      "div",
      { class: "detail-sub" },
      el(
        "span",
        {
          class: `badge ${isIn ? "mail-dir-in" : "mail-dir-out"}`,
          title: isIn
            ? "Inbound mail to hello@pagepocket.app"
            : "Outgoing mail from hello@pagepocket.app",
        },
        isIn ? "Incoming" : "Outgoing",
      ),
      metaItem("From", m?.from_addr),
      metaItem("To", m?.to_addr),
      // Sent from a mail template? Name it in the meta line.
      m?.template_name ? metaItem("Template", m.template_name) : null,
      el("span", { class: "mono" }, fmtDateTime(m?.created_at)),
      el("span", { class: "tz" }, "UTC"),
    ),
    el(
      "div",
      { class: "mail-actions" },
      el(
        "button",
        {
          type: "button",
          class: "btn btn-primary",
          title: `Reply to ${mailCounterparty(m) || "the counterparty"}`,
          onclick: () => openComposeModal(replyPrefill(m)),
        },
        "Reply",
      ),
      el("a", { class: "btn", href: "#/inbox" }, "Back to inbox"),
    ),
  );

  const fail =
    !isIn && (m?.error || OUT_FAILED.includes(status))
      ? el(
          "p",
          { class: "errorline" },
          `⚠ Send failed${m?.error ? ` — ${m.error}` : ""}${
            m?.status ? ` (status: ${m.status})` : ""
          }`,
        )
      : null;
  const statusLine =
    !fail && !isIn && m?.status
      ? el("p", { class: "mail-status muted" }, `Status: ${m.status}`)
      : null;

  return el(
    "div",
    { class: "mail-detail" },
    header,
    fail,
    statusLine,
    mailAttachmentsPanel(m?.attachments),
    el(
      "section",
      { class: "panel" },
      el("h2", {}, "Message"),
      ...mailBodyNodes(m),
    ),
  );
}

/** Inbox list skeleton — built in JS (unlike the users list, whose skeleton
 *  lives in index.html) because this whole view is JS-owned. Returns element
 *  refs. Exported for the Node UI harness. */
export function buildInboxView() {
  const root = el("section", { id: "view-inbox", hidden: true });
  const summary = el("span", {
    class: "summary",
    id: "inbox-summary",
    "aria-live": "polite",
  });
  const composeBtn = el(
    "button",
    { type: "button", class: "btn btn-primary", id: "inbox-compose-btn" },
    "Compose",
  );
  const refreshBtn = el(
    "button",
    { type: "button", class: "btn", id: "inbox-refresh-btn" },
    "Refresh",
  );
  const search = el("input", {
    type: "search",
    id: "inbox-search",
    placeholder: "Filter by address…",
    autocomplete: "off",
    spellcheck: "false",
    "aria-label": "Filter mail by address",
  });
  const errBox = el("div", { class: "errorbox", id: "inbox-error", hidden: true });
  const thead = el("thead", { id: "mail-thead" });
  const tbody = el("tbody", { id: "mail-tbody" });
  const empty = el("div", { class: "empty", id: "inbox-empty", hidden: true });
  const loading = el(
    "div",
    { class: "loading", id: "inbox-loading" },
    "Loading mail…",
  );
  const moreBtn = el(
    "button",
    { type: "button", class: "btn", id: "inbox-more-btn" },
    "Load more",
  );

  thead.append(
    el(
      "tr",
      {},
      el("th", { scope: "col", class: "mail-dir" }, ""),
      el("th", { scope: "col" }, "Message"),
      el("th", { scope: "col" }, "From / To"),
      el("th", { scope: "col" }, "Date (UTC)"),
    ),
  );

  root.append(
    el(
      "div",
      { class: "list-head" },
      el("h1", {}, "Inbox"),
      summary,
      composeBtn,
      refreshBtn,
    ),
    errBox,
    el("div", { class: "toolbar" }, search),
    el(
      "div",
      { class: "table-wrap" },
      el("table", { class: "data", id: "mail-table" }, thead, tbody),
      empty,
      loading,
    ),
    el("div", { class: "more-row" }, moreBtn),
  );
  return {
    root,
    summary,
    composeBtn,
    refreshBtn,
    search,
    errBox,
    tbody,
    empty,
    loading,
    moreBtn,
  };
}

function inboxSummaryNodes() {
  const m = state.mail;
  const parts = [`${fmtNumber(m.emails.length)} messages`];
  if (Number.isFinite(m.unreadCount) && m.unreadCount > 0)
    parts.push(`${fmtNumber(m.unreadCount)} unread`);
  if (m.address) parts.push(`filter: ${m.address}`);
  const nodes = parts.flatMap((p, i) =>
    i ? [el("span", { class: "sep" }, "·"), p] : [p],
  );
  nodes.push(
    el("span", { class: "sep" }, "·"),
    relSpan(m.loadedAt, "updated "),
  );
  return nodes;
}

/** Render the inbox list from state.mail into an inbox view (refs object from
 *  buildInboxView). Exported for the Node UI harness. */
export function renderMailList(view) {
  if (!view) return;
  const m = state.mail;
  const ready = m.status === "ready";

  view.loading.hidden = m.status !== "loading";
  view.errBox.hidden = m.status !== "error";
  view.summary.hidden = !ready;
  view.moreBtn.hidden = !(ready && m.hasMore);
  view.moreBtn.disabled = m.loadingMore;
  view.moreBtn.textContent = m.loadingMore ? "Loading…" : "Load more";
  if (!ready) {
    view.tbody.replaceChildren();
    view.empty.hidden = true;
    if (m.status === "error")
      view.errBox.replaceChildren(errorContent(m.error, () => loadMailList()));
    return;
  }

  view.summary.replaceChildren(...inboxSummaryNodes());
  view.tbody.replaceChildren(...m.emails.map(mailRow));
  view.empty.hidden = m.emails.length > 0;
  if (!m.emails.length)
    view.empty.replaceChildren(
      el(
        "p",
        {},
        m.address
          ? "No mail matches the address filter."
          : "No mail yet — the inbox is empty.",
      ),
    );
}

function updateInboxBadge() {
  if (!navBadge) return;
  const n = state.mail.unreadCount;
  navBadge.hidden = !n;
  navBadge.textContent = n ? String(n) : "";
}

/** Best-effort unread refresh via a tiny limit=1 list call — used when the
 *  full list is not reloaded: after reading a message, after sending. */
async function refreshMailBadge() {
  try {
    const body = await api.mailList({ limit: 1 });
    if (body && Number.isFinite(body.unread_count)) {
      state.mail.unreadCount = body.unread_count;
      updateInboxBadge();
    }
  } catch {
    /* badge is best-effort */
  }
}

async function loadMailList() {
  const m = state.mail;
  const seq = ++m.seq;
  m.status = "loading";
  m.emails = [];
  renderMailList(inbox);
  try {
    const body = await api.mailList({
      address: m.address,
      limit: MAIL_PAGE_LIMIT,
    });
    if (seq !== m.seq) return; // a newer request is in flight
    m.emails = Array.isArray(body?.emails) ? body.emails : [];
    m.unreadCount = Number.isFinite(body?.unread_count)
      ? body.unread_count
      : null;
    m.hasMore = m.emails.length >= MAIL_PAGE_LIMIT;
    m.loadedAt = Date.now();
    m.status = "ready";
  } catch (err) {
    if (seq !== m.seq) return;
    m.error = err;
    m.status = "error";
  }
  updateInboxBadge();
  renderMailList(inbox);
}

async function loadMoreMail() {
  const m = state.mail;
  if (m.loadingMore || m.status !== "ready") return;
  const last = m.emails[m.emails.length - 1] ?? null;
  const before = last?.created_at ?? null;
  if (!before) return;
  m.loadingMore = true;
  renderMailList(inbox);
  try {
    const body = await api.mailList({
      address: m.address,
      before,
      before_id: last?.id, // exact keyset boundary (same-second tie-break)
      limit: MAIL_PAGE_LIMIT,
    });
    const page = Array.isArray(body?.emails) ? body.emails : [];
    const known = new Set(m.emails.map((x) => x.id));
    m.emails.push(...page.filter((x) => !known.has(x.id)));
    if (Number.isFinite(body?.unread_count)) m.unreadCount = body.unread_count;
    m.hasMore = page.length >= MAIL_PAGE_LIMIT;
  } catch (err) {
    showToast(err?.message || "Could not load more mail."); // list stays as-is
  }
  m.loadingMore = false;
  updateInboxBadge();
  renderMailList(inbox);
}

function renderMailDetail() {
  const root = $("view-mail");
  const d = state.mailDetail;
  if (d.status === "loading" || d.status === "idle") {
    root.replaceChildren(el("p", { class: "loading" }, "Loading message…"));
    return;
  }
  if (d.status === "error") {
    root.replaceChildren(
      el("a", { class: "backlink", href: "#/inbox" }, "← Inbox"),
      el(
        "div",
        { class: "errorbox" },
        errorContent(d.error, () => loadMailDetail(d.id)),
      ),
    );
    return;
  }
  root.replaceChildren(mailDetailView(d.mail));
}

async function loadMailDetail(id) {
  const d = state.mailDetail;
  Object.assign(d, { id, mail: null, status: "loading", error: null });
  renderMailDetail();
  try {
    const mail = await api.mailItem(id);
    if (d.id !== id) return; // navigated away meanwhile
    d.mail = mail;
    d.status = "ready";
  } catch (err) {
    if (d.id !== id) return;
    d.error = err;
    d.status = "error";
  }
  renderMailDetail();
  // The detail GET marks inbound mail read server-side → keep the badge honest.
  if (d.status === "ready" && d.mail?.direction === "in") noteMailRead(id);
}

/** Badge/list sync after the server marked a message read: decrement the
 *  cached count (and flip the cached row) when we have it, else re-query. */
function noteMailRead(id) {
  const m = state.mail;
  const row = m.emails.find((x) => x.id === id);
  if (row) {
    if (isMailUnread(row)) {
      row.read_at = new Date().toISOString();
      if (Number.isFinite(m.unreadCount) && m.unreadCount > 0)
        m.unreadCount -= 1;
      updateInboxBadge();
    }
    return;
  }
  refreshMailBadge();
}

function showToast(msg) {
  const t = el("div", { class: "toast", role: "status" }, msg);
  document.body.append(t);
  setTimeout(() => {
    t.setAttribute("class", "toast toast-hide");
    setTimeout(() => t.remove(), 350);
  }, 3200);
}

/** Default post-send wiring: status toast, jump to the sent item, badge refresh. */
function onMailSent(payload) {
  showToast(
    `Mail sent ✓${payload?.status ? ` (${payload.status})` : ""}`,
  );
  if (payload?.id) location.hash = `#/inbox/${encodeURIComponent(payload.id)}`;
  refreshMailBadge();
}

/** Compose/reply modal (mirrors openMigrationLinkModal). `prefill` = {to,
 *  subject}; opts.onSent(payload) overrides the default jump-to-sent wiring
 *  (the Node UI harness passes its own). Exported for the Node UI harness. */
export function openComposeModal(prefill = {}, opts = {}) {
  const to = el("input", {
    type: "email",
    class: "compose-input",
    id: "compose-to",
    value: String(prefill.to ?? ""),
    placeholder: "recipient@example.com",
    autocomplete: "off",
    spellcheck: "false",
    "aria-label": "To (recipient address)",
  });
  const subject = el("input", {
    type: "text",
    class: "compose-input",
    id: "compose-subject",
    value: String(prefill.subject ?? ""),
    placeholder: "(no subject)",
    "aria-label": "Subject",
  });
  const message = el("textarea", {
    class: "compose-input compose-message",
    id: "compose-text",
    rows: "10",
    placeholder: "Message (plain text)…",
    "aria-label": "Message text",
  });
  const err = el("p", {
    class: "modal-error",
    id: "compose-error",
    hidden: true,
  });
  const sendBtn = el(
    "button",
    { type: "button", class: "btn btn-primary", id: "compose-send" },
    "Send",
  );
  const close = () => overlay.remove();

  async function send() {
    const body = {
      to: String(to.value ?? "").trim(),
      subject: String(subject.value ?? "").trim(),
      text: String(message.value ?? ""),
    };
    err.hidden = true;
    if (!body.to) {
      err.textContent = "Recipient (To) is required.";
      err.hidden = false;
      return;
    }
    if (!body.text) {
      err.textContent = "Message text is required.";
      err.hidden = false;
      return;
    }
    sendBtn.disabled = true; // one send per click — no double POSTs
    sendBtn.textContent = "Sending…";
    try {
      const payload = await api.mailSend(body);
      close();
      (opts.onSent ?? onMailSent)(payload);
    } catch (e2) {
      err.textContent = e2?.message || "Something went wrong.";
      err.hidden = false;
      sendBtn.disabled = false;
      sendBtn.textContent = "Send";
    }
  }
  sendBtn.addEventListener("click", send);

  const field = (label, forId, input) =>
    el(
      "div",
      { class: "compose-row" },
      el("label", { class: "compose-label", for: forId }, label),
      input,
    );
  const overlay = el(
    "div",
    {
      class: "modal-overlay",
      onclick: (e) => {
        if (e.target === overlay) close();
      },
    },
    el(
      "div",
      {
        class: "modal-box compose-box",
        role: "dialog",
        "aria-label": "Compose mail",
      },
      el("h3", { class: "modal-title" }, prefill.to ? "Reply" : "Compose mail"),
      field("To", "compose-to", to),
      field("Subject", "compose-subject", subject),
      field("Message", "compose-text", message),
      err,
      el(
        "div",
        { class: "modal-actions" },
        el("button", { type: "button", class: "btn", onclick: close }, "Cancel"),
        sendBtn,
      ),
    ),
  );
  document.body.append(overlay);
  return overlay;
}

/* ================= 5b. Mail templates (list + editor) ================= */

let templatesView = null; // buildTemplatesView() refs, set by initTemplates()
let templatesInFlight = null; // in-flight loadTemplates() promise (deduped)

/** One templates-list row: name, variable chips, sent count, updated date,
 *  edit/delete actions. Exported for the Node UI harness. */
export function templateRow(t) {
  const vars = Array.isArray(t?.variables) ? t.variables : [];
  const sent = Number(t?.sent_count) || 0;
  const editBtn = el(
    "button",
    {
      type: "button",
      class: "btn btn-sm",
      title: `Edit ${t?.name ?? "template"}`,
      onclick: () => editTemplate(t),
    },
    "Edit",
  );
  const delBtn = el(
    "button",
    {
      type: "button",
      class: "btn btn-sm btn-danger",
      title: `Delete ${t?.name ?? "template"}`,
      onclick: () => deleteTemplate(t),
    },
    "Delete",
  );
  return el(
    "tr",
    { class: "tpl-row" },
    el("td", { class: "tpl-name" }, t?.name || "(unnamed)"),
    el(
      "td",
      { class: "tpl-vars" },
      ...(vars.length
        ? vars.map((v) =>
            el("span", { class: "tpl-var", title: `Uses {{${v}}}` }, `{{${v}}}`),
          )
        : [el("span", { class: "muted" }, "—")]),
    ),
    el(
      "td",
      { class: "num" },
      el(
        "span",
        {
          class: sent > 0 ? null : "muted",
          title: `Sent ${fmtNumber(sent)} time(s) so far`,
        },
        `sent ${fmtNumber(sent)}×`,
      ),
    ),
    el("td", { class: "mono" }, fmtDateTime(t?.updated_at)),
    el("td", { class: "tpl-actions" }, editBtn, delBtn),
  );
}

/** Open the editor with the FULL row (list rows lack body_template), then
 *  refresh the list on save. Exported for the Node UI harness. */
export async function editTemplate(t) {
  try {
    const full = await api.template(t.id);
    openTemplateEditor({
      template: full,
      onSaved: () => {
        showToast("Template saved ✓");
        loadTemplates();
      },
    });
  } catch (err) {
    showToast(err?.message || "Could not load the template.");
  }
}

/** Confirm-then-DELETE; the confirm text notes kept history for templates
 *  that have already been sent. Exported for the Node UI harness. */
export async function deleteTemplate(t) {
  if (!askConfirm(deleteConfirmText(t))) return;
  try {
    await api.templateDelete(t.id);
    state.templates.full.delete(String(t?.id ?? "")); // drop the stale full row
    showToast("Template deleted.");
  } catch (err) {
    showToast(err?.message || "Delete failed.");
  }
  await loadTemplates();
}

/** Create/edit template modal (mirrors openComposeModal). opts: {template
 *  (full row, for edits), onSaved(row)}. Fields Name / Subject / Body, a
 *  click-to-insert variable cheat-sheet (splices at the textarea cursor) and
 *  a client-side Preview toggle rendered against TEMPLATE_SAMPLE_CONTEXT —
 *  unknown `{{vars}}` stay visible, same rules as the server. Exported for
 *  the Node UI harness. */
export function openTemplateEditor(opts = {}) {
  const template = opts.template ?? null;
  const isEdit = Boolean(template?.id);
  const dirty = { v: false };
  const markDirty = () => {
    dirty.v = true;
  };

  const nameInput = el("input", {
    type: "text",
    class: "compose-input",
    id: "tpl-name",
    placeholder: "e.g. Google login switch",
    autocomplete: "off",
    "aria-label": "Template name",
  });
  nameInput.value = String(template?.name ?? "");
  const subjectInput = el("input", {
    type: "text",
    class: "compose-input",
    id: "tpl-subject",
    placeholder: "Subject line — {{variables}} allowed",
    autocomplete: "off",
    "aria-label": "Subject template",
  });
  subjectInput.value = String(template?.subject_template ?? "");
  const bodyInput = el("textarea", {
    class: "compose-input compose-message tpl-mono",
    id: "tpl-body",
    rows: "12",
    placeholder: "Message body — {{variables}} allowed…",
    spellcheck: "false",
    "aria-label": "Body template",
  });
  bodyInput.value = String(template?.body_template ?? "");
  for (const node of [nameInput, subjectInput, bodyInput])
    node.addEventListener("input", markDirty);

  const err = el("p", { class: "modal-error", id: "tpl-error", hidden: true });
  const field = (label, forId, input) =>
    el(
      "div",
      { class: "compose-row" },
      el("label", { class: "compose-label", for: forId }, label),
      input,
    );

  const fieldsWrap = el(
    "div",
    { class: "tpl-fields", id: "tpl-fields" },
    field("Name", "tpl-name", nameInput),
    field("Subject", "tpl-subject", subjectInput),
    field("Body", "tpl-body", bodyInput),
    el(
      "div",
      { class: "compose-row" },
      el("span", { class: "compose-label" }, "Variables"),
      el(
        "div",
        { class: "tpl-vars-help" },
        el("span", { class: "muted tpl-vars-hint" }, "Click to insert at the cursor:"),
        ...TEMPLATE_VARIABLES.map((v) =>
          el(
            "button",
            {
              type: "button",
              class: "tpl-var tpl-var-btn",
              title: `Insert {{${v}}} into the body`,
              onclick: () => {
                insertVarAtCursor(bodyInput, `{{${v}}}`);
                markDirty();
                renderPreview();
              },
            },
            `{{${v}}}`,
          ),
        ),
      ),
    ),
  );

  const previewWrap = el("div", { class: "tpl-preview", id: "tpl-preview" });
  previewWrap.hidden = true; // property (not just attribute) so toggle reads work everywhere
  /** Client-side preview with sample data — same replacement rules as the
   *  server (unknown placeholders stay visible). */
  function renderPreview() {
    previewWrap.replaceChildren(
      el(
        "div",
        { class: "send-preview-row" },
        el("span", { class: "muted" }, "Subject: "),
        el(
          "span",
          { class: "send-preview-subject" },
          renderTemplate(subjectInput.value, TEMPLATE_SAMPLE_CONTEXT),
        ),
      ),
      el(
        "pre",
        { class: "send-preview-body" },
        renderTemplate(bodyInput.value, TEMPLATE_SAMPLE_CONTEXT),
      ),
      el(
        "p",
        { class: "muted tpl-preview-note" },
        "Sample data — real values are filled in per user when the template is sent.",
      ),
    );
  }

  const toggleBtn = el(
    "button",
    { type: "button", class: "btn", id: "tpl-toggle-preview" },
    "Preview",
  );
  toggleBtn.addEventListener("click", () => {
    const showingPreview = !previewWrap.hidden;
    if (showingPreview) {
      previewWrap.hidden = true;
      fieldsWrap.hidden = false;
      toggleBtn.textContent = "Preview";
    } else {
      renderPreview();
      previewWrap.hidden = false;
      fieldsWrap.hidden = true;
      toggleBtn.textContent = "Edit";
    }
  });

  const saveBtn = el(
    "button",
    { type: "button", class: "btn btn-primary", id: "tpl-save" },
    "Save",
  );
  const close = () => overlay.remove();
  const requestClose = () => {
    if (dirty.v && !askConfirm("Discard unsaved changes?")) return;
    close();
  };

  async function save() {
    err.hidden = true;
    const payload = {
      name: String(nameInput.value ?? "").trim(),
      subject_template: String(subjectInput.value ?? "").trim(),
      body_template: String(bodyInput.value ?? ""),
    };
    const missingField = !payload.name
      ? "Name"
      : !payload.subject_template
        ? "Subject"
        : !payload.body_template.trim()
          ? "Body"
          : null;
    if (missingField) {
      err.textContent = `${missingField} is required.`;
      err.hidden = false;
      return;
    }
    saveBtn.disabled = true; // one save per click
    saveBtn.textContent = "Saving…";
    try {
      const row = isEdit
        ? await api.templateUpdate(template.id, payload)
        : await api.templateCreate(payload);
      if (typeof row?.body_template === "string")
        state.templates.full.set(String(row.id), row); // keep the send-panel preview cache fresh
      else if (isEdit) state.templates.full.delete(String(template.id));
      close();
      (opts.onSaved ?? (() => {}))(row);
    } catch (e) {
      err.textContent = e?.message || "Something went wrong.";
      err.hidden = false;
      saveBtn.disabled = false;
      saveBtn.textContent = "Save";
    }
  }
  saveBtn.addEventListener("click", save);

  const overlay = el(
    "div",
    {
      class: "modal-overlay",
      onclick: (e) => {
        if (e.target === overlay) requestClose();
      },
    },
    el(
      "div",
      {
        class: "modal-box compose-box tpl-editor-box",
        role: "dialog",
        "aria-label": isEdit ? "Edit template" : "New template",
      },
      el("h3", { class: "modal-title" }, isEdit ? "Edit template" : "New template"),
      fieldsWrap,
      previewWrap,
      err,
      el(
        "div",
        { class: "modal-actions modal-actions-split" },
        el("div", { class: "modal-actions-left" }, toggleBtn),
        el(
          "div",
          { class: "modal-actions-right" },
          el("button", { type: "button", class: "btn", onclick: requestClose }, "Cancel"),
          saveBtn,
        ),
      ),
    ),
  );
  document.body.append(overlay);
  if (typeof nameInput.focus === "function") nameInput.focus();
  return overlay;
}

/** Templates list skeleton — built in JS (like the inbox view). Exported for
 *  the Node UI harness. */
export function buildTemplatesView() {
  const root = el("section", { id: "view-templates", hidden: true });
  const summary = el("span", {
    class: "summary",
    id: "tpl-summary",
    "aria-live": "polite",
  });
  const newBtn = el(
    "button",
    {
      type: "button",
      class: "btn btn-primary",
      id: "tpl-new-btn",
      title: "Create a new mail template",
    },
    "New template",
  );
  const refreshBtn = el(
    "button",
    { type: "button", class: "btn", id: "tpl-refresh-btn" },
    "Refresh",
  );
  const errBox = el("div", { class: "errorbox", id: "tpl-error", hidden: true });
  const thead = el(
    "thead",
    { id: "tpl-thead" },
    el(
      "tr",
      {},
      el("th", { scope: "col" }, "Name"),
      el("th", { scope: "col" }, "Variables"),
      el("th", { scope: "col", class: "num" }, "Sent"),
      el("th", { scope: "col" }, "Updated (UTC)"),
      el("th", { scope: "col", class: "tpl-actions-head" }, ""),
    ),
  );
  const tbody = el("tbody", { id: "tpl-tbody" });
  const empty = el("div", { class: "empty", id: "tpl-empty", hidden: true });
  const loading = el(
    "div",
    { class: "loading", id: "tpl-loading" },
    "Loading templates…",
  );

  root.append(
    el(
      "div",
      { class: "list-head" },
      el("h1", {}, "Templates"),
      summary,
      newBtn,
      refreshBtn,
    ),
    errBox,
    el(
      "div",
      { class: "table-wrap" },
      el("table", { class: "data", id: "templates-table" }, thead, tbody),
      empty,
      loading,
    ),
  );
  return { root, summary, newBtn, refreshBtn, errBox, tbody, empty, loading };
}

/** Render the templates list from state.templates into a view (refs object
 *  from buildTemplatesView). Exported for the Node UI harness. */
export function renderTemplates(view) {
  if (!view) return;
  const c = state.templates;
  const ready = c.status === "ready";

  view.loading.hidden = c.status !== "loading";
  view.errBox.hidden = c.status !== "error";
  view.summary.hidden = !ready;
  if (!ready) {
    view.tbody.replaceChildren();
    view.empty.hidden = true;
    if (c.status === "error")
      view.errBox.replaceChildren(errorContent(c.error, () => loadTemplates()));
    return;
  }

  const nodes = [`${fmtNumber(c.list.length)} templates`].flatMap((p, i) =>
    i ? [el("span", { class: "sep" }, "·"), p] : [p],
  );
  nodes.push(el("span", { class: "sep" }, "·"), relSpan(c.loadedAt, "updated "));
  view.summary.replaceChildren(...nodes);
  view.tbody.replaceChildren(...c.list.map(templateRow));
  view.empty.hidden = c.list.length > 0;
  if (!c.list.length)
    view.empty.replaceChildren(
      el("p", {}, "No templates yet — create the first one."),
    );
}

/** Load (or reload) the template list. Concurrent callers share one fetch. */
async function loadTemplates() {
  const c = state.templates;
  if (templatesInFlight) return templatesInFlight;
  const seq = ++c.seq;
  c.status = "loading";
  renderTemplates(templatesView);
  templatesInFlight = (async () => {
    try {
      const body = await api.templates();
      if (seq !== c.seq) return; // a newer request is in flight
      c.list = Array.isArray(body?.templates) ? body.templates : [];
      c.loadedAt = Date.now();
      c.status = "ready";
    } catch (err) {
      if (seq !== c.seq) return;
      c.error = err;
      c.status = "error";
    } finally {
      templatesInFlight = null;
    }
    renderTemplates(templatesView);
  })();
  return templatesInFlight;
}

function initTemplates() {
  templatesView = buildTemplatesView();
  $("app").append(templatesView.root);
  templatesView.refreshBtn.addEventListener("click", () => loadTemplates());
  templatesView.newBtn.addEventListener("click", () =>
    openTemplateEditor({
      onSaved: () => {
        showToast("Template created ✓");
        loadTemplates();
      },
    }),
  );
}

/* ================= 6. Router & init ================= */

/* ----- topbar nav (Users / Inbox) — index.html has no nav; built here ----- */

let navBadge = null;
let navLinks = null;
let inbox = null; // buildInboxView() refs, set by initMail()

function buildNav() {
  const inner = document.querySelector(".topbar-inner");
  if (!inner) return;
  navBadge = unreadBadgeNode(state.mail.unreadCount);
  const usersLink = el("a", { class: "topnav-link", href: "#/" }, "Users");
  const templatesLink = el(
    "a",
    { class: "topnav-link", href: "#/templates" },
    "Templates",
  );
  const inboxLink = el(
    "a",
    { class: "topnav-link", href: "#/inbox" },
    "Inbox",
    navBadge,
  );
  navLinks = { list: usersLink, templates: templatesLink, inbox: inboxLink };
  const nav = el(
    "nav",
    { class: "topnav", "aria-label": "Admin sections" },
    usersLink,
    templatesLink,
    inboxLink,
  );
  const note = inner.querySelector(".topbar-note");
  if (note && note.nodeType === 1) inner.insertBefore(nav, note);
  else inner.append(nav);
}

function updateNavActive(view) {
  if (!navLinks) return;
  const active = {
    list: "list",
    detail: "list",
    templates: "templates",
    inbox: "inbox",
    mail: "inbox",
  }[view] ?? null;
  for (const [name, link] of Object.entries(navLinks))
    link.setAttribute(
      "class",
      `topnav-link${name === active ? " active" : ""}`,
    );
}

function initMail() {
  buildNav();
  inbox = buildInboxView();
  const mailRoot = el("section", { id: "view-mail", hidden: true });
  $("app").append(inbox.root, mailRoot);
  inbox.refreshBtn.addEventListener("click", () => loadMailList());
  inbox.composeBtn.addEventListener("click", () => openComposeModal());
  inbox.moreBtn.addEventListener("click", () => loadMoreMail());
  let searchTimer = null;
  inbox.search.addEventListener("input", (e) => {
    state.mail.address = e.target.value;
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => loadMailList(), 250); // debounced refetch
  });
}

function parseRoute() {
  const h = location.hash || "#/";
  let m = h.match(/^#\/inbox\/([^/?#]+)\/?$/);
  if (m) return { view: "mail", mailId: decodeURIComponent(m[1]) };
  if (/^#\/inbox\/?$/.test(h)) return { view: "inbox" };
  if (/^#\/templates\/?$/.test(h)) return { view: "templates" };
  m = h.match(/^#\/user\/([^/?#]+)\/?$/);
  if (m) return { view: "detail", userId: decodeURIComponent(m[1]) };
  return { view: "list" };
}

export function onRouteChange() {
  const r = parseRoute();
  $("view-list").hidden = r.view !== "list";
  $("view-detail").hidden = r.view !== "detail";
  if (inbox) inbox.root.hidden = r.view !== "inbox";
  if (templatesView) templatesView.root.hidden = r.view !== "templates";
  $("view-mail").hidden = r.view !== "mail";
  document.title =
    r.view === "detail"
      ? `User ${r.userId} — PagePocket Admin`
      : r.view === "inbox"
        ? "Inbox — PagePocket Admin"
        : r.view === "mail"
          ? "Mail — PagePocket Admin"
          : r.view === "templates"
            ? "Templates — PagePocket Admin"
            : "PagePocket Admin";
  updateNavActive(r.view);
  if (r.view === "templates") loadTemplates(); // refresh on every visit
  else if (r.view === "inbox") loadMailList(); // refresh + badge on every visit
  else if (r.view === "detail" && state.detail.userId !== r.userId)
    loadDetail(r.userId); // first visit to this user; return visits keep state
  else if (r.view === "mail" && state.mailDetail.id !== r.mailId)
    loadMailDetail(r.mailId);
}

function init() {
  $("refresh-btn").addEventListener("click", () => loadUsers());
  $("search").addEventListener("input", (e) => {
    state.filter = e.target.value;
    renderList();
  });
  renderHead($("users-thead"), USER_COLS, state.sort, toggleListSort);
  initMail();
  initTemplates();
  window.addEventListener("hashchange", onRouteChange);
  setInterval(tickRelTimes, 30000);
  onRouteChange();
  refreshMailBadge(); // best-effort unread badge before the inbox is visited
  if (parseRoute().view === "list") loadUsers();
}

// Guard so the pure helpers can be imported (and unit-tested) in Node.
if (typeof document !== "undefined") {
  if (document.readyState === "loading")
    document.addEventListener("DOMContentLoaded", init);
  else init();
}
