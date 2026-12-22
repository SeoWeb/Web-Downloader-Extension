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
import smtplib
import sys
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

# Make `python main.py` work from a repo checkout (pagepocket/shared next to
# services/) and keep working in the container, where PYTHONPATH already
# points at /app/shared. Idempotent: nonexistent entries are harmless.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared", "proto_generated"))

# `config` and `mailer` are consulted through the module as well as by name:
# create_app's injectable mail parameters (smtp_host_value / mail_from_value)
# would shadow same-named config getters inside the closures, and tests swap
# the process-wide mailer via mailer.set_mailer.
import config as _config
import mailer as mailer_mod
import templates as templates_mod
from config import (
    DEV_ADMIN_TOKEN_DEFAULT,
    admin_api_token,
    enforce_startup_config,
    mail_from,
    mail_ingest_token,
    migration_url_base,
    pro_url_base,
)
from logging_config import configure_logging
from queries import (
    _parse_iso_naive_utc,
    delete_template,
    fetch_user_detail,
    fetch_user_pages,
    fetch_users_overview,
    get_admin_engine,
    get_email,
    get_template,
    insert_inbound_email,
    insert_migration_token,
    insert_outbound_email,
    insert_pro_grant_token,
    insert_template,
    invalidate_pending_migration_tokens,
    invalidate_pending_pro_grant_tokens,
    list_emails,
    list_templates,
    list_user_emails,
    mail_message_id_exists,
    mail_unread_count,
    mark_inbound_read,
    update_template,
    user_email,
    user_exists,
    user_mail_target,
    utc_iso,
)

enforce_startup_config()
configure_logging()

logger = logging.getLogger(__name__)

ADMIN_TOKEN_HEADER = "X-Admin-Token"
MAIL_INGEST_HEADER = "X-Mail-Ingest-Token"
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
MAIL_PROVIDER_MESSAGE_ID_MAX_CHARS = 255  # ingest dedupe key; column width
MAIL_LIST_DEFAULT_LIMIT = 50
MAIL_LIST_MAX_LIMIT = 200
MAIL_PREVIEW_MAX_CHARS = 200  # queries._mail_preview enforces the same cap
MAIL_ERROR_DETAIL_MAX_CHARS = 2000
# Template contract caps (mail_db.email_templates column contract).
TEMPLATE_NAME_MAX_CHARS = 255

# Email-shaped = something@domain.tld with no whitespace. Deliberately
# pragmatic: the Cloudflare Email Worker only relays verified addresses,
# and the send route's "to" is validated the same way before it reaches
# SMTP. Length is capped at the RFC 5321 path limit.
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


def _validated_template_fields(body: "MailTemplateBody") -> tuple[str, str, str]:
    """ ``(name, subject_template, body_template)`` or HTTP 400.

    The create/update contract: name non-empty ≤255, subject non-empty
    ≤998, body non-empty ≤500 000 (the emails body cap). Name and subject
    are stripped (they are single-line header-ish fields, same as the
    send route's subject); the body is kept verbatim — whitespace in a
    template body is content.
    """
    name = (body.name or "").strip()
    subject = (body.subject_template or "").strip()
    text_body = body.body_template or ""
    if not name or len(name) > TEMPLATE_NAME_MAX_CHARS:
        raise HTTPException(status_code=400, detail="invalid name")
    if not subject or len(subject) > MAIL_SUBJECT_MAX_CHARS:
        raise HTTPException(status_code=400, detail="invalid subject")
    if not text_body or len(text_body) > MAIL_BODY_MAX_CHARS:
        raise HTTPException(status_code=400, detail="invalid body")
    return name, subject, text_body


def _template_variables(row: dict) -> list[str]:
    """Distinct ``{{placeholder}}`` names across subject + body (sorted,
    lowercase — templates.extract_variables). Detail/list payloads only."""
    return sorted(
        set(templates_mod.extract_variables(row["subject_template"]))
        | set(templates_mod.extract_variables(row.get("body_template") or ""))
    )


def _template_full_payload(row: dict) -> dict:
    """Full template row (create / read / update responses)."""
    return {
        "id": row["id"],
        "name": row["name"],
        "subject_template": row["subject_template"],
        "body_template": row["body_template"],
        "variables": _template_variables(row),
        "sent_count": row["sent_count"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _template_list_payload(row: dict) -> dict:
    """Summary template row (list responses — no body_template)."""
    return {
        "id": row["id"],
        "name": row["name"],
        "subject_template": row["subject_template"],
        "variables": _template_variables(row),
        "sent_count": row["sent_count"],
        "updated_at": row["updated_at"],
    }


def _issue_migration_link(engine, user_id: str) -> tuple[str, str]:
    """Generate a fresh one-time migration link — THE single code path,
    shared by POST /api/admin/users/{id}/migration-link and the
    send-template route (which must reuse it exactly).

    Same semantics as before the extraction: a fresh 32-byte urlsafe
    token (only its sha256 hexdigest is stored — the raw value lives in
    the issued URL), a 30-day expiry, every still-unclaimed link for the
    user expired FIRST (single-active-token policy), then the insert.
    Returns ``(url, expires_at_iso_z)``.
    """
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
    return f"{migration_url_base()}/migrate?token={raw}", utc_iso(expires)


def _issue_pro_grant_link(engine, user_id: str) -> tuple[str, str]:
    """Generate a fresh one-time free-Pro-month gift link — the pro-admin
    mirror of _issue_migration_link above (the send-template route reuses
    both verbatim; a template may carry either or both placeholders).

    Same semantics: a fresh 32-byte urlsafe token (only its sha256
    hexdigest is stored — the raw value lives in the issued URL), a 30-day
    expiry, every still-unclaimed gift link for the user expired FIRST
    (single-active-token policy), then the insert. The link points at
    ``<PRO_URL_BASE>/pro?token=...`` (redemption is the gateway's public
    POST /api/v1/account/pro/redeem). Returns ``(url, expires_at_iso_z)``.
    """
    raw = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    # DB stores naive UTC; the response carries the Z-suffixed ISO form.
    expires = (datetime.now(UTC) + timedelta(days=30)).astimezone(UTC)
    # Single active token per user: expire any still-unclaimed link
    # FIRST, then insert the new one (each helper commits; worst case
    # between the two is "no active link", never two).
    invalidate_pending_pro_grant_tokens(engine, user_id)
    insert_pro_grant_token(
        engine,
        user_id,
        token_hash,
        expires,
        token_id=str(uuid.uuid4()),  # id column convention: migration_tokens/pro_grant_tokens default
    )
    return f"{pro_url_base()}/pro?token={raw}", utc_iso(expires)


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


class MailTemplateBody(BaseModel):
    """POST/PUT /api/admin/mail/templates — create/replace a template.

    Fields are optional AT THE PYDANTIC LAYER (the ingest/send pattern):
    the route answers the contract's 400s for missing/invalid fields
    instead of a bare 422."""

    name: str | None = None
    subject_template: str | None = None
    body_template: str | None = None


class MailTemplatePreviewBody(BaseModel):
    """POST /api/admin/mail/templates/preview — server-side render of a
    stored template against an ad-hoc context (no row is written)."""

    template_id: str | None = None
    context: dict | None = None


class SendTemplateBody(BaseModel):
    """POST /api/admin/users/{user_id}/send-template."""

    template_id: str | None = None


def _token_matches(provided: str, expected: str) -> bool:
    """Constant-time comparison, failing closed on either side being empty.

    An unset/empty expected token means "no admin access configured": the
    middleware must never let an empty header match an empty secret.
    """
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


# -- Self-diagnosing grant failures (harden-admin-grants D5) ---------------
# A REVOKE-first grant-script run whose list missed a privilege once turned
# every admin mail endpoint into a bare 500 (2026-12-21). MySQL permission
# denials are now answered with a JSON diagnosis naming the fix command and
# logged with a stable, greppable marker. ONLY these errnos qualify:
#   1142 ER_TABLEACCESS_DENIED_ERROR   "<PRIV> command denied ... for table"
#   1143 ER_COLUMNACCESS_DENIED_ERROR  "... for column '<c>' in table '<t>'"
#   1044 ER_DBACCESS_DENIED_ERROR      "Access denied for user ... to database"
# NOT 1141 (ER_NONEXISTING_GRANT — a GRANT/REVOKE/SHOW GRANTS statement
# error a denied query never raises) and NOT 1045 (login failure: a
# credentials problem the fix command would not solve).
GRANT_MISSING_MARKER = "admin_grant_missing"
GRANT_MISSING_ERRNOS = frozenset({1142, 1143, 1044})
GRANT_FIX_COMMAND = "scripts/prod/create-admin-db-user.sh --yes"
GRANT_MISSING_HINT = (
    f"admin DB user missing grants — run {GRANT_FIX_COMMAND} on the host"
)

_DENIED_PRIV_RE = re.compile(r"^\s*([A-Z][A-Z ]*?) command denied", re.IGNORECASE)
_DENIED_TABLE_RE = re.compile(r"\bin table '([^']+)'|\bfor table '([^']+)'", re.IGNORECASE)
_DENIED_DB_RE = re.compile(r"to database '([^']+)'", re.IGNORECASE)


def _mysql_errno(exc: BaseException) -> tuple[int, str] | None:
    """(errno, message) when ``exc`` is a DBAPI (pymysql) error, else None."""
    args = getattr(exc, "args", None)
    if not args or not isinstance(args[0], int) or isinstance(args[0], bool):
        return None
    if not type(exc).__module__.startswith("pymysql"):
        return None
    return args[0], str(args[1]) if len(args) > 1 else ""


def _find_grant_error(exc: BaseException):
    """Walk the chain (SQLAlchemy ``.orig``, ``__cause__``, ``__context__``)
    for a MySQL permission denial. Returns (errno, message, sql) or None."""
    seen: set[int] = set()
    stack: list[tuple[BaseException, str]] = [(exc, "")]
    while stack:
        cur, sql_text = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        sql_text = getattr(cur, "statement", None) or sql_text
        hit = _mysql_errno(cur)
        if hit is not None and hit[0] in GRANT_MISSING_ERRNOS:
            return hit[0], hit[1], sql_text or ""
        for nxt in (getattr(cur, "orig", None), cur.__cause__, cur.__context__):
            if isinstance(nxt, BaseException):
                stack.append((nxt, sql_text))
    return None


def parse_grant_error(errno: int, message: str, sql_text: str = "") -> tuple[str, str]:
    """(privilege, table) from a MySQL permission-denied message.

    ``table`` is ``schema.table`` when the schema is in the message or can
    be read off the failing statement, the bare table name otherwise, and
    ``schema.*`` for a database-level (1044) denial. ``unknown`` when the
    text does not parse.
    """
    privilege = "unknown"
    table = "unknown"
    m = _DENIED_PRIV_RE.search(message or "")
    if m:
        privilege = " ".join(m.group(1).upper().split())
    if errno == 1044:
        d = _DENIED_DB_RE.search(message or "")
        if d:
            table = f"{d.group(1)}.*"
        return privilege, table
    t = _DENIED_TABLE_RE.search(message or "")
    if t:
        table = t.group(1) or t.group(2)
        if "." not in table and sql_text:
            q = re.search(
                r"`?([A-Za-z0-9_$]+)`?\.`?" + re.escape(table) + r"`?\b", sql_text
            )
            if q:
                table = f"{q.group(1)}.{table}"
    return privilege, table


def create_app(
    engine=None,
    expected_token: str | None = None,
    ingest_token: str | None = None,
    smtp_host_value: str | None = None,
    mail_from_value: str | None = None,
) -> FastAPI:
    """Build the FastAPI app.

    ``engine``/``expected_token`` are injectable for tests; production
    boots resolve them from the environment (DB_URL / ADMIN_API_TOKEN).
    The mail parameters (``ingest_token``, ``smtp_host_value``,
    ``mail_from_value``) follow the same pattern — None means "resolve
    from the environment" (MAIL_INGEST_TOKEN / SMTP_HOST / MAIL_FROM).
    The SMTP driver itself is the service-local mailer module's
    process-wide instance (mailer.get_mailer; tests install a mock with
    mailer.set_mailer).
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

    def _smtp_host() -> str:
        if smtp_host_value is not None:
            return smtp_host_value
        return _config.smtp_host()

    def _mail_from_addr() -> str:
        """The bare From ADDRESS for the mail_db.emails.from_addr column
        (the mailer builds the display-name ``From:`` header itself)."""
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

    @app.exception_handler(Exception)
    async def grant_failure_handler(request, exc):
        """Self-diagnosing 500 for missing DB grants (design D5).

        Matches only MySQL errnos 1142/1143/1044 anywhere in the exception
        chain; everything else keeps the previous bare plain-text 500
        (Starlette's ServerErrorMiddleware still re-raises, so the
        traceback is logged exactly as before)."""
        found = _find_grant_error(exc)
        if found is None:
            return PlainTextResponse("Internal Server Error", status_code=500)
        errno, message, sql_text = found
        privilege, table = parse_grant_error(errno, message, sql_text)
        logger.error(
            '%s errno=%s privilege=%s table=%s route=%s %s fix="run %s on the host"',
            GRANT_MISSING_MARKER,
            errno,
            privilege,
            table,
            request.method,
            request.url.path,
            GRANT_FIX_COMMAND,
        )
        return JSONResponse(
            status_code=500,
            content={
                "error": GRANT_MISSING_MARKER,
                "table": table,
                "privilege": privilege,
                "hint": GRANT_MISSING_HINT,
            },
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
    # for this path. Link generation itself is _issue_migration_link (the
    # module-level helper send-template reuses verbatim).
    @app.post("/api/admin/users/{user_id}/migration-link")
    def create_migration_link(user_id: str):
        engine = _engine()
        if not user_exists(engine, user_id):
            raise HTTPException(status_code=404, detail="user not found")
        url, expires_at = _issue_migration_link(engine, user_id)
        return {
            "url": url,
            "expires_at": expires_at,
            "user_email": user_email(engine, user_id),
        }

    # -- Per-user mail history + template send (template-send-from-user) --
    # Both extend the mail inbox onto the user's timeline: history lists
    # mail_db.emails rows attributed to the user (or legacy compose sends
    # to the same address), send-template mails a stored template rendered
    # server-side. Same X-Admin-Token middleware as every route above.

    @app.get("/api/admin/users/{user_id}/emails")
    def user_emails(user_id: str):
        """The user's mail history, newest first (created_at DESC, id DESC).

        Matches the rows carrying the user_id attribution OR legacy manual
        compose sends that carry no user_id but went to the same address
        (so adopting templates keeps the old history visible). Unknown
        user -> 404. Shape per entry: {id, direction, to_addr, subject,
        status, template_name, read_at, created_at} — template_name is the
        DENORMALIZED name captured at send time and survives template
        deletion/renames.
        """
        engine = _engine()
        target = user_mail_target(engine, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="not found")
        return {"emails": list_user_emails(engine, user_id=user_id, email=target["email"])}

    @app.post("/api/admin/users/{user_id}/send-template")
    def send_mail_template(user_id: str, body: SendTemplateBody):
        """Render + send a stored template to one user.

        Order of gates: 404 unknown user, then 404 unknown template, then
        503 when SMTP is not configured — the 503 deliberately fires
        BEFORE any link is issued, keeping /api/admin/mail/send's
        "503 writes nothing" semantics (a 503 must never burn the user's
        pending link). Each link kind is generated through the SAME
        helper its dedicated route uses (invalidate pending + 30-day
        expiry) IF AND ONLY IF the template text contains the matching
        placeholder: ``{{migration_link}}`` → _issue_migration_link
        (``migration_link`` + ``migration_expires_at`` join the context),
        ``{{pro_link}}`` → _issue_pro_grant_link (``pro_link`` +
        ``pro_expires_at``). The two are independent — a template may
        carry both (two invalidations, two fresh tokens) or either alone;
        without a placeholder both of its variables stay untouched.
        ``name`` context: the account name, else the email local-part.

        Then the exact /api/admin/mail/send semantics: synchronous SMTP
        submission (15 s mailer timeout); success stores direction='out'
        status='sent' with the RENDERED subject/body, the attribution
        triple (user_id / template_id / template_name — the name kept
        denormalized so history survives template deletion) and a fresh
        UUID provider_message_id; SMTP failure stores the same row as
        status='failed' + error and answers 502 {"detail":"send failed"}.
        """
        engine = _engine()
        target = user_mail_target(engine, user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="user not found")
        template = get_template(engine, (body.template_id or "").strip())
        if template is None:
            raise HTTPException(status_code=404, detail="template not found")
        if not _smtp_host():
            raise HTTPException(status_code=503, detail="mail sending not configured")

        email_addr = target["email"]
        context = {
            "email": email_addr,
            "name": (target["name"] or "").strip() or email_addr.partition("@")[0],
        }
        migration_link = None
        migration_expires_at = None
        pro_link = None
        pro_expires_at = None
        template_vars = set(_template_variables(template))
        if "migration_link" in template_vars:
            migration_link, migration_expires_at = _issue_migration_link(engine, user_id)
            context["migration_link"] = migration_link
            context["migration_expires_at"] = migration_expires_at
        # Independent of the migration block: a template may reference BOTH
        # link kinds (two invalidations, two tokens) or either alone.
        if "pro_link" in template_vars:
            pro_link, pro_expires_at = _issue_pro_grant_link(engine, user_id)
            context["pro_link"] = pro_link
            context["pro_expires_at"] = pro_expires_at
        subject, text_body = templates_mod.render(
            template["subject_template"], template["body_template"], context
        )

        email_id = str(uuid.uuid4())
        # SMTP exposes no provider id — a fresh UUID fills the UNIQUE
        # provider_message_id column instead (the plain-send convention).
        provider_message_id = str(uuid.uuid4())
        attribution = {
            "user_id": target["id"],
            "template_id": template["id"],
            "template_name": template["name"],
        }
        try:
            mailer_mod.get_mailer().send(email_addr, subject, text_body)
        except (smtplib.SMTPException, OSError) as exc:
            insert_outbound_email(
                engine,
                email_id=email_id,
                from_addr=_mail_from_addr(),
                to_addr=email_addr,
                subject=subject,
                text_body=text_body,
                html_body=None,
                status="failed",
                error=f"{exc.__class__.__name__}: {exc}"[:MAIL_ERROR_DETAIL_MAX_CHARS],
                provider_message_id=None,
                **attribution,
            )
            raise HTTPException(status_code=502, detail="send failed")

        insert_outbound_email(
            engine,
            email_id=email_id,
            from_addr=_mail_from_addr(),
            to_addr=email_addr,
            subject=subject,
            text_body=text_body,
            html_body=None,
            status="sent",
            error=None,
            provider_message_id=provider_message_id,
            **attribution,
        )
        return {
            "id": email_id,
            "status": "sent",
            "migration_link": migration_link,
            "migration_expires_at": migration_expires_at,
            "pro_link": pro_link,
            "pro_expires_at": pro_expires_at,
        }

    # -- Mail inbox (admin-mail-inbox, Cloudflare-native) ------------------
    # A Cloudflare Email Worker POSTs inbound mail for hello@pagepocket.app
    # to /ingest; outbound mail is sent DIRECTLY via SMTP submission
    # (Cloudflare Email Service, the same SMTP_* keys auth-service's mailer
    # uses — see mailer.py). Every row lives in mail_db.emails (sibling ops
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

    # -- Mail templates (template-send-from-user) --------------------------
    # CRUD for mail_db.email_templates + server-side preview. NOTE on
    # declaration order: this block MUST precede the GET
    # /api/admin/mail/{email_id} detail route below — Starlette matches
    # routes in declaration order, and that wildcard would otherwise
    # swallow GET /api/admin/mail/templates as email_id="templates" and
    # answer 404 from the detail handler. The {template_id} routes here
    # have an extra path segment, so they never collide with {email_id}.

    @app.get("/api/admin/mail/templates")
    def list_mail_templates():
        """Summary rows, newest-first by updated_at (no body_template —
        the detail route carries it). sent_count counts EVERY email row
        attributed to the template (sent AND failed)."""
        return {
            "templates": [
                _template_list_payload(row) for row in list_templates(_engine())
            ]
        }

    @app.post("/api/admin/mail/templates")
    def create_mail_template(body: MailTemplateBody):
        """Create a template; answers the FULL row (200, contract shape) —
        including the parsed ``variables`` and a 0 ``sent_count``."""
        name, subject, text_body = _validated_template_fields(body)
        engine = _engine()
        template_id = str(uuid.uuid4())
        insert_template(
            engine,
            template_id=template_id,
            name=name,
            subject_template=subject,
            body_template=text_body,
        )
        return _template_full_payload(get_template(engine, template_id))

    @app.post("/api/admin/mail/templates/preview")
    def preview_mail_template(body: MailTemplatePreviewBody):
        """Render a STORED template server-side against the given context.

        No row is written — this is the dashboard's "what will the user
        see" check before sending. Placeholders missing from the context
        stay as-is in the output (fail-visible: typos show up). Unknown
        template -> 404."""
        engine = _engine()
        template = get_template(engine, (body.template_id or "").strip())
        if template is None:
            raise HTTPException(status_code=404, detail="template not found")
        subject, text_body = templates_mod.render(
            template["subject_template"], template["body_template"], body.context or {}
        )
        return {"subject": subject, "body": text_body}

    @app.get("/api/admin/mail/templates/{template_id}")
    def get_mail_template(template_id: str):
        """Full row (bodies + variables + sent_count); 404 unknown id."""
        row = get_template(_engine(), template_id)
        if row is None:
            raise HTTPException(status_code=404, detail="not found")
        return _template_full_payload(row)

    @app.put("/api/admin/mail/templates/{template_id}")
    def update_mail_template(template_id: str, body: MailTemplateBody):
        """Replace name/subject/body (PUT semantics — all three validated
        like create); updated_at is stamped by the database clock.
        Returns the updated full row; 404 unknown id. Sent-history rows
        are NOT rewritten (their denormalized template_name stays)."""
        name, subject, text_body = _validated_template_fields(body)
        engine = _engine()
        if not update_template(
            engine,
            template_id=template_id,
            name=name,
            subject_template=subject,
            body_template=text_body,
        ):
            raise HTTPException(status_code=404, detail="not found")
        return _template_full_payload(get_template(engine, template_id))

    @app.delete("/api/admin/mail/templates/{template_id}")
    def delete_mail_template(template_id: str):
        """Delete the template DEFINITION only. Sent-history rows keep
        their denormalized template_name/template_id — history must not
        change retroactively (documented contract). 404 unknown id."""
        if not delete_template(_engine(), template_id):
            raise HTTPException(status_code=404, detail="not found")
        return {"status": "deleted"}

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
        """Send one outbound mail as DIRECT SMTP submission.

        503 when SMTP_HOST is not configured (dev without SMTP — never
        reachable in prod, where the compose ``${:?}`` guard requires
        it). The send is synchronous with the mailer's 15s timeout: on
        success the row is stored with status='sent' plus a random UUID
        as provider_message_id (SMTP exposes no provider id); on
        ``SMTPException``/timeout/connection error the row is stored
        with status='failed' + error detail and the route answers 502
        ``{"detail": "send failed"}`` — the failed row is the audit
        trail, the mail did NOT go out. The MIME message (text, or
        multipart/alternative with html) is built and submitted by the
        service-local mailer (mailer.py, the auth-service pattern).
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
        if not _smtp_host():
            raise HTTPException(status_code=503, detail="mail sending not configured")

        email_id = str(uuid.uuid4())
        # SMTP exposes no provider id — a fresh UUID fills the UNIQUE
        # provider_message_id column instead.
        provider_message_id = str(uuid.uuid4())
        engine = _engine()
        try:
            mailer_mod.get_mailer().send(to_addr, subject, text_body, html=body.html)
        except (smtplib.SMTPException, OSError) as exc:
            insert_outbound_email(
                engine,
                email_id=email_id,
                from_addr=_mail_from_addr(),
                to_addr=to_addr,
                subject=subject,
                text_body=text_body,
                html_body=body.html,
                status="failed",
                error=f"{exc.__class__.__name__}: {exc}"[:MAIL_ERROR_DETAIL_MAX_CHARS],
                provider_message_id=None,
            )
            raise HTTPException(status_code=502, detail="send failed")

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
