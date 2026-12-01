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
tenants' data to make room.
"""

from __future__ import annotations

import logging
import time

import psutil
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.session import Session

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
