"""Admin service entry point: read-only admin data API (admin dashboard).

A tiny FastAPI service (the only HTTP service besides the api-gateway):
nginx proxies admin.pagepocket.app to 127.0.0.1:8091 on the host, so the
admin dashboard is same-origin and there is deliberately NO CORS. Every
``/api/admin/*`` route requires the shared secret in the ``X-Admin-Token``
header, compared with hmac.compare_digest (constant-time — header values
must never be compared with ``==``). ONE exception: POST
``/api/admin/mail/ingest`` authenticates by its own secret
(``X-Mail-Ingest-Token`` vs MAIL_INGEST_TOKEN) because its caller is the
Cloudflare Email Worker, not the dashboard. ``/healthz`` is
UNAUTHENTICATED: the compose healthcheck and operators probe it from
inside the host/container, and it must never leak or depend on the token.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# Make `python main.py` work from a repo checkout (pagepocket/shared next to
# services/) and keep working in the container, where PYTHONPATH already
# points at /app/shared. Idempotent: nonexistent entries are harmless.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared", "proto_generated"))

# `config` is consulted through the module as well as by name: create_app's
# injectable mail parameters (mail_sender_url / mail_sender_token) would
# shadow same-named config getters inside the closures.
import config as _config
from config import (
    DEV_ADMIN_TOKEN_DEFAULT,
    admin_api_token,
    enforce_startup_config,
    mail_from,
    mail_from_header,
    mail_ingest_token,
    migration_url_base,
)
from logging_config import configure_logging
from queries import (
    _parse_iso_naive_utc,
    fetch_user_detail,
    fetch_user_pages,
    fetch_users_overview,
    get_admin_engine,
    get_email,
    insert_inbound_email,
    insert_migration_token,
    insert_outbound_email,
    invalidate_pending_migration_tokens,
    list_emails,
    mail_message_id_exists,
    mail_unread_count,
    mark_inbound_read,
    user_email,
    user_exists,
    utc_iso,
)

enforce_startup_config()
configure_logging()

ADMIN_TOKEN_HEADER = "X-Admin-Token"
MAIL_INGEST_HEADER = "X-Mail-Ingest-Token"
MAIL_SENDER_TOKEN_HEADER = "X-Mail-Sender-Token"
ADMIN_PREFIX = "/api/admin/"
MAIL_INGEST_PATH = "/api/admin/mail/ingest"  # authenticated by ITS OWN token
PORT = 8091

# Mail contract caps (mirror the mail_db.emails column contract and the
# ingest route's documented limits).
EMAIL_ADDR_MAX_CHARS = 320  # RFC 5321 path limit, and the column width
MAIL_SUBJECT_MAX_CHARS = 998
MAIL_BODY_MAX_CHARS = 500_000
MAIL_ATTACHMENTS_MAX = 10
MAIL_ATTACHMENT_FILENAME_MAX_CHARS = 255
MAIL_PROVIDER_MESSAGE_ID_MAX_CHARS = 255
MAIL_LIST_DEFAULT_LIMIT = 50
MAIL_LIST_MAX_LIMIT = 200
MAIL_PREVIEW_MAX_CHARS = 200  # queries._mail_preview enforces the same cap
MAIL_SEND_TIMEOUT_SECONDS = 15.0
MAIL_ERROR_DETAIL_MAX_CHARS = 2000

# Email-shaped = something@domain.tld with no whitespace. Deliberately
# pragmatic: the Cloudflare Email Worker only relays verified addresses,
# and the send route's "to" is validated the same way before it reaches
# the worker. Length is capped at the RFC 5321 path limit.
_EMAIL_SHAPE_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _email_shape_ok(value) -> bool:
    """Email-shaped per the ingest/send contract: local@domain.tld, no
    whitespace, at most 320 chars. None/empty is never valid."""
    if not value or not isinstance(value, str) or len(value) > EMAIL_ADDR_MAX_CHARS:
        return False
    return _EMAIL_SHAPE_RE.match(value) is not None


def _truncate_optional(value, max_chars: int) -> str | None:
    """Contract truncation for optional strings; empty becomes NULL."""
    if value is None:
        return None
    return str(value)[:max_chars] or None


def _normalize_attachments(raw) -> list | None:
    """[{filename, size}] metadata only (no content), capped at 10 entries
    with 255-char filenames — the storage contract of mail_db.emails."""
    if not raw:
        return None
    normalized = []
    for entry in raw[:MAIL_ATTACHMENTS_MAX]:
        if not isinstance(entry, dict):
            continue
        try:
            size = int(entry.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        normalized.append(
            {
                "filename": str(entry.get("filename") or "")[:MAIL_ATTACHMENT_FILENAME_MAX_CHARS],
                "size": size,
            }
        )
    return normalized or None


class MailIngestBody(BaseModel):
    """POST /api/admin/mail/ingest — one delivery from the Cloudflare
    Email Worker. ``from`` is a Python keyword, hence the alias. Every
    field is optional AT THE PYDANTIC LAYER so the route can answer the
    contract's exact 400s (missing from/to included) instead of a bare
    422."""

    from_: str | None = Field(default=None, alias="from")
    to: str | None = None
    subject: str | None = None
    text: str | None = None
    html: str | None = None
    message_id: str | None = None
    attachments: list | None = None


class MailSendBody(BaseModel):
    """POST /api/admin/mail/send — the dashboard compose form."""

    to: str | None = None
    subject: str | None = None
    text: str | None = None
    html: str | None = None


def _token_matches(provided: str, expected: str) -> bool:
    """Constant-time comparison, failing closed on either side being empty.

    An unset/empty expected token means "no admin access configured": the
    middleware must never let an empty header match an empty secret.
    """
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def create_app(
    engine=None,
    expected_token: str | None = None,
    ingest_token: str | None = None,
    mail_sender_url: str | None = None,
    mail_sender_token: str | None = None,
    mail_from_value: str | None = None,
) -> FastAPI:
    """Build the FastAPI app.

    ``engine``/``expected_token`` are injectable for tests; production
    boots resolve them from the environment (DB_URL / ADMIN_API_TOKEN).
    The mail parameters (``ingest_token``, ``mail_sender_url``,
    ``mail_sender_token``, ``mail_from_value``) follow the same pattern —
    None means "resolve from the environment" (MAIL_INGEST_TOKEN /
    CF_MAIL_SENDER_URL / MAIL_SENDER_TOKEN / MAIL_FROM).
    """
    resolved_engine = engine if engine is not None else None

    def _engine():
        # Lazily (re)build from env so importing main.py never opens a DB
        # connection; create_engine itself is lazy, this just caches it.
        nonlocal resolved_engine
        if resolved_engine is None:
            resolved_engine = get_admin_engine()
        return resolved_engine

    def _expected_token() -> str:
        if expected_token is not None:
            return expected_token
        return admin_api_token()

    def _ingest_token() -> str:
        if ingest_token is not None:
            return ingest_token
        return mail_ingest_token()

    def _mail_sender_url() -> str:
        if mail_sender_url is not None:
            return mail_sender_url
        return _config.mail_sender_url()

    def _mail_sender_token() -> str:
        if mail_sender_token is not None:
            return mail_sender_token
        return _config.mail_sender_token()

    def _mail_from_header_value() -> str:
        if mail_from_value is not None:
            return mail_from_header(mail_from_value)
        return mail_from_header()

    def _mail_from_addr() -> str:
        """The bare From ADDRESS for the mail_db.emails.from_addr column
        (the display-name header goes to the worker, not the column)."""
        if mail_from_value is not None:
            return mail_from(mail_from_value)
        return mail_from()

    app = FastAPI(
        title="PagePocket Admin API",
        version="v1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,  # read-only surface = the routes below; no schema publishing
    )

    @app.middleware("http")
    async def admin_token_guard(request, call_next):
        """401 {"detail":"unauthorized"} for /api/admin/* without the secret.

        /healthz stays public (compose healthcheck + operator probes); the
        OpenAPI docs routes are disabled above so the surface is exactly
        the read/write admin routes plus health. POST
        /api/admin/mail/ingest is the one /api/admin/* path that does NOT
        take X-Admin-Token: its caller is the Cloudflare Email Worker and
        it authenticates by its own MAIL_INGEST_TOKEN secret (checked
        first — it shares the /api/admin/ prefix).
        """
        path = request.url.path
        if path == MAIL_INGEST_PATH:
            provided = request.headers.get(MAIL_INGEST_HEADER, "")
            if not _token_matches(provided, _ingest_token()):
                return JSONResponse(status_code=401, content={"detail": "unauthorized"})
            return await call_next(request)
        if path.startswith(ADMIN_PREFIX):
            provided = request.headers.get(ADMIN_TOKEN_HEADER, "")
            if not _token_matches(provided, _expected_token()):
                return JSONResponse(status_code=401, content={"detail": "unauthorized"})
        return await call_next(request)

    @app.get("/api/admin/users")
    def list_users():
        return {
            "users": fetch_users_overview(_engine()),
            "generated_at": utc_iso(datetime.now(UTC)),
        }

    @app.get("/api/admin/users/{user_id}")
    def user_detail(user_id: str):
        detail = fetch_user_detail(_engine(), user_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="not found")
        return detail

    @app.get("/api/admin/users/{user_id}/pages")
    def user_pages(user_id: str):
        engine = _engine()
        if not user_exists(engine, user_id):
            raise HTTPException(status_code=404, detail="not found")
        pages = fetch_user_pages(engine, user_id)
        return {"pages": pages, "count": len(pages)}

    # One-time Google migration link (google-only-auth): a tightly scoped
    # admin write (sha256 of a raw token stored, raw value returned in the
    # URL only; mail ingest/store below is the other write surface, under a
    # different secret). The middleware above already required X-Admin-Token
    # for this path.
    @app.post("/api/admin/users/{user_id}/migration-link")
    def create_migration_link(user_id: str):
        engine = _engine()
        if not user_exists(engine, user_id):
            raise HTTPException(status_code=404, detail="user not found")
        raw = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        # DB stores naive UTC; the response carries the Z-suffixed ISO form.
        expires = (datetime.now(UTC) + timedelta(days=30)).astimezone(UTC)
        # Single active token per user: expire any still-unclaimed link
        # FIRST, then insert the new one (each helper commits; worst case
        # between the two is "no active link", never two).
        invalidate_pending_migration_tokens(engine, user_id)
        insert_migration_token(
            engine,
            user_id,
            token_hash,
            expires,
            token_id=str(uuid.uuid4()),  # id column convention: refresh_tokens/migration_tokens default
        )
        return {
            "url": f"{migration_url_base()}/migrate?token={raw}",
            "expires_at": utc_iso(expires),
            "user_email": user_email(engine, user_id),
        }

    # -- Mail inbox (admin-mail-inbox, Cloudflare-native) ------------------
    # A Cloudflare Email Worker POSTs inbound mail for hello@pagepocket.app
    # to /ingest; outbound mail is relayed through the Cloudflare
    # send-worker. Every row lives in mail_db.emails (sibling ops scripts
    # provision the schema + the pagepocket_admin grants). The ingest route
    # is the ONE /api/admin/* path that does NOT take X-Admin-Token — the
    # middleware authenticates it by MAIL_INGEST_TOKEN instead.

    @app.post(MAIL_INGEST_PATH)
    def mail_ingest(body: MailIngestBody):
        """Receive one inbound mail from the Cloudflare Email Worker.

        Auth: X-Mail-Ingest-Token (see the middleware — NOT X-Admin-Token).
        Contract: validate addresses (400) -> truncate to the storage caps
        -> dedupe on provider message id -> store direction='in',
        status='received'. A repeated message_id answers 200
        ``{"status": "duplicate"}`` so the worker never treats delivery as
        failed and retries.
        """
        if not _email_shape_ok(body.from_):
            raise HTTPException(status_code=400, detail="invalid from address")
        if not _email_shape_ok(body.to):
            raise HTTPException(status_code=400, detail="invalid to address")
        engine = _engine()
        message_id = None
        if body.message_id is not None and str(body.message_id).strip():
            message_id = str(body.message_id).strip()[:MAIL_PROVIDER_MESSAGE_ID_MAX_CHARS]
            if mail_message_id_exists(engine, message_id):
                return {"status": "duplicate"}
        attachments = _normalize_attachments(body.attachments)
        email_id = str(uuid.uuid4())
        stored = insert_inbound_email(
            engine,
            email_id=email_id,
            from_addr=body.from_.strip(),
            to_addr=body.to.strip(),
            subject=_truncate_optional(body.subject, MAIL_SUBJECT_MAX_CHARS),
            text_body=_truncate_optional(body.text, MAIL_BODY_MAX_CHARS),
            html_body=_truncate_optional(body.html, MAIL_BODY_MAX_CHARS),
            attachments_json=json.dumps(attachments) if attachments is not None else None,
            provider_message_id=message_id,
        )
        if not stored:
            # Lost the insert race against a concurrent delivery of the
            # same message — the UNIQUE key did its job.
            return {"status": "duplicate"}
        return {"status": "received", "id": email_id}

    @app.get("/api/admin/mail")
    def list_mail(
        address: str | None = None,
        before: str | None = None,
        before_id: str | None = None,
        limit: int = MAIL_LIST_DEFAULT_LIMIT,
    ):
        """Inbox list, newest first (created_at DESC, id DESC), with the
        unread count.

        ``address`` keeps only mails whose counterparty matches (from on
        inbound / to on outbound), case-insensitively. ``before`` is the
        keyset pagination cursor — an ISO datetime (Z or offset accepted);
        pass ``before_id`` alongside it so rows sharing the cursor's
        second (DATETIME granularity) cannot straddle pages. ``limit`` is
        clamped to [1, 200]. ``unread_count`` honors the address filter
        but never the pagination cursor.
        """
        before_dt = None
        if before is not None:
            try:
                before_dt = _parse_iso_naive_utc(before)
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid before datetime")
        engine = _engine()
        emails = list_emails(
            engine,
            address=address,
            before=before_dt,
            before_id=before_id,
            limit=max(1, min(int(limit), MAIL_LIST_MAX_LIMIT)),
        )
        return {"emails": emails, "unread_count": mail_unread_count(engine, address=address)}

    @app.get("/api/admin/mail/{email_id}")
    def mail_detail(email_id: str):
        """Full record for one mail.

        Side effect (documented contract): for INBOUND mail a NULL
        read_at is stamped with the database's UTC_TIMESTAMP() — opening
        a mail IS reading it. The response echoes the DB-stamped value
        (re-read, not a client clock). Outbound rows carry no unread
        state and are never stamped. Unknown id -> 404.
        """
        engine = _engine()
        row = get_email(engine, email_id)
        if row is None:
            raise HTTPException(status_code=404, detail="not found")
        if row["direction"] == "in" and row["read_at"] is None:
            mark_inbound_read(engine, email_id)
            row = get_email(engine, email_id)
        return row

    @app.post("/api/admin/mail/send")
    def mail_send(body: MailSendBody):
        """Send one outbound mail through the Cloudflare send-worker.

        503 when CF_MAIL_SENDER_URL is not configured (dev without a
        deployed worker — never reachable in prod, where the compose
        ``${:?}`` guard requires it). The worker call is synchronous with
        a ~15s timeout: on 2xx the row is stored with status='sent' plus
        the worker's message id as provider_message_id; on non-2xx,
        timeout or connection error the row is stored with
        status='failed' + error detail and the route answers 502
        ``{"detail": "send failed"}`` — the failed row is the audit
        trail, the mail did NOT go out.
        """
        to_addr = (body.to or "").strip()
        subject = (body.subject or "").strip()
        text_body = body.text or ""
        if not _email_shape_ok(to_addr):
            raise HTTPException(status_code=400, detail="invalid to address")
        if not subject or len(subject) > MAIL_SUBJECT_MAX_CHARS:
            raise HTTPException(status_code=400, detail="invalid subject")
        if not text_body or len(text_body) > MAIL_BODY_MAX_CHARS:
            raise HTTPException(status_code=400, detail="invalid text body")
        if body.html is not None and len(body.html) > MAIL_BODY_MAX_CHARS:
            raise HTTPException(status_code=400, detail="invalid html body")
        sender_url = _mail_sender_url()
        if not sender_url:
            raise HTTPException(status_code=503, detail="mail sending not configured")

        payload = {
            "from": _mail_from_header_value(),
            "to": to_addr,
            "subject": subject,
            "text": text_body,
        }
        if body.html is not None:
            payload["html"] = body.html
        headers = {}
        sender_token = _mail_sender_token()
        if sender_token:
            headers[MAIL_SENDER_TOKEN_HEADER] = sender_token

        email_id = str(uuid.uuid4())
        engine = _engine()
        try:
            response = httpx.post(
                sender_url, json=payload, headers=headers, timeout=MAIL_SEND_TIMEOUT_SECONDS
            )
        except httpx.HTTPError as exc:
            insert_outbound_email(
                engine,
                email_id=email_id,
                from_addr=_mail_from_addr(),
                to_addr=to_addr,
                subject=subject,
                text_body=text_body,
                html_body=body.html,
                status="failed",
                error=f"send-worker unreachable: {exc}"[:MAIL_ERROR_DETAIL_MAX_CHARS],
                provider_message_id=None,
            )
            raise HTTPException(status_code=502, detail="send failed")

        if not 200 <= response.status_code < 300:
            insert_outbound_email(
                engine,
                email_id=email_id,
                from_addr=_mail_from_addr(),
                to_addr=to_addr,
                subject=subject,
                text_body=text_body,
                html_body=body.html,
                status="failed",
                error=(
                    f"send-worker {response.status_code}: "
                    f"{response.text[:MAIL_ERROR_DETAIL_MAX_CHARS]}"
                ),
                provider_message_id=None,
            )
            raise HTTPException(status_code=502, detail="send failed")

        provider_message_id = None
        try:
            provider_message_id = (
                str(response.json().get("id") or "")[:MAIL_PROVIDER_MESSAGE_ID_MAX_CHARS]
                or None
            )
        except ValueError:
            provider_message_id = None  # no JSON body — the mail still went out
        insert_outbound_email(
            engine,
            email_id=email_id,
            from_addr=_mail_from_addr(),
            to_addr=to_addr,
            subject=subject,
            text_body=text_body,
            html_body=body.html,
            status="sent",
            error=None,
            provider_message_id=provider_message_id,
        )
        return {"id": email_id, "status": "sent"}

    @app.get("/healthz")
    def healthz():
        # Unauthenticated liveness only — no DB probe (a DB blip must not
        # flap the container health; the routes themselves surface DB
        # errors to nginx/logs).
        return {"status": "ok", "service": "admin-service"}

    return app


# Dev-boot safety net (production is enforced by enforce_startup_config +
# the compose ${ADMIN_API_TOKEN:?} guard): warn loudly when the well-known
# dev default is what guards a running admin API.
if admin_api_token() == DEV_ADMIN_TOKEN_DEFAULT:
    logging.getLogger(__name__).warning(
        "ADMIN_API_TOKEN is the well-known development default — the admin "
        "API is protected only by a public value until a real secret is set"
    )

app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
