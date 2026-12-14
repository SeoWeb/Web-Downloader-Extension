"""Admin aggregation queries + serialization for the admin API.

admin-service owns NO tables: every statement here uses fully qualified
schema names (``auth_db.*`` / ``archive_db.*``) against the shared MySQL
server, so one connection bound to ``auth_db`` (only because pymysql needs
a default schema in the URL) may reach both schemas. The
``pagepocket_admin`` MySQL user carries SELECT grants on exactly four
tables plus ONE tightly scoped write surface — SELECT/INSERT/UPDATE on
``auth_db.migration_tokens`` (one-time Google migration links,
google-only-auth). Anything else fails at the database, not in code.

The write helpers below serve POST /api/admin/users/{id}/migration-link:
``invalidate_pending_migration_tokens`` enforces the single-active-token
policy (older unclaimed links die by expiry, NOT by used_at — redemption
is the only thing that may stamp used_at), and
``insert_migration_token`` stores ONLY the sha256 hexdigest of the raw
link token (the raw value lives in the admin-issued URL, never in the DB).

SQL aggregation rules (admin dashboard contract):
- ``total_downloads`` = COUNT(archive_db.pages rows for the user)
- ``last_download_at`` = MAX(pages.archived_at), NULL when the user has none
- ``stored_bytes``    = COALESCE(SUM(pages.size_bytes), 0)
- ``total_bytes``     = COALESCE(user_quotas.total_bytes, 0)
Every aggregate query is a single statement with LEFT JOINs; GROUP BY lists
every non-aggregated selected column explicitly so the queries stay legal
under MySQL's ONLY_FULL_GROUP_BY without relying on functional-dependency
inference.

Datetimes are serialized as UTC ISO-8601 with a ``Z`` suffix. DB values are
naive UTC, but drivers differ (pymysql can hand back aware datetimes, the
sqlite test driver hands back strings) — ``utc_iso`` handles the mixed
naive/aware/str situation defensively and NEVER raises into a route.
"""

import logging
import os
import sys
from datetime import UTC, datetime

from sqlalchemy import text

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
        COALESCE(q.total_bytes, 0)     AS total_bytes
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
        COALESCE(SUM(p.size_bytes), 0) AS stored_bytes
    FROM auth_db.users u
    LEFT JOIN archive_db.pages p ON p.user_id = u.id
    LEFT JOIN archive_db.user_quotas q ON q.user_id = u.id
    WHERE u.id = :user_id
    GROUP BY
        u.id, u.email, u.name, u.plan, u.is_verified, u.created_at,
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
