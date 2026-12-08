"""Atomic per-session quota accounting and the global disk-capacity guard.

Session quota (race fix): every upload route measures the session's stored
byte total and then writes. Without serialization two concurrent uploads
both observe the same "remaining budget" and together exceed it. The
uploads therefore take an exclusive row lock on the session
(``SELECT ... FOR UPDATE``) immediately before the authoritative
measurement and hold it until their commit.

InnoDB detail: under REPEATABLE READ a plain SELECT reads from the read
view created at the transaction's FIRST consistent read. A handler that
already read the session row would therefore keep measuring a stale
snapshot even after acquiring the lock, and miss bytes committed by the
previous lock holder. ``lock_session_for_quota`` ends the current
transaction first, so the locking read is the first statement of a fresh
transaction and the measurement that follows creates its read view only
after the lock is held. On SQLite (tests) ``FOR UPDATE`` is not rendered;
SQLite serializes writers anyway.

Disk guard: above ``disk_reject_uploads_threshold_pct`` new sessions and
uploads are refused with 507 instead of the cleanup pass evicting other
tenants' data to make room. Below it — from
``disk_soft_limit_new_sessions_pct`` — only NEW sessions are refused
(``storage_soft_limit``), so captures already in flight can finish.

Per-client stored-byte quota: a client may store at most
``max_storage_per_client_mb`` across its NON-expired sessions
(``SUM(sessions.total_size)``; expired sessions do not count). It is
checked at session creation and, together with the session's in-flight
measured total and the incoming payload size, at every resource/HTML
upload — before any byte is persisted.

Race-free admission: session creation locks the CLIENT row (same
commit-first discipline as the session lock) so the count-then-insert
sequence is atomic per client without serializing different clients.
"""

from __future__ import annotations

import logging
import time
from typing import NoReturn

import psutil
from fastapi import HTTPException, status
from sqlalchemy import case, func, select
from sqlalchemy import update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.client import Client
from app.models.session import Session, SessionStatus

logger = logging.getLogger(__name__)

# psutil.disk_usage is a cheap statvfs, but the guard runs on every upload —
# cache the reading briefly.
_DISK_CACHE_SECONDS = 5.0
_disk_cache: tuple[float, float] | None = None  # (monotonic ts, percent)


async def lock_session_for_quota(db: AsyncSession, session_id: str) -> None:
    """Serialize quota accounting for ``session_id`` until the next commit.

    Commits the current transaction (flushing any pending state such as an
    auth-touch timestamp) and then takes ``SELECT ... FOR UPDATE`` on the
    session row. See module docstring for why the commit is required.
    """
    await db.commit()
    await db.execute(
        select(Session.id).where(Session.id == session_id).with_for_update()
    )


def _disk_usage_pct() -> float:
    global _disk_cache
    now = time.monotonic()
    if _disk_cache is not None and now - _disk_cache[0] < _DISK_CACHE_SECONDS:
        return _disk_cache[1]
    pct = float(psutil.disk_usage(settings.storage_root).percent)
    _disk_cache = (now, pct)
    return pct


def reset_disk_cache() -> None:
    """Drop the cached disk reading (tests)."""
    global _disk_cache
    _disk_cache = None


def ensure_disk_capacity() -> None:
    """Raise 507 when the storage volume is above the reject threshold.

    ``disk_reject_uploads_threshold_pct <= 0`` disables the guard. A failed
    disk probe never blocks uploads (logged, fail-open).
    """
    threshold = settings.disk_reject_uploads_threshold_pct
    if not isinstance(threshold, (int, float)) or threshold <= 0:
        return
    try:
        pct = _disk_usage_pct()
    except Exception as exc:  # noqa: BLE001 - fail-open probe
        logger.warning("Disk usage probe failed (guard skipped): %s", exc)
        return
    if pct >= threshold:
        logger.warning(
            "Rejecting upload: storage at %.1f%% (reject threshold %s%%)",
            pct, threshold,
        )
        raise HTTPException(
            status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
            detail={
                "error": "insufficient_storage",
                "message": "Server storage is temporarily full. Please try again later.",
                "api_version": "v1",
            },
            headers={"Retry-After": "600"},
        )


# ---------------------------------------------------------------------------
# Per-client stored-byte quota (server-public-launch-hardening 2.1/2.2, D1)
# ---------------------------------------------------------------------------


def client_storage_quota_bytes(quota_mb) -> int:
    """Normalize ``max_storage_per_client_mb`` to bytes; ``0`` = disabled.

    A non-numeric setting (route tests patch module settings with a
    MagicMock) also disables the quota — the same convention
    :func:`ensure_disk_capacity` uses, so scripted unit tests keep their
    pre-quota ``db.execute`` call sequences unchanged.
    """
    if not isinstance(quota_mb, (int, float)) or quota_mb <= 0:
        return 0
    return int(quota_mb * 1024 * 1024)


async def get_client_usage_bytes(
    db: AsyncSession, client_id: str, *, exclude_session_id: str | None = None
) -> int:
    """SUM of ``sessions.total_size`` over the client's NON-expired sessions
    (the counter covers resources, HTML chunks, content texts and the final
    output — see :func:`add_session_bytes`).

    Expired sessions do not count (server-storage-quotas spec). Upload
    gates pass ``exclude_session_id`` for the session being written: that
    session's contribution is measured authoritatively under the session
    row lock instead (its ``total_size`` column can lag behind its live
    resource + chunk bytes), and keeping it in the SUM would double-count
    its stored resources.
    """
    stmt = (
        select(func.coalesce(func.sum(Session.total_size), 0))
        .where(Session.client_id == client_id)
        .where(Session.status != SessionStatus.EXPIRED)
    )
    if exclude_session_id is not None:
        stmt = stmt.where(Session.id != exclude_session_id)
    return int((await db.execute(stmt)).scalar() or 0)


async def add_session_bytes(db: AsyncSession, session_id: str, delta: int) -> None:
    """Atomically add ``delta`` (may be negative) to ``sessions.total_size``.

    ``total_size`` is the per-client quota counter: every persisted byte —
    resources, HTML chunks (net growth on replace), content.txt appends,
    per-page texts and the final ZIP / single-file output — is added here,
    so :func:`get_client_usage_bytes` sees the client's real footprint. A
    single Core UPDATE with a server-side expression (no ORM attribute
    write, deadlock-fix style); clamped at 0 so a drift can never go
    negative. Deleting/evicting the session row releases the bytes (the
    SUM runs over live non-expired rows only).
    """
    if not delta:
        return
    new_total = Session.total_size + int(delta)
    await db.execute(
        sa_update(Session)
        .where(Session.id == session_id)
        .values(total_size=case((new_total < 0, 0), else_=new_total))
    )


async def get_session_counter_bytes(db: AsyncSession, session_id: str) -> int:
    """Current ``sessions.total_size`` counter of one session (fresh read)."""
    value = (
        await db.execute(
            select(Session.total_size)
            .where(Session.id == session_id)
            .execution_options(populate_existing=True)
        )
    ).scalar()
    return int(value or 0)


async def ensure_client_quota_for_bytes(
    db: AsyncSession, client_id: str, session_id: str, incoming_bytes: int
) -> None:
    """Quota gate for the small-payload routes (content / page content).

    Must run under the session row lock. Projected usage = SUM(total_size)
    over the client's OTHER non-expired sessions + this session's counter;
    ``incoming_bytes`` is the net growth. No-op when the quota is disabled.
    """
    quota_bytes = client_storage_quota_bytes(settings.max_storage_per_client_mb)
    if quota_bytes <= 0:
        return
    others = await get_client_usage_bytes(
        db, client_id, exclude_session_id=session_id
    )
    mine = await get_session_counter_bytes(db, session_id)
    ensure_client_upload_quota(int(others) + mine, incoming_bytes, quota_bytes)


def raise_storage_quota_exceeded(used_bytes: int, quota_bytes: int) -> NoReturn:
    """Raise the 507 ``storage_quota_exceeded`` refusal body (D1)."""
    logger.warning(
        "Rejecting write: client usage %d bytes exceeds quota %d bytes",
        used_bytes, quota_bytes,
    )
    raise HTTPException(
        status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
        detail={
            "error": "storage_quota_exceeded",
            "message": (
                "Storage quota exceeded. Delete old downloads and retry."
            ),
            "used_bytes": int(used_bytes),
            "quota_bytes": int(quota_bytes),
            "api_version": "v1",
        },
    )


def ensure_client_creation_quota(used_bytes: int, quota_bytes: int) -> None:
    """Session-creation admission (2.1): refuse when the client is already
    AT or ABOVE its stored-byte quota — no session row or directory is
    created. No-op when ``quota_bytes <= 0`` (quota disabled).

    Also used as the resource-upload pre-write gate's first tier: a client
    already at its quota has room for no further upload, so the request is
    refused before any file is created.
    """
    if quota_bytes > 0 and used_bytes >= quota_bytes:
        raise_storage_quota_exceeded(used_bytes, quota_bytes)


def ensure_client_upload_quota(
    used_bytes: int, incoming_bytes: int, quota_bytes: int
) -> None:
    """Upload pre-write gate (2.2): refuse an upload that would push the
    client OVER its quota (reaching it exactly is allowed). No-op when
    ``quota_bytes <= 0`` (quota disabled).

    ``used_bytes`` must already include the session's measured in-flight
    total; ``incoming_bytes`` is the incoming payload size (its net growth
    for replace-mode uploads).
    """
    if quota_bytes > 0 and used_bytes + incoming_bytes > quota_bytes:
        raise_storage_quota_exceeded(used_bytes, quota_bytes)


# ---------------------------------------------------------------------------
# Global soft limit for NEW sessions (2.3, D3)
# ---------------------------------------------------------------------------


def ensure_disk_soft_limit_for_new_sessions() -> None:
    """Refuse NEW sessions at/above ``disk_soft_limit_new_sessions_pct``.

    Session-creation only: uploads to already-active sessions keep only the
    hard :func:`ensure_disk_capacity` guard, so captures in flight can
    finish (server-storage-quotas spec). The probe reuses the cached
    ``_disk_usage_pct()`` reading and is fail-open.

    Disabled ONLY when ``disk_soft_limit_new_sessions_pct <= 0`` — the soft
    limit is independent of the hard guard's kill-switch
    (``disk_reject_uploads_threshold_pct <= 0``), so (soft=85, hard=0) is a
    legal config (the startup validator enforces soft < hard only when BOTH
    are non-zero) and still refuses new sessions. (The test suite's autouse
    ``_disable_disk_guard`` fixture zeros BOTH settings so route tests stay
    deterministic on full disks.)
    """
    threshold = settings.disk_soft_limit_new_sessions_pct
    if not isinstance(threshold, (int, float)) or threshold <= 0:
        return
    try:
        pct = _disk_usage_pct()
    except Exception as exc:  # noqa: BLE001 - fail-open probe
        logger.warning("Disk usage probe failed (soft limit skipped): %s", exc)
        return
    if pct >= threshold:
        logger.warning(
            "Rejecting new session: storage at %.1f%% (soft limit %s%%)",
            pct, threshold,
        )
        # Same Retry-After hint style as the hard guard above.
        raise HTTPException(
            status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
            detail={
                "error": "storage_soft_limit",
                "message": "Server storage is nearly full. Please try "
                "again later.",
                "api_version": "v1",
            },
            headers={"Retry-After": "600"},
        )


# ---------------------------------------------------------------------------
# Race-free session admission (2.6, D12)
# ---------------------------------------------------------------------------


async def lock_client_for_session_admission(
    db: AsyncSession, client_id: str
) -> None:
    """Serialize per-client session-creation admission (D12).

    Commits the current transaction (flushing any pending state such as an
    auth-touch timestamp) and then takes ``SELECT ... FOR UPDATE`` on the
    CLIENT row. The count-then-insert sequence that follows — and its
    commit — runs in that same transaction, so concurrent creates for one
    client queue on the row lock while different clients (different rows)
    never contend. The commit-first mirrors ``lock_session_for_quota``:
    under REPEATABLE READ the counts must open their read view only after
    the lock is held, or they re-read a stale snapshot.

    Dialect gate: SQLite (the test suite) has no ``FOR UPDATE`` — there the
    lock is a no-op (SQLite serializes writers anyway); MySQL takes the
    real row lock.
    """
    await db.commit()
    bind = db.get_bind()
    dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
    if dialect_name == "sqlite":
        return
    await db.execute(
        select(Client.id).where(Client.id == client_id).with_for_update()
    )
