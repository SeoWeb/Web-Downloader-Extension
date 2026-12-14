/**
 * pagepocket-mail-worker — Cloudflare Email Service Worker for the admin
 * mail inbox hello@pagepocket.app (runbook §19).
 *
 * INBOUND-ONLY (module syntax, ExportedHandler object). Outbound mail does
 * NOT go through this worker: the backend (admin-service) sends directly
 * via Cloudflare Email Service SMTP (smtp.mx.cloudflare.net) using the
 * SMTP_* keys in pagepocket/.env (runbook §19; §2 table).
 *
 *   email(message, env, ctx)  INBOUND  hello@pagepocket.app → parse the raw
 *       MIME with postal-mime, extract metadata + bodies (attachment contents
 *       are DROPPED — names/sizes only), POST JSON to the admin-service
 *       ingest endpoint on the origin (env.INGEST_URL) authenticated by
 *       X-Mail-Ingest-Token (env.INGEST_TOKEN).
 *
 *   fetch(request, env, ctx)  minimal HTTP surface for probing only:
 *       GET /healthz → 200 {"ok":true}; everything else → 404.
 *
 * Env/bindings (wrangler.toml in this directory):
 *   vars    INGEST_URL   admin-service ingest endpoint (prod:
 *                        https://admin.pagepocket.app/api/admin/mail/ingest)
 *           MAIL_TO      the routed inbox address (hello@pagepocket.app)
 *   secrets INGEST_TOKEN  == host pagepocket/.env MAIL_INGEST_TOKEN
 *
 * Reject/error policy (per https://developers.cloudflare.com/email-service/
 * api/route-emails/email-handler/ as of 2026-12):
 *   - setReject() issues a PERMANENT 5xx SMTP reply — the sending server
 *     should NOT retry. It is used here ONLY for an intentional policy
 *     rejection (mail addressed to some other recipient).
 *   - For TRANSIENT failures (ingest down, timeout, non-2xx), the error is
 *     intentionally allowed to propagate (thrown): Cloudflare then returns a
 *     TEMPORARY 4xx and the sending server retries per its own policy, so
 *     real mail is queued and retried instead of bounced or dropped.
 */

import PostalMime from "postal-mime";

// caps (runbook §19): RFC 5322 limits a header line to 998 octets; bodies are
// capped far below the 25 MiB inbound message limit so ingest payloads stay
// small (mail_db stores them in MEDIUMTEXT).
const MAX_SUBJECT_LEN = 998;
const MAX_BODY_LEN = 500000;
const MAX_ATTACHMENT_ENTRIES = 10; // metadata entries kept; contents always dropped
const INGEST_TIMEOUT_MS = 15000;   // admin-service must answer within 15 s

function truncate(value, max) {
  return typeof value === "string" && value.length > max ? value.slice(0, max) : value;
}

function json(obj, status) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function attachmentSize(att) {
  // postal-mime returns attachment content as ArrayBuffer (default
  // attachmentEncoding) or, when encoded, as a string — we keep ONLY the
  // byte/char length and discard the content itself.
  if (att && att.content && typeof att.content.byteLength === "number") {
    return att.content.byteLength;
  }
  if (att && typeof att.content === "string") {
    return att.content.length;
  }
  return 0;
}

/* ------------------------------------------------------------------ */
/* INBOUND: hello@pagepocket.app → admin-service /api/admin/mail/ingest */
/* ------------------------------------------------------------------ */

async function handleInboundEmail(message, env) {
  // Recipient gate: Email Routing only invokes this worker per its routing
  // rules, but each invocation handles one envelope recipient — guard anyway.
  // Non-matching recipients are PERMANENTLY rejected (setReject = 5xx bounce,
  // documented policy: an explicit bounce beats a silent accept-and-drop).
  const mailTo = (env.MAIL_TO || "").toLowerCase();
  if (!mailTo || (message.to || "").toLowerCase() !== mailTo) {
    message.setReject(
      mailTo ? `this route only accepts mail for ${env.MAIL_TO}` : "worker misconfigured: MAIL_TO unset",
    );
    return;
  }

  // message.raw is a single-use ReadableStream — parse ONCE.
  const parsed = await PostalMime.parse(message.raw);

  const payload = {
    // Parsed From header (decoded); fall back to the envelope MAIL FROM.
    from:
      parsed.from && parsed.from.address
        ? parsed.from.address
        : message.from,
    to: message.to, // envelope RCPT TO — the address actually delivered
    subject: truncate(parsed.subject || "", MAX_SUBJECT_LEN),
    ...(parsed.text ? { text: truncate(parsed.text, MAX_BODY_LEN) } : {}),
    ...(parsed.html ? { html: truncate(parsed.html, MAX_BODY_LEN) } : {}),
    // dedup key on the backend (mail_db.emails.provider_message_id UNIQUE)
    ...(parsed.messageId || message.headers.get("message-id")
      ? { message_id: parsed.messageId || message.headers.get("message-id") }
      : {}),
    attachments: (parsed.attachments || [])
      .slice(0, MAX_ATTACHMENT_ENTRIES)
      .map((att) => ({ filename: att.filename || null, size: attachmentSize(att) })),
  };

  let response;
  try {
    response = await fetch(env.INGEST_URL, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "x-mail-ingest-token": env.INGEST_TOKEN,
      },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(INGEST_TIMEOUT_MS),
    });
  } catch (err) {
    // Timeout / network / DNS — transient by definition: rethrow so
    // Cloudflare answers 4xx temporary and the sender retries.
    console.error(`mail-worker: ingest unreachable: ${err && err.message}`);
    throw err;
  }

  if (!response.ok) {
    // Includes our own 401 (token drift after rotation) and 4xx/5xx from the
    // origin. Treated as TRANSIENT: the mail stays queued at the sending
    // server for hours while the operator fixes the backend — an immediate
    // permanent bounce (setReject) would drop real people's mail instead.
    console.error(`mail-worker: ingest returned HTTP ${response.status}`);
    throw new Error(`ingest failed with HTTP ${response.status}`);
  }
  // 2xx: accepted. Deliberately no setReject / no forward — the message is
  // stored in mail_db and shows up in the admin dashboard.
}

/* ------------------------------------------------------------------ */
/* HTTP: probing only — /healthz answers 200, everything else 404      */
/* ------------------------------------------------------------------ */

export default {
  async email(message, env /*, ctx */) {
    await handleInboundEmail(message, env);
  },

  async fetch(request /*, env, ctx */) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/healthz") {
      return json({ ok: true }, 200);
    }
    return json({ error: "not found" }, 404);
  },
};
