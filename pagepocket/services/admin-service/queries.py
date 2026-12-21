"""Admin aggregation queries + serialization for the admin API.

admin-service owns NO tables: every statement here uses fully qualified
schema names (``auth_db.*`` / ``archive_db.*`` / ``mail_db.*``) against
the shared MySQL server, so one connection bound to ``auth_db`` (only
because pymysql needs a default schema in the URL) may reach all three
schemas. The ``pagepocket_admin`` MySQL user carries SELECT grants on
exactly six tables — ``auth_db.users``, ``archive_db.pages``,
``archive_db.user_quotas``, ``mail_db.emails``, ``mail_db.email_templates``
and ``archive_db.quota_reservations`` (the in-flight ingest ledger,
fix-quota-meter-drift D3, read for pending-reservation visibility) — plus
tightly scoped write surfaces —
SELECT/INSERT/UPDATE on ``auth_db.migration_tokens`` (one-time Google
migration links, google-only-auth), on ``auth_db.pro_grant_tokens``
(one-time free-Pro-month gift links, pro-admin) and SELECT/INSERT/UPDATE
on ``mail_db.emails`` (the admin mail inbox, admin-mail-inbox). Anything
else fails at the database, not in code.

The write helpers below serve POST /api/admin/users/{id}/migration-link
and the free-Pro-month gift links (pro-admin): for BOTH token tables,
``invalidate_pending_{migration,pro_grant}_tokens`` enforces the
single-active-token policy (older unclaimed links die by expiry, NOT by
used_at — redemption is the only thing that may stamp used_at), and
``insert_{migration,pro_grant}_token`` stores ONLY the sha256 hexdigest of
the raw link token (the raw value lives in the admin-issued URL, never in
the DB).

SQL aggregation rules (admin dashboard contract):
- ``total_downloads`` = COUNT(archive_db.pages rows for the user)
- ``last_download_at`` = MAX(pages.archived_at), NULL when the user has none
- ``stored_bytes``    = COALESCE(SUM(pages.size_bytes), 0)
- ``total_bytes``     = COALESCE(user_quotas.total_bytes, 0)
- ``pending_reservations``       = COUNT(archive_db.quota_reservations rows
  for the user) — the in-flight ingest ledger (fix-quota-meter-drift D3)
- ``pending_reservation_bytes``  = COALESCE(SUM(quota_reservations.bytes), 0)
Both land as scalar subqueries, NOT as a third LEFT JOIN: joining a second
one-to-many table would fan out the pages rows and inflate
total_downloads/stored_bytes. Every aggregate query is a single statement
with LEFT JOINs; GROUP BY lists every non-aggregated selected column
explicitly so the queries stay legal under MySQL's ONLY_FULL_GROUP_BY
without relying on functional-dependency inference.

Datetimes are serialized as UTC ISO-8601 with a ``Z`` suffix. DB values are
naive UTC, but drivers differ (pymysql can hand back aware datetimes, the
sqlite test driver hands back strings) — ``utc_iso`` handles the mixed
naive/aware/str situation defensively and NEVER raises into a route.
"""

import html
import json
import logging
import os
import re
import sys
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
from db import get_engine

logger = logging.getLogger(__name__)

BYTES_PER_MB = 1048576

_ADMIN_ORDER_TIEBREAK = "u.id ASC"  # deterministic order when created_at ties

_USERS_OVERVIEW_SQL = text(
    f"""
    SELECT
        u.id,
        u.email,
        u.name,
        u.plan,
        u.is_verified,
        u.created_at,
        u.last_login_at,
        u.created_via,
        (u.password_hash IS NOT NULL AND u.google_sub IS NULL) AS needs_migration,
        COUNT(p.id)                AS total_downloads,
        MAX(p.archived_at)         AS last_download_at,
        COALESCE(SUM(p.size_bytes), 0) AS stored_bytes,
        COALESCE(q.total_bytes, 0)     AS total_bytes,
        (SELECT COUNT(*) FROM archive_db.quota_reservations r
          WHERE r.user_id = u.id)                    AS pending_reservations,
        (SELECT COALESCE(SUM(r.bytes), 0) FROM archive_db.quota_reservations r
          WHERE r.user_id = u.id)                    AS pending_reservation_bytes
    FROM auth_db.users u
    LEFT JOIN archive_db.pages p ON p.user_id = u.id
    LEFT JOIN archive_db.user_quotas q ON q.user_id = u.id
    GROUP BY
        u.id, u.email, u.name, u.plan, u.is_verified, u.created_at,
        u.last_login_at, u.created_via,
        (u.password_hash IS NOT NULL AND u.google_sub IS NULL), q.total_bytes
    ORDER BY u.created_at ASC, {_ADMIN_ORDER_TIEBREAK}
    """
)

_USER_DETAIL_SQL = text(
    """
    SELECT
        u.id,
        u.email,
        u.name,
        u.plan,
        u.plan_expires_at,
        u.is_verified,
        u.created_at,
        u.last_login_at,
        u.token_version,
        (u.password_hash IS NOT NULL) AS has_password,
        (u.google_sub IS NOT NULL)    AS has_google,
        (u.password_hash IS NOT NULL AND u.google_sub IS NULL) AS needs_migration,
        u.created_via,
        q.pages_this_month            AS pages_this_month,
        q.quota_reset_at              AS quota_reset_at,
        COALESCE(q.total_bytes, 0)     AS total_bytes,
        COUNT(p.id)                    AS total_downloads,
        MAX(p.archived_at)             AS last_download_at,
        COALESCE(SUM(p.size_bytes), 0) AS stored_bytes,
        (SELECT COUNT(*) FROM archive_db.quota_reservations r
          WHERE r.user_id = u.id)      AS pending_reservations,
        (SELECT COALESCE(SUM(r.bytes), 0) FROM archive_db.quota_reservations r
          WHERE r.user_id = u.id)      AS pending_reservation_bytes
    FROM auth_db.users u
    LEFT JOIN archive_db.pages p ON p.user_id = u.id
    LEFT JOIN archive_db.user_quotas q ON q.user_id = u.id
    WHERE u.id = :user_id
    GROUP BY
        u.id, u.email, u.name, u.plan, u.plan_expires_at, u.is_verified,
        u.created_at,
        u.last_login_at, u.token_version,
        (u.password_hash IS NOT NULL), (u.google_sub IS NOT NULL),
        (u.password_hash IS NOT NULL AND u.google_sub IS NULL),
        u.created_via,
        q.pages_this_month, q.quota_reset_at, q.total_bytes
    """
)

_USER_EXISTS_SQL = text("SELECT u.id FROM auth_db.users u WHERE u.id = :user_id")

_USER_EMAIL_SQL = text("SELECT u.email FROM auth_db.users u WHERE u.id = :user_id")

# Single-active-token policy: an admin-issued regeneration kills every still
# unclaimed link for the user by expiring it NOW. used_at is deliberately NOT
# touched — redemption is the only writer of used_at (auth-service claim).
# UTC_TIMESTAMP() (not NOW()) keeps the statement independent of the session
# time zone — every stored datetime in this codebase is naive UTC.
_INVALIDATE_PENDING_MIGRATION_TOKENS_SQL = text(
    """
    UPDATE auth_db.migration_tokens
    SET expires_at = UTC_TIMESTAMP()
    WHERE user_id = :user_id AND used_at IS NULL
    """
)

# Only the sha256 hexdigest of the raw link token is stored (64 hex chars);
# the raw value exists solely in the admin-issued URL.
_INSERT_MIGRATION_TOKEN_SQL = text(
    """
    INSERT INTO auth_db.migration_tokens
        (id, user_id, token_hash, expires_at, used_at, created_at)
    VALUES
        (:token_id, :user_id, :token_hash, :expires_at, NULL, :created_at)
    """
)

# Free-Pro-month gift links (pro-admin): the SAME single-active-token policy
# and storage conventions as the migration pair above, on auth_db.
# pro_grant_tokens — used_at stays redemption-only (the auth-service claim).
_INVALIDATE_PENDING_PRO_GRANT_TOKENS_SQL = text(
    """
    UPDATE auth_db.pro_grant_tokens
    SET expires_at = UTC_TIMESTAMP()
    WHERE user_id = :user_id AND used_at IS NULL
    """
)

_INSERT_PRO_GRANT_TOKEN_SQL = text(
    """
    INSERT INTO auth_db.pro_grant_tokens
        (id, user_id, token_hash, expires_at, used_at, created_at)
    VALUES
        (:token_id, :user_id, :token_hash, :expires_at, NULL, :created_at)
    """
)

_USER_PAGES_SQL = text(
    """
    SELECT
        p.id,
        p.url,
        p.title,
        p.size_bytes,
        p.search_indexed,
        p.archived_at,
        p.extension_job_id
    FROM archive_db.pages p
    WHERE p.user_id = :user_id
    ORDER BY p.archived_at DESC, p.id DESC
    """
)


def utc_iso(value) -> str | None:
    """Serialize a DB datetime as UTC ISO-8601 with a ``Z`` suffix.

    - None -> None (nullable columns stay nullable in the API contract)
    - naive datetime -> treated as already-UTC (the storage convention),
      suffixed with Z
    - aware datetime -> converted to UTC, tzinfo dropped, suffixed with Z
      (drivers may hand back aware values; never assume the offset)
    - str (what the sqlite test driver returns for DATETIME columns) ->
      parsed, then handled like a datetime; unparseable values log a
      warning and serialize as None instead of 500ing the whole endpoint.
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            # Python 3.12 fromisoformat parses the Z suffix and +hh:mm
            # offsets natively (FURB162: the manual Z swap is redundant).
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            logger.warning("admin: unparseable datetime value %r — serializing as null", value)
            return None
    if not isinstance(value, datetime):
        logger.warning(
            "admin: unexpected datetime type %s — serializing as null",
            value.__class__.__name__,
        )
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return value.isoformat() + "Z"


def _mb(num_bytes) -> float:
    """bytes -> MB rounded to 2 decimals (the contract's total_mb/stored_mb)."""
    return round(int(num_bytes or 0) / BYTES_PER_MB, 2)


def _row_dict(row) -> dict:
    """sqlalchemy Row -> plain dict (works for text() queries on 1.4/2.x)."""
    return dict(row._mapping)


def fetch_users_overview(engine) -> list[dict]:
    """Every user with its aggregate page/quota stats — one query.

    Order: created_at ASC (contract default), id ASC as a deterministic
    tiebreak for equal timestamps.
    """
    with engine.connect() as conn:
        rows = conn.execute(_USERS_OVERVIEW_SQL).all()
    return [
        {
            "id": r["id"],
            "email": r["email"],
            "name": r["name"],
            "plan": r["plan"],
            "is_verified": bool(r["is_verified"]),
            "created_at": utc_iso(r["created_at"]),
            "last_login_at": utc_iso(r["last_login_at"]),
            "created_via": r["created_via"],
            "needs_migration": bool(r["needs_migration"]),
            "last_download_at": utc_iso(r["last_download_at"]),
            "total_downloads": int(r["total_downloads"] or 0),
            "total_bytes": int(r["total_bytes"] or 0),
            "total_mb": _mb(r["total_bytes"]),
            "stored_bytes": int(r["stored_bytes"] or 0),
            "stored_mb": _mb(r["stored_bytes"]),
            # Pending reservation ledger (fix-quota-meter-drift 4.5): how much
            # of "meter > stored" is in-flight ingests rather than leaks.
            "pending_reservations": int(r["pending_reservations"] or 0),
            "pending_reservation_bytes": int(r["pending_reservation_bytes"] or 0),
        }
        for r in (_row_dict(row) for row in rows)
    ]


def fetch_user_detail(engine, user_id: str) -> dict | None:
    """`{"user": ..., "stats": ...}` for one user, or None when unknown."""
    with engine.connect() as conn:
        row = conn.execute(_USER_DETAIL_SQL, {"user_id": user_id}).first()
    if row is None:
        return None
    r = _row_dict(row)
    return {
        "user": {
            "id": r["id"],
            "email": r["email"],
            "name": r["name"],
            "plan": r["plan"],
            # Free-Pro-month gift links set this (NULL = no active Pro
            # window); the dashboard renders a "Pro until" row from it.
            "plan_expires_at": utc_iso(r["plan_expires_at"]),
            "is_verified": bool(r["is_verified"]),
            "created_at": utc_iso(r["created_at"]),
            "last_login_at": utc_iso(r["last_login_at"]),
            "token_version": int(r["token_version"] or 1),
            "has_password": bool(r["has_password"]),
            "has_google": bool(r["has_google"]),
            # Password-only account (password_hash set, no google_sub):
            # eligible for a one-time Google migration link.
            "needs_migration": bool(r["needs_migration"]),
            # Sign-up origin: "password" | "google" | None (legacy/unknown).
            "created_via": r["created_via"],
        },
        "stats": {
            "total_downloads": int(r["total_downloads"] or 0),
            "last_download_at": utc_iso(r["last_download_at"]),
            "total_bytes": int(r["total_bytes"] or 0),
            "total_mb": _mb(r["total_bytes"]),
            "stored_bytes": int(r["stored_bytes"] or 0),
            "stored_mb": _mb(r["stored_bytes"]),
            "pages_this_month": (
                int(r["pages_this_month"]) if r["pages_this_month"] is not None else None
            ),
            "quota_reset_at": utc_iso(r["quota_reset_at"]),
            # Pending reservation ledger (fix-quota-meter-drift 4.5).
            "pending_reservations": int(r["pending_reservations"] or 0),
            "pending_reservation_bytes": int(r["pending_reservation_bytes"] or 0),
        },
    }


def user_exists(engine, user_id: str) -> bool:
    """Whether ``user_id`` names a real account (pages endpoint 404 gate)."""
    with engine.connect() as conn:
        return conn.execute(_USER_EXISTS_SQL, {"user_id": user_id}).first() is not None


def user_email(engine, user_id: str) -> str | None:
    """The account's current email (migration-link response confirmation)."""
    with engine.connect() as conn:
        row = conn.execute(_USER_EMAIL_SQL, {"user_id": user_id}).first()
    return None if row is None else row[0]


def invalidate_pending_migration_tokens(engine, user_id: str) -> None:
    """Expire every still-unclaimed migration link for ``user_id`` (NOW).

    Single-active-token policy: regenerating a link kills the previous one.
    Commits on its own connection — see insert_migration_token for the
    ordering contract with the insert below.
    """
    with engine.begin() as conn:
        conn.execute(_INVALIDATE_PENDING_MIGRATION_TOKENS_SQL, {"user_id": user_id})


def insert_migration_token(
    engine,
    user_id: str,
    token_hash: str,
    expires_at: datetime,
    token_id: str,
) -> None:
    """Store one migration link (sha256 hexdigest only — never the raw token).

    ``expires_at`` may be aware (UTC expected); it is normalized to naive
    UTC per the storage convention before hitting the DATETIME column.
    Callers run invalidate_pending_migration_tokens FIRST so a crash between
    the two statements leaves at most "no active token" — never two active
    ones (each helper commits its own transaction).
    """
    with engine.begin() as conn:
        conn.execute(
            _INSERT_MIGRATION_TOKEN_SQL,
            {
                "token_id": token_id,
                "user_id": user_id,
                "token_hash": token_hash,
                "expires_at": expires_at.astimezone(UTC).replace(tzinfo=None)
                if expires_at.tzinfo is not None
                else expires_at,
                "created_at": datetime.now(UTC).replace(tzinfo=None),
            },
        )


def invalidate_pending_pro_grant_tokens(engine, user_id: str) -> None:
    """Expire every still-unclaimed Pro gift link for ``user_id`` (NOW).

    The migration-token policy verbatim, on auth_db.pro_grant_tokens:
    regenerating a link kills the previous one (expiry, never used_at —
    redemption is the only writer). Commits on its own connection — see
    insert_pro_grant_token for the ordering contract.
    """
    with engine.begin() as conn:
        conn.execute(_INVALIDATE_PENDING_PRO_GRANT_TOKENS_SQL, {"user_id": user_id})


def insert_pro_grant_token(
    engine,
    user_id: str,
    token_hash: str,
    expires_at: datetime,
    token_id: str,
) -> None:
    """Store one Pro gift link (sha256 hexdigest only — never the raw token).

    insert_migration_token verbatim, on auth_db.pro_grant_tokens (same
    naive-UTC normalization). Callers run
    invalidate_pending_pro_grant_tokens FIRST so a crash between the two
    statements leaves at most "no active token" — never two active ones.
    """
    with engine.begin() as conn:
        conn.execute(
            _INSERT_PRO_GRANT_TOKEN_SQL,
            {
                "token_id": token_id,
                "user_id": user_id,
                "token_hash": token_hash,
                "expires_at": expires_at.astimezone(UTC).replace(tzinfo=None)
                if expires_at.tzinfo is not None
                else expires_at,
                "created_at": datetime.now(UTC).replace(tzinfo=None),
            },
        )


def fetch_user_pages(engine, user_id: str) -> list[dict]:
    """A user's archived pages, newest first (archived_at DESC, id DESC as a
    deterministic tiebreak for identical timestamps)."""
    with engine.connect() as conn:
        rows = conn.execute(_USER_PAGES_SQL, {"user_id": user_id}).all()
    return [
        {
            "id": r["id"],
            "url": r["url"],
            "title": r["title"],
            "size_bytes": int(r["size_bytes"] or 0),
            "size_mb": _mb(r["size_bytes"]),
            "search_indexed": bool(r["search_indexed"]),
            "archived_at": utc_iso(r["archived_at"]),
            "extension_job_id": r["extension_job_id"],
        }
        for r in (_row_dict(row) for row in rows)
    ]


def get_admin_engine(db_url: str | None = None):
    """Create the service's SQLAlchemy engine (shared/db.py convention).

    admin-service defines NO ORM models, so the metadata behind
    ``get_engine``'s optional create_all is empty and that call is a no-op
    even when AUTO_CREATE is armed in dev — the SELECT-only
    ``pagepocket_admin`` user could not create tables anyway.
    """
    return get_engine(db_url or os.environ["DB_URL"])


# ---------------------------------------------------------------------------
# Mail inbox (admin-mail-inbox — Cloudflare-native).
#
# All statements use the fully qualified ``mail_db.emails`` table through
# the EXISTING engine/connection (the URL's auth_db is only pymysql's
# default schema — the same one-connection-many-schemas trick the
# auth_db/archive_db queries use above). The table is provisioned by
# ops scripts (create-mail-db.sh); the ``pagepocket_admin`` MySQL user
# carries SELECT/INSERT/UPDATE on ``mail_db.*`` for exactly these
# statements — anything else fails at the database, not in code.
#
# Storage conventions (match the table contract):
# - ``attachments`` is a MySQL JSON column; the query layer serializes
#   with json.dumps / parses with json.loads (pymysql hands the JSON
#   column back as a str) — no JSON_EXTRACT SQL, so the sqlite test
#   driver needs no shim beyond TEXT affinity.
# - datetimes are naive UTC (storage convention); ``read_at`` is written
#   by the database itself (UTC_TIMESTAMP(), same tz-independent function
#   the migration-token SQL uses).
# ---------------------------------------------------------------------------

_MAIL_LIST_MAX_LIMIT = 200
_MAIL_PREVIEW_MAX_CHARS = 200
_MAIL_ERROR_MAX_CHARS = 2000

_MAIL_EXISTS_BY_MESSAGE_ID_SQL = text(
    """
    SELECT id
    FROM mail_db.emails
    WHERE provider_message_id = :message_id
    LIMIT 1
    """
)

# direction/status/created_at are fixed literals in the VALUES row (only
# the caller-varying fields are bound); created_at is set by the service
# (not DEFAULT CURRENT_TIMESTAMP) so the API can echo exact values and
# pagination cursors stay reproducible.
_INSERT_INBOUND_EMAIL_SQL = text(
    """
    INSERT INTO mail_db.emails
        (id, direction, from_addr, to_addr, subject, text_body, html_body,
         attachments, status, error, provider_message_id, read_at, created_at)
    VALUES
        (:id, 'in', :from_addr, :to_addr, :subject, :text_body, :html_body,
         :attachments, 'received', NULL, :provider_message_id, NULL, :created_at)
    """
)

# The user_id/template_id/template_name triple is the template-send-from-user
# attribution (template-send-from-user): NULL for plain compose sends, set for
# template sends. template_name is DENORMALIZED on purpose — a deleted or
# renamed template must never rewrite sent-history rows.
_INSERT_OUTBOUND_EMAIL_SQL = text(
    """
    INSERT INTO mail_db.emails
        (id, direction, from_addr, to_addr, subject, text_body, html_body,
         attachments, status, error, provider_message_id, read_at, created_at,
         user_id, template_id, template_name)
    VALUES
        (:id, 'out', :from_addr, :to_addr, :subject, :text_body, :html_body,
         :attachments, :status, :error, :provider_message_id, NULL, :created_at,
         :user_id, :template_id, :template_name)
    """
)

_EMAIL_BY_ID_SQL = text(
    """
    SELECT id, direction, from_addr, to_addr, subject, text_body, html_body,
           attachments, status, error, provider_message_id, read_at, created_at,
           template_name
    FROM mail_db.emails
    WHERE id = :email_id
    """
)

# Inbound-only read marking: outbound rows have no unread state (their
# read_at stays NULL forever). UTC_TIMESTAMP() (not NOW()) keeps the
# statement independent of the session time zone.
_MARK_INBOUND_READ_SQL = text(
    """
    UPDATE mail_db.emails
    SET read_at = UTC_TIMESTAMP()
    WHERE id = :email_id AND direction = 'in' AND read_at IS NULL
    """
)

# unread_count deliberately ignores the before/limit pagination cursor —
# it answers "how many unread inbound mails match this address filter",
# not "how many unread are on this page".
_MAIL_UNREAD_COUNT_SQL_PREFIX = (
    """
    SELECT COUNT(*) AS n
    FROM mail_db.emails
    WHERE direction = 'in' AND read_at IS NULL
    """
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _parse_iso_naive_utc(value: str) -> datetime:
    """ISO datetime string -> naive UTC datetime (the storage convention).

    Accepts the ``Z`` suffix and numeric offsets; aware values are
    converted to UTC and stripped. Raises ValueError on garbage (routes
    translate that into a 400).
    """
    parsed = datetime.fromisoformat(value.strip())  # 3.12 parses the Z suffix natively
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _naive_utcnow_iso() -> str:
    """Now as a naive-UTC datetime for bound parameters (storage convention)."""
    return datetime.now(UTC).replace(tzinfo=None)


def _mail_address_clause(address: str | None) -> tuple[str, dict]:
    """Counterparty filter fragment (either side may carry the address).

    LOWER() on both sides keeps the filter deterministic across drivers
    (MySQL's default collation is case-insensitive anyway; sqlite is not,
    so lowercasing is what makes the test driver behave like prod).
    """
    normalized = (address or "").strip().lower()
    if not normalized:
        return "", {}
    return (
        " AND (LOWER(from_addr) = :address OR LOWER(to_addr) = :address)",
        {"address": normalized},
    )


def _parse_attachments_json(raw) -> list | None:
    """Stored attachments value -> JSON list (or None).

    Both drivers hand the JSON column back as a str (MySQL JSON via
    pymysql, sqlite TEXT in tests); NULL stays None.
    """
    if raw is None:
        return None
    if isinstance(raw, (list, dict)):
        return raw  # defensive: a driver that already parsed JSON
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("admin-mail: unparseable attachments value — returning null")
        return None


def _mail_preview(text_body, html_body) -> str | None:
    """≤200-char plain-text preview: text_body first, tags stripped from
    html_body as fallback, entities unescaped, whitespace collapsed."""
    source = text_body
    if not source and html_body:
        source = html.unescape(_HTML_TAG_RE.sub(" ", html_body))
    if not source:
        return None
    return _WS_RE.sub(" ", str(source)).strip()[:_MAIL_PREVIEW_MAX_CHARS]


def _mail_list_row(r: dict) -> dict:
    """One inbox-list entry (contract shape — never the raw bodies)."""
    return {
        "id": r["id"],
        "direction": r["direction"],
        "counterparty": r["from_addr"] if r["direction"] == "in" else r["to_addr"],
        "subject": r["subject"],
        "preview": _mail_preview(r["text_body"], r["html_body"]),
        "read_at": utc_iso(r["read_at"]),
        "created_at": utc_iso(r["created_at"]),
    }


def _mail_full_row(r: dict) -> dict:
    """One full email record (detail route — bodies + delivery metadata).
    ``template_name`` is the DENORMALIZED send attribution (same shape the
    per-user history exposes) so the dashboard's detail "Template:" meta
    line survives template deletion/renames."""
    return {
        "id": r["id"],
        "direction": r["direction"],
        "from_addr": r["from_addr"],
        "to_addr": r["to_addr"],
        "subject": r["subject"],
        "text_body": r["text_body"],
        "html_body": r["html_body"],
        "attachments": _parse_attachments_json(r["attachments"]),
        "status": r["status"],
        "error": r["error"],
        "provider_message_id": r["provider_message_id"],
        "read_at": utc_iso(r["read_at"]),
        "created_at": utc_iso(r["created_at"]),
        "template_name": r["template_name"],
    }


def mail_message_id_exists(engine, message_id: str) -> bool:
    """Whether a row with this provider message id is already stored
    (ingest dedupe pre-check; the UNIQUE key is the race-proof backstop)."""
    with engine.connect() as conn:
        return conn.execute(
            _MAIL_EXISTS_BY_MESSAGE_ID_SQL, {"message_id": message_id}
        ).first() is not None


def insert_inbound_email(
    engine,
    *,
    email_id: str,
    from_addr: str,
    to_addr: str,
    subject: str | None,
    text_body: str | None,
    html_body: str | None,
    attachments_json: str | None,
    provider_message_id: str | None,
) -> bool:
    """Store one inbound mail (direction='in', status='received').

    Returns False when the INSERT hit the ``uq_provider_message_id``
    unique key — a concurrent delivery of the same message won the race;
    callers answer "duplicate" instead of surfacing an error.
    """
    params = {
        "id": email_id,
        "from_addr": from_addr,
        "to_addr": to_addr,
        "subject": subject,
        "text_body": text_body,
        "html_body": html_body,
        "attachments": attachments_json,
        "provider_message_id": provider_message_id,
        "created_at": _naive_utcnow_iso(),
    }
    try:
        with engine.begin() as conn:
            conn.execute(_INSERT_INBOUND_EMAIL_SQL, params)
        return True
    except IntegrityError:
        logger.info(
            "admin-mail: concurrent delivery of message_id %s — duplicate", provider_message_id
        )
        return False


def insert_outbound_email(
    engine,
    *,
    email_id: str,
    from_addr: str,
    to_addr: str,
    subject: str,
    text_body: str,
    html_body: str | None,
    status: str,
    error: str | None,
    provider_message_id: str | None,
    user_id: str | None = None,
    template_id: str | None = None,
    template_name: str | None = None,
) -> None:
    """Record one outbound attempt ('sent' or 'failed' + error detail).

    The outbound row is written AFTER the worker call resolves so the
    table always reflects the delivery outcome (a crash before the call
    means no row — the send never happened from the table's view).
    The ``user_id``/``template_id``/``template_name`` attribution is
    set only by the template-send route (NULL for plain compose sends).
    """
    params = {
        "id": email_id,
        "from_addr": from_addr,
        "to_addr": to_addr,
        "subject": subject,
        "text_body": text_body,
        "html_body": html_body,
        "attachments": None,
        "status": status,
        "error": (error or "")[:_MAIL_ERROR_MAX_CHARS] or None,
        "provider_message_id": provider_message_id,
        "created_at": _naive_utcnow_iso(),
        "user_id": user_id,
        "template_id": template_id,
        "template_name": template_name,
    }
    with engine.begin() as conn:
        conn.execute(_INSERT_OUTBOUND_EMAIL_SQL, params)


def list_emails(
    engine,
    *,
    address: str | None = None,
    before: datetime | None = None,
    before_id: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Inbox list, newest first (created_at DESC, id DESC tiebreak).

    Keyset pagination: ``before`` is a naive-UTC datetime cursor — only
    rows strictly older are returned; pass ``before_id`` too so rows that
    share the cursor's second (DATETIME has second granularity) don't
    straddle pages. ``limit`` is clamped to [1, 200].
    """
    clauses: list[str] = []
    params: dict = {}
    address_clause, address_params = _mail_address_clause(address)
    if address_clause:
        clauses.append("(LOWER(from_addr) = :address OR LOWER(to_addr) = :address)")
        params.update(address_params)
    if before is not None:
        if before_id:
            clauses.append(
                "(created_at < :before OR (created_at = :before AND id < :before_id))"
            )
            params["before_id"] = before_id
        else:
            clauses.append("created_at < :before")
        # Second precision — the DATETIME granularity the table stores
        # (MySQL DATETIME(0)); a finer cursor could never equal a stored
        # value, breaking the before_id tiebreak.
        params["before"] = before.strftime("%Y-%m-%d %H:%M:%S")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    stmt = text(
        f"""
        SELECT id, direction, from_addr, to_addr, subject, text_body, html_body,
               read_at, created_at
        FROM mail_db.emails{where}
        ORDER BY created_at DESC, id DESC
        LIMIT :limit
        """
    )
    params["limit"] = max(1, min(int(limit), _MAIL_LIST_MAX_LIMIT))
    with engine.connect() as conn:
        rows = conn.execute(stmt, params).all()
    return [_mail_list_row(_row_dict(row)) for row in rows]


def mail_unread_count(engine, *, address: str | None = None) -> int:
    """Unread INBOUND mails (read_at IS NULL), honoring the address filter
    only — pagination cursor/limit deliberately ignored (see above)."""
    clause, params = _mail_address_clause(address)
    with engine.connect() as conn:
        row = conn.execute(text(_MAIL_UNREAD_COUNT_SQL_PREFIX + clause), params).first()
    return int((row or (0,))[0] or 0)


def get_email(engine, email_id: str) -> dict | None:
    """Full row for one email (detail route), or None when unknown."""
    with engine.connect() as conn:
        row = conn.execute(_EMAIL_BY_ID_SQL, {"email_id": email_id}).first()
    return None if row is None else _mail_full_row(_row_dict(row))


def mark_inbound_read(engine, email_id: str) -> bool:
    """Set read_at = UTC_TIMESTAMP() on an unread inbound mail.

    Returns whether a row was stamped (unknown id / already read /
    outbound row all leave the table untouched).
    """
    with engine.begin() as conn:
        result = conn.execute(_MARK_INBOUND_READ_SQL, {"email_id": email_id})
    return bool(result.rowcount)


def mail_list_max_limit() -> int:
    """The list route's hard limit cap (route documents the same number)."""
    return _MAIL_LIST_MAX_LIMIT


# ---------------------------------------------------------------------------
# Mail templates + per-user mail history (template-send-from-user).
#
# Two additions to the mail stack, both through the SAME engine/connection
# and the pagepocket_admin grants (SELECT/INSERT/UPDATE/DELETE on
# mail_db.email_templates, which the ops provisioning grants alongside the
# existing mail_db.emails writes):
#
# - ``mail_db.email_templates`` — reusable subject/body templates with
#   ``{{placeholder}}`` syntax (the substitution engine lives in the
#   service-local templates.py; SQL never renders anything).
# - ``mail_db.emails`` gains attribution columns (user_id / template_id /
#   template_name) plus the per-user mail-history listing below.
#
# ``sent_count`` is a correlated subquery rather than a JOIN + GROUP BY:
# it counts EVERY email row with the template_id — sent AND failed (the
# contract's "COUNT emails WHERE template_id = id") — and keeps the
# statement free of ONLY_FULL_GROUP_BY column lists.
#
# ``updated_at`` is written explicitly with UTC_TIMESTAMP() on every
# UPDATE. MySQL provisions the column with ON UPDATE CURRENT_TIMESTAMP as
# a backstop, but writing it here keeps the value identical on both
# drivers (the sqlite test mirror cannot parse the MySQL-only clause).
# ---------------------------------------------------------------------------

# One SELECT shape per API shape; both share the sent_count subquery and
# the newest-first order (updated_at DESC, id DESC as the deterministic
# tiebreak — the same convention the inbox listing uses on created_at).
# The LIST select carries body_template too (the routes layer parses
# ``variables`` from subject+body for BOTH shapes) but the list payload
# omits the body — small rows for the dashboard's table view.
_TEMPLATE_LIST_SQL = text(
    """
    SELECT t.id, t.name, t.subject_template, t.body_template, t.created_at, t.updated_at,
           (SELECT COUNT(*) FROM mail_db.emails e WHERE e.template_id = t.id)
               AS sent_count
    FROM mail_db.email_templates t
    ORDER BY t.updated_at DESC, t.id DESC
    """
)

_TEMPLATE_BY_ID_SQL = text(
    """
    SELECT t.id, t.name, t.subject_template, t.body_template, t.created_at,
           t.updated_at,
           (SELECT COUNT(*) FROM mail_db.emails e WHERE e.template_id = t.id)
               AS sent_count
    FROM mail_db.email_templates t
    WHERE t.id = :template_id
    """
)

_INSERT_TEMPLATE_SQL = text(
    """
    INSERT INTO mail_db.email_templates
        (id, name, subject_template, body_template, created_at, updated_at)
    VALUES
        (:template_id, :name, :subject_template, :body_template,
         :created_at, :created_at)
    """
)

_UPDATE_TEMPLATE_SQL = text(
    """
    UPDATE mail_db.email_templates
    SET name = :name,
        subject_template = :subject_template,
        body_template = :body_template,
        updated_at = UTC_TIMESTAMP()
    WHERE id = :template_id
    """
)

_DELETE_TEMPLATE_SQL = text(
    """
    DELETE FROM mail_db.email_templates
    WHERE id = :template_id
    """
)

# Per-user mail history (GET /api/admin/users/{id}/emails): rows carried
# by the user_id attribution OR legacy compose sends that merely share the
# address (user_id IS NULL AND to_addr = the user's email). LOWER() on the
# address comparison is the _mail_address_clause convention — MySQL's
# default collation is case-insensitive anyway; LOWER() is what makes the
# sqlite test driver behave identically.
_USER_MAIL_TARGET_SQL = text(
    "SELECT u.id, u.email, u.name FROM auth_db.users u WHERE u.id = :user_id"
)

_USER_EMAILS_SQL = text(
    """
    SELECT id, direction, to_addr, subject, status, template_name,
           read_at, created_at
    FROM mail_db.emails
    WHERE user_id = :user_id OR (user_id IS NULL AND LOWER(to_addr) = :email)
    ORDER BY created_at DESC, id DESC
    """
)


def user_mail_target(engine, user_id: str) -> dict | None:
    """``{id, email, name}`` for the send-template recipient, or None."""
    with engine.connect() as conn:
        row = conn.execute(_USER_MAIL_TARGET_SQL, {"user_id": user_id}).first()
    return None if row is None else _row_dict(row)


def list_user_emails(engine, *, user_id: str, email: str) -> list[dict]:
    """A user's mail history, newest first (created_at DESC, id DESC).

    Match contract: the user's attribution rows PLUS legacy manual sends
    that carry no user_id but went to the same address (so switching a
    user to templates still shows their old compose history)."""
    with engine.connect() as conn:
        rows = conn.execute(
            _USER_EMAILS_SQL, {"user_id": user_id, "email": email}
        ).all()
    return [
        {
            "id": r["id"],
            "direction": r["direction"],
            "to_addr": r["to_addr"],
            "subject": r["subject"],
            "status": r["status"],
            "template_name": r["template_name"],
            "read_at": utc_iso(r["read_at"]),
            "created_at": utc_iso(r["created_at"]),
        }
        for r in (_row_dict(row) for row in rows)
    ]


def _template_row(r: dict) -> dict:
    """One template row as the queries layer returns it (datetimes ISO-Z,
    sent_count int); the routes layer adds the parsed ``variables``."""
    return {
        "id": r["id"],
        "name": r["name"],
        "subject_template": r["subject_template"],
        **({"body_template": r["body_template"]} if "body_template" in r else {}),
        "sent_count": int(r["sent_count"] or 0),
        "created_at": utc_iso(r["created_at"]),
        "updated_at": utc_iso(r["updated_at"]),
    }


def insert_template(
    engine,
    *,
    template_id: str,
    name: str,
    subject_template: str,
    body_template: str,
) -> None:
    """Store one template. created_at/updated_at are written explicitly
    (the emails-rows convention: the API echoes exact stored values)."""
    now = _naive_utcnow_iso()
    with engine.begin() as conn:
        conn.execute(
            _INSERT_TEMPLATE_SQL,
            {
                "template_id": template_id,
                "name": name,
                "subject_template": subject_template,
                "body_template": body_template,
                "created_at": now,
            },
        )


def get_template(engine, template_id: str) -> dict | None:
    """Full row (with body_template + sent_count), or None when unknown."""
    with engine.connect() as conn:
        row = conn.execute(_TEMPLATE_BY_ID_SQL, {"template_id": template_id}).first()
    return None if row is None else _template_row(_row_dict(row))


def list_templates(engine) -> list[dict]:
    """Summary rows, newest-first by updated_at (no body_template — the
    list shape keeps the payloads small; detail carries the body)."""
    with engine.connect() as conn:
        rows = conn.execute(_TEMPLATE_LIST_SQL).all()
    return [_template_row(_row_dict(row)) for row in rows]


def update_template(
    engine,
    *,
    template_id: str,
    name: str,
    subject_template: str,
    body_template: str,
) -> bool:
    """Replace name/subject/body of one template (PUT semantics).

    Returns whether a row was updated (unknown id -> False). updated_at
    is stamped with the database's UTC_TIMESTAMP() (see section note)."""
    with engine.begin() as conn:
        result = conn.execute(
            _UPDATE_TEMPLATE_SQL,
            {
                "template_id": template_id,
                "name": name,
                "subject_template": subject_template,
                "body_template": body_template,
            },
        )
    return bool(result.rowcount)


def delete_template(engine, template_id: str) -> bool:
    """Remove the template definition only — sent-history rows KEEP their
    denormalized template_name and template_id (history must not change
    retroactively; those rows simply stop incrementing any sent_count).
    Returns whether a row was deleted (unknown id -> False)."""
    with engine.begin() as conn:
        result = conn.execute(_DELETE_TEMPLATE_SQL, {"template_id": template_id})
    return bool(result.rowcount)
