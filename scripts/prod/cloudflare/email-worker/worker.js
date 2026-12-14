/**
 * pagepocket-mail-worker — Cloudflare Email Service Worker for the admin
 * mail inbox hello@pagepocket.app (runbook §19).
 *
 * ONE worker, TWO handlers (module syntax, ExportedHandler object):
 *
 *   email(message, env, ctx)  INBOUND  hello@pagepocket.app → parse the raw
 *       MIME with postal-mime, extract metadata + bodies (attachment contents
 *       are DROPPED — names/sizes only), POST JSON to the admin-service
 *       ingest endpoint on the origin (env.INGEST_URL) authenticated by
 *       X-Mail-Ingest-Token (env.INGEST_TOKEN).
 *
 *   fetch(request, env, ctx)  OUTBOUND relay  admin-service → POST /send with
 *       X-Mail-Sender-Token (env.SENDER_TOKEN); the worker sends via the
 *       native `send_email` binding (env.EMAIL) and returns {"id": ...}.
 *
 * Env/bindings (wrangler.toml in this directory):
 *   vars    INGEST_URL   admin-service ingest endpoint (prod:
 *                        https://admin.pagepocket.app/api/admin/mail/ingest)
 *           MAIL_TO      the routed inbox address (hello@pagepocket.app)
 *           MAIL_FROM    the outbound sender address (hello@pagepocket.app)
 *   secrets INGEST_TOKEN  == host pagepocket/.env MAIL_INGEST_TOKEN
 *           SENDER_TOKEN  == host pagepocket/.env MAIL_SENDER_TOKEN
 *   binding EMAIL         send_email binding (Cloudflare Email Service)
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
const OUTBOUND_BODY_MAX_BYTES = 1000000; // sanity cap on the relay JSON body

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
/* OUTBOUND: admin-service POST /send → env.EMAIL.send()              */
/* ------------------------------------------------------------------ */

async function handleOutboundSend(request, env) {
  const token = request.headers.get("x-mail-sender-token") || "";
  if (!env.SENDER_TOKEN || token !== env.SENDER_TOKEN) {
    // constant detail — never reveal whether the header, the secret, or both
    // were wrong
    return json({ error: "unauthorized" }, 401);
  }

  const raw = await request.text();
  if (raw.length > OUTBOUND_BODY_MAX_BYTES) {
    return json({ error: "payload too large" }, 413);
  }

  let body;
  try {
    body = JSON.parse(raw);
  } catch {
    return json({ error: "invalid JSON body" }, 400);
  }

  const to = body.to;
  const subject = body.subject;
  const text = body.text;
  const html = body.html;
  if (typeof to !== "string" || !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(to)) {
    return json({ error: "field 'to' must be a valid email address string" }, 400);
  }
  if (typeof subject !== "string" || subject.length === 0) {
    return json({ error: "field 'subject' must be a non-empty string" }, 400);
  }
  if (typeof text !== "string" || text.length === 0) {
    return json({ error: "field 'text' must be a non-empty string" }, 400);
  }
  if (html !== undefined && html !== null && typeof html !== "string") {
    return json({ error: "field 'html' must be a string when present" }, 400);
  }
  if (!env.MAIL_FROM) {
    return json({ error: "worker misconfigured: MAIL_FROM unset" }, 500);
  }

  // body.from is accepted-and-ignored: this relay sends AS env.MAIL_FROM
  // only (display name "PagePocket") — the sender domain must be onboarded
  // to Email Sending, and allowing callers to pick arbitrary senders would
  // widen the abuse surface for a leaked SENDER_TOKEN.
  try {
    const result = await env.EMAIL.send({
      to,
      from: { email: env.MAIL_FROM, name: "PagePocket" },
      subject: truncate(subject, MAX_SUBJECT_LEN),
      text: truncate(text, MAX_BODY_LEN),
      ...(html ? { html: truncate(html, MAX_BODY_LEN) } : {}),
    });
    // EmailSendResult = { messageId }; synthesize when the binding returns
    // nothing (contract requires a non-empty id for mail_db bookkeeping).
    const id = (result && result.messageId) || crypto.randomUUID();
    return json({ id }, 200);
  } catch (error) {
    // TypeError (no .code) = our own send() argument was malformed → 400.
    // Coded Email Service errors (E_*) are upstream/provider failures → 502.
    if (error instanceof TypeError) {
      return json({ error: `send rejected payload: ${error.message}` }, 400);
    }
    const code = error && typeof error === "object" && "code" in error ? error.code : undefined;
    const detail = error instanceof Error ? error.message : String(error);
    console.error(`mail-worker: EMAIL.send failed (${code || "no-code"}): ${detail}`);
    return json({ error: "email send failed", code: code || null, detail }, 502);
  }
}

export default {
  async email(message, env /*, ctx */) {
    await handleInboundEmail(message, env);
  },

  async fetch(request, env /*, ctx */) {
    const url = new URL(request.url);

    if (request.method === "GET" && url.pathname === "/healthz") {
      return json({ ok: true }, 200);
    }

    if (url.pathname === "/send") {
      if (request.method !== "POST") {
        return json({ error: "method not allowed" }, 405);
      }
      return handleOutboundSend(request, env);
    }

    return json({ error: "not found" }, 404);
  },
};
