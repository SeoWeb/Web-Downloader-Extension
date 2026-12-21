"""Archive service SQLAlchemy models."""

import os
import sys
import uuid
from datetime import UTC, datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
from db import Base


def _uuid():
    return str(uuid.uuid4())


# Bound of the pages.title column (fix-quota-meter-drift D2): request-derived
# titles are fitted to this many CHARACTERS before insert (servicer._fit_title)
# so an over-long page title can never overflow the column (MySQL 1406).
TITLE_MAX_CHARS = 500


def _now():
    # Naive UTC: DateTime columns are timezone-naive, so defaults must match.
    return datetime.now(UTC).replace(tzinfo=None)


class Page(Base):
    __tablename__ = "pages"
    # Ingest idempotency is scoped per user (D3/2.6): one user's job id can
    # never resolve to another user's page. Supersedes the previous global
    # unique on extension_job_id (migration 002 swaps the constraint).
    __table_args__ = (
        Index("ix_pages_user_job", "user_id", "extension_job_id", unique=True),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(String(TITLE_MAX_CHARS), nullable=False)
    preview_text: Mapped[str] = mapped_column(Text, nullable=True)
    r2_key: Mapped[str] = mapped_column(String(500), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    extension_job_id: Mapped[str] = mapped_column(String(36), nullable=True)
    # Reliable search indexing (3.8): set False at insert (same transaction),
    # flipped True only after SearchService.IndexPage succeeds. Rows left False
    # are retried by RetryPendingIndexing.
    search_indexed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    archived_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)


class UserQuota(Base):
    __tablename__ = "user_quotas"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    pages_this_month: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    quota_reset_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)


class QuotaReservation(Base):
    """Pending quota reservation ledger (fix-quota-meter-drift D3).

    One row per IN-FLIGHT ingest, written in the SAME transaction (under the
    SAME ``user_quotas … FOR UPDATE`` lock) as the counter increment, so a
    crash/OOM between reserve and confirm can never leak the reservation:
    whoever finds the row (stale-reservation sweeper, boot/shutdown reclaim)
    releases both counters by exactly the amounts recorded here.

    There is no ``state`` column — a row exists exactly while the reservation
    is pending. Confirmed reservations are deleted in the page-insert
    transaction; released ones are deleted by the release. History goes to
    logs, not to this table, which keeps it tiny and every query trivial.
    """

    __tablename__ = "quota_reservations"

    # = the ingest's page_id, so the R2 prefix {user_id}/{id}/ can be derived
    # from the row alone (sweeper/boot reclaim cleanup, repair script).
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    # Diagnostics/correlation only — the reservation is keyed by page_id.
    extension_job_id: Mapped[str] = mapped_column(String(36), nullable=True)
    # Exact amounts added to the counters at reserve time — releases decrement
    # by THESE values (never a caller-supplied size), which makes every
    # release idempotent (D3) and rollover-aware (D5 via quota_window_reset_at).
    bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    pages: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # The quota_reset_at in effect AFTER any rollover reset in the reserve
    # transaction (D5): pages_this_month is decremented on release only while
    # this window is still current.
    quota_window_reset_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # Random UUID minted at process start (servicer.INSTANCE_ID): boot reclaim
    # targets rows whose instance_id differs, the shutdown release rows whose
    # instance_id matches (D6/D9).
    instance_id: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now, index=True)


PLAN_LIMITS = {
    "free": {"pages_per_month": 50, "max_bytes": 500 * 1024 * 1024},       # 500 MB
    "pro": {"pages_per_month": 99999, "max_bytes": 10 * 1024 * 1024 * 1024},  # 10 GB
    "team": {"pages_per_month": 99999, "max_bytes": 50 * 1024 * 1024 * 1024}, # 50 GB
}
