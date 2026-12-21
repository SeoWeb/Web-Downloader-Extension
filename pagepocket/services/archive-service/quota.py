"""Quota enforcement for page ingestion — reserve-then-confirm (2.14).

The quota row lock must never be held across the R2 upload phase (a second
concurrent ingest of the same user would hit the InnoDB 50 s lock-wait
timeout, design note e). The flow is therefore:

1. ``reserve_quota`` — short ``FOR UPDATE`` transaction: check the limits,
   increment the counters AND insert the ``quota_reservations`` ledger row
   (fix-quota-meter-drift D3 — one transaction, one lock, so a crash can
   never leave incremented counters without a matching ledger row); the
   caller commits immediately, releasing the lock before any upload starts.
2. Upload runs lock-free.
3. ``confirm_quota`` — second short ``FOR UPDATE`` transaction: delete the
   ledger row (the reservation's sole authority), re-check the limits and
   either keep the reservation (caller inserts the page row in the same
   transaction) or release it by the ledger row's stored amounts.

``release_reservation`` implements the release transition: delete the ledger
row and — only when that DELETE removed a row — decrement BOTH counters by
the amounts it recorded. It backs the failed-ingest refund path, the
stale-reservation sweeper and the boot/shutdown reclaim (D6/D9), and is
idempotent: a release of an already-released or already-confirmed
reservation is a no-op, so no racing paths can double-decrement.

All RESOURCE_EXHAUSTED detail strings carry the machine-readable
``exhausted:<kind>|`` prefix (D9) ahead of the unchanged legacy human message,
which the monolith's fallback matching still relies on.
"""

from datetime import UTC, datetime, timedelta

from models import PLAN_LIMITS, QuotaReservation, UserQuota
from quota_markers import EXHAUSTED_PREFIX, KIND_QUOTA, KIND_SIZE
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

# Distinct non-exhausted result of confirm_quota (fix-quota-meter-drift D3):
# the reservation was already released by the sweeper or the boot reclaim, so
# the caller must abort WITHOUT inserting a page row and WITHOUT
# decrementing — whoever released it already restored the counters. The
# string is also the gRPC ABORTED detail (servicer.IngestPage).
RESERVATION_EXPIRED = "reservation expired"


def _exhausted(kind: str, message: str) -> str:
    """Build a RESOURCE_EXHAUSTED detail: ``exhausted:<kind>|<human message>``."""
    return f"{EXHAUSTED_PREFIX}{kind}|{message}"


def _naive_utc(value: datetime) -> datetime:
    """Normalize a possibly tz-aware datetime to naive UTC (column convention)."""
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _locked_quota(session, user_id: str) -> UserQuota:
    """Fetch the user's quota row ``FOR UPDATE``, creating and rolling it forward."""
    quota = session.execute(
        select(UserQuota).where(UserQuota.user_id == user_id).with_for_update()
    ).scalar_one_or_none()

    now = datetime.now(UTC)
    now_naive = now.replace(tzinfo=None)

    if quota is None:
        quota = UserQuota(
            user_id=user_id,
            pages_this_month=0,
            total_bytes=0,
            quota_reset_at=now_naive + timedelta(days=30),
        )
        try:
            # Savepoint: a concurrent first ingest of the same user can win
            # the INSERT between our SELECT and ours — adopt their row
            # instead of surfacing a UNIQUE-constraint UNKNOWN.
            with session.begin_nested():
                session.add(quota)
        except IntegrityError:
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == user_id).with_for_update()
            ).scalar_one()

    # Normalize to naive UTC: the DateTime column is timezone-naive, but
    # values set programmatically (or legacy rows) may carry tzinfo.
    reset_at = quota.quota_reset_at
    if reset_at.tzinfo is not None:
        reset_at = reset_at.astimezone(UTC).replace(tzinfo=None)

    # Monthly rollover
    if reset_at < now_naive:
        quota.pages_this_month = 0
        quota.quota_reset_at = now_naive + timedelta(days=30)

    return quota


def reserve_quota(
    session,
    user_id: str,
    plan: str,
    request_size: int,
    reservation_id: str,
    job_id: str | None = None,
    instance_id: str = "",
) -> str | None:
    """Reserve one ingest against the user's quota (check + increment + ledger).

    The caller MUST run this in a short transaction committed before any R2
    upload so the ``FOR UPDATE`` row lock is released before uploads begin
    (2.14). Returns a prefixed ``exhausted:<kind>|<message>`` detail string on
    quota exhaustion (counters untouched, NO ledger row) or None when the
    reservation was applied.

    fix-quota-meter-drift D3: the ``quota_reservations`` row is inserted in
    the SAME transaction, under the SAME ``user_quotas … FOR UPDATE`` lock,
    as the counter increment — both commit together or not at all. The row
    records ``quota_window_reset_at`` = the ``quota_reset_at`` in effect
    AFTER any rollover reset in this transaction (D5): a later release
    decrements ``pages_this_month`` only while that window is still current.
    ``reservation_id`` is the ingest's page_id, so the R2 prefix
    ``{user_id}/{id}/`` is derivable from the ledger row alone.
    """
    limits = PLAN_LIMITS.get(plan, PLAN_LIMITS["free"])
    quota = _locked_quota(session, user_id)

    # Check page limit
    if quota.pages_this_month >= limits["pages_per_month"]:
        return _exhausted(KIND_QUOTA, "Monthly page limit reached")

    # Check byte limit
    if quota.total_bytes + request_size > limits["max_bytes"]:
        return _exhausted(KIND_SIZE, "Storage limit reached")

    quota.pages_this_month += 1
    quota.total_bytes += request_size

    # D3 ledger row — same transaction, same lock as the increments above.
    session.add(QuotaReservation(
        id=reservation_id,
        user_id=user_id,
        extension_job_id=job_id or None,
        bytes=request_size,
        pages=1,  # one ingest = one page credit (D3)
        quota_window_reset_at=_naive_utc(quota.quota_reset_at),
        instance_id=instance_id,
        created_at=_naive_utc(datetime.now(UTC)),
    ))
    return None


def confirm_quota(session, user_id: str, plan: str, reservation_id: str) -> str | None:
    """Re-check quota after the lock-free upload and confirm the reservation.

    Concurrent ingests may have consumed the remaining budget while this
    ingest was uploading. Lock order (D7): the ``user_quotas`` row first,
    then the ledger DELETE — all one transaction:

    1. Read the ledger row's stored amounts, then ``DELETE`` the
       ``quota_reservations`` row. ``rowcount == 0`` means the reservation
       was already released (stale sweeper / boot reclaim, D3/D6): return
       ``RESERVATION_EXPIRED`` so the caller aborts without inserting a page
       row and without decrementing — the releasing party already restored
       the counters.
    2. Otherwise re-check the limits (D4): over either limit, release the
       WHOLE reservation — BOTH counters by the stored amounts (the ledger
       row is already deleted here, so decrement directly from the amounts
       read before the delete) — and return the prefixed
       ``exhausted:<kind>|`` detail. Precedence unchanged: pages checked
       first → ``exhausted:quota``.
    3. None: the caller inserts the page row in this same transaction.

    Caller commits either way.
    """
    limits = PLAN_LIMITS.get(plan, PLAN_LIMITS["free"])
    quota = _locked_quota(session, user_id)

    # Read the stored amounts BEFORE deleting (D3/D4): the release decrements
    # by the ledger's exact amounts, never a caller-supplied size.
    reservation = session.execute(
        select(QuotaReservation).where(QuotaReservation.id == reservation_id)
    ).scalar_one_or_none()

    # The DELETE is the reservation's sole authority (D3): whoever removes
    # the row owns the decrement.
    result = session.execute(
        delete(QuotaReservation).where(QuotaReservation.id == reservation_id)
    )
    if result.rowcount != 1:
        # Already released by the sweeper/boot reclaim (or never reserved):
        # abort — the counters were already restored by the releaser.
        return RESERVATION_EXPIRED

    over_pages = quota.pages_this_month > limits["pages_per_month"]
    over_bytes = quota.total_bytes > limits["max_bytes"]

    if over_pages or over_bytes:
        # D4 (fix-quota-meter-drift): whichever limit tripped, release the
        # WHOLE reservation — BOTH counters, by exactly the amounts this
        # reservation added — so a rejected confirm can never leak half of
        # itself. The ledger row is already deleted (above), so decrement
        # directly from the amounts read before the delete.
        quota.pages_this_month = max(0, quota.pages_this_month - reservation.pages)
        quota.total_bytes = max(0, quota.total_bytes - reservation.bytes)
        if over_pages:
            return _exhausted(KIND_QUOTA, "Monthly page limit reached")
        return _exhausted(KIND_SIZE, "Storage limit reached")

    return None


def release_reservation(session, reservation_id: str) -> int | None:
    """Release one pending reservation (D3): delete the ledger row and
    decrement BOTH counters by exactly the amounts it recorded (floored at 0).

    Lock order (D7): the reservation row names the quota row to lock, then
    the ``user_quotas … FOR UPDATE`` lock is taken, THEN the ledger DELETE is
    issued — the same quota-first order confirm and the ingest transactions
    use, so a concurrent release/confirm of the same reservation serializes
    on the quota lock and exactly one DELETE can win.

    Idempotent (D3): the counters are decremented ONLY when the DELETE
    removed a row (``rowcount == 1``); a release of an already-released or
    already-confirmed reservation is a no-op. The amounts come from the
    ledger row itself — never from the caller — so the sweeper, the
    boot/shutdown reclaim and a failed ingest's refund path can never
    double-decrement.

    D5 (monthly rollover vs pending reservations): ``pages_this_month`` is
    decremented only when the reservation's window is still current
    (``quota_window_reset_at == quota_reset_at`` — the window has not rolled
    since the reserve); ``total_bytes`` is not windowed and is always
    decremented.

    Returns the released byte amount, or None when there was nothing to
    release (unknown / already-released / already-confirmed reservation_id).
    """
    # Plain read first: the row names the quota row to lock (D7) and carries
    # the amounts to decrement. The DELETE below — issued AFTER the quota
    # lock — is the sole authority for whether anything is released.
    reservation = session.execute(
        select(QuotaReservation).where(QuotaReservation.id == reservation_id)
    ).scalar_one_or_none()
    if reservation is None:
        return None

    quota = _locked_quota(session, reservation.user_id)

    result = session.execute(
        delete(QuotaReservation).where(QuotaReservation.id == reservation_id)
    )
    if result.rowcount != 1:
        # Lost the race (released/confirmed between the read and the delete):
        # the winner already decremented — nothing left to do (D3).
        return None

    # D5: bytes are not windowed — always restored; pages only while the
    # window recorded at reserve time is still current.
    quota.total_bytes = max(0, quota.total_bytes - reservation.bytes)
    if _naive_utc(reservation.quota_window_reset_at) == _naive_utc(quota.quota_reset_at):
        quota.pages_this_month = max(0, quota.pages_this_month - reservation.pages)
    return reservation.bytes
