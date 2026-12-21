"""Ingest memory budget admission gate (fix-quota-meter-drift D8, task 3.5).

Covers:
- the byte semaphore itself: grants ``min(size, budget)`` (a single ingest
  larger than the budget acquires the WHOLE budget), releases exactly what it
  granted, wakes waiters on release, and times out leaving the held bytes
  untouched;
- concurrent admission serialises: two ingests whose combined payload exceeds
  the budget — the second waits at the admission gate holding NO reservation
  (the quota_reservations ledger contains only the first ingest's row) until
  the first releases;
- an admission timeout returns retryable gRPC UNAVAILABLE with quota counters
  unchanged, no ledger row and no page row;
- a single ingest larger than the budget still runs alone and the quota
  counters still count its FULL size;
- the admission grant is released on every exit path, including a sanitisation
  failure mid-ingest;
- the wait cap is the smaller of the configured default and the RPC's
  remaining deadline (``context.time_remaining()``).
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared", "proto_generated"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Stub out boto3/botocore before servicer imports them
sys.modules["boto3"] = MagicMock()
sys.modules["botocore"] = MagicMock()
sys.modules["botocore.config"] = MagicMock()

# ---------------------------------------------------------------------------
# Shared per-service module names (same contract as test_archive.py — see the
# note there and tests/conftest.py): register this suite's copies under a
# unique alias so combined multi-suite pytest runs stay isolated.
# ---------------------------------------------------------------------------
_PP_ALIAS = "_ppsvc_archive-service_"
if _PP_ALIAS + "models" not in sys.modules:
    for _name in ("models", "servicer", "quota", "page_processor"):
        sys.modules.pop(_name, None)

import archive_pb2
import grpc
import servicer
from db import Base, db_session
from ingest_budget import AdmissionTimeout, IngestBudget
from servicer import ArchiveServicer, _admission_wait_for

for _name in ("models", "page_processor", "quota", "servicer"):
    sys.modules[_PP_ALIAS + _name] = sys.modules[_name]

HTML = b"<html><body>Hello budget</body></html>"


def _build_ingest_request(**overrides):
    defaults = {
        "user_id": "u1", "url": "https://example.com", "title": "Test",
        "html_content": HTML,
        "assets": [], "extension_job_id": "job1", "plan": "free",
    }
    defaults.update(overrides)
    return archive_pb2.IngestPageRequest(**defaults)


class _FakeContext:
    def __init__(self, time_remaining=None):
        self._code = None
        self._details = None
        self._time_remaining = time_remaining

    def set_code(self, code):
        self._code = code

    def set_details(self, details):
        self._details = details

    def time_remaining(self):
        return self._time_remaining


class _GateBudget(IngestBudget):
    """IngestBudget that counts acquire() entries and records admissions.

    ``acquire_calls`` is deterministic evidence that a call REACHED the gate:
    the servicer calls acquire exactly once per ingest, and the budget math
    guarantees the counted call is still parked inside while its grant cannot
    fit — no sleeps needed to know a waiter is waiting.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._lock = threading.Lock()
        self.acquire_calls = 0
        self.admissions = []

    def acquire(self, size, wait_seconds=None):
        with self._lock:
            self.acquire_calls += 1
        admission = super().acquire(size, wait_seconds)
        with self._lock:
            self.admissions.append(admission)
        return admission


class _SqliteServicerTest(unittest.TestCase):
    """Real SQLite DB + mocked R2/search/cache (same style as
    _SqliteServicerTest in test_quota_drift.py)."""

    def setUp(self):
        from sqlalchemy import create_engine as ce
        self.engine = ce("sqlite://")
        Base.metadata.create_all(self.engine)
        engine_patcher = patch("servicer.get_engine", return_value=self.engine)
        engine_patcher.start()
        self.addCleanup(engine_patcher.stop)

        self.r2 = MagicMock()
        r2_patcher = patch("servicer.R2Client", return_value=self.r2)
        r2_patcher.start()
        self.addCleanup(r2_patcher.stop)

        search_patcher = patch("servicer._get_search_stub", return_value=None)
        search_patcher.start()
        self.addCleanup(search_patcher.stop)

        for name in ("cache_get", "cache_set", "cache_delete",
                     "cache_invalidate_pattern"):
            cache_patcher = patch(f"servicer.{name}", return_value=None)
            cache_patcher.start()
            self.addCleanup(cache_patcher.stop)

    def _seed_quota(self, user_id="u1", pages=0, total_bytes=0):
        from models import UserQuota
        with db_session(self.engine) as session:
            session.add(UserQuota(
                user_id=user_id,
                pages_this_month=pages,
                total_bytes=total_bytes,
                quota_reset_at=datetime.now(UTC).replace(tzinfo=None)
                + timedelta(days=30),
            ))

    def _quota_row(self, user_id="u1"):
        from models import UserQuota
        from sqlalchemy import select
        with db_session(self.engine) as session:
            row = session.execute(
                select(UserQuota).where(UserQuota.user_id == user_id)
            ).scalar_one_or_none()
            if row is None:
                return None
            # Read before the session closes (commit expires instances).
            return {"pages": row.pages_this_month, "bytes": row.total_bytes}

    def _ledger_rows(self):
        from models import QuotaReservation
        from sqlalchemy import select
        with db_session(self.engine) as session:
            rows = session.execute(select(QuotaReservation)).scalars().all()
            return [(r.id, r.user_id, r.bytes) for r in rows]

    def _page_count(self):
        from models import Page
        from sqlalchemy import func, select
        with db_session(self.engine) as session:
            return session.execute(select(func.count()).select_from(Page)).scalar()


class TestIngestBudgetUnit(unittest.TestCase):
    """The byte semaphore itself (D8): grants, wakeups, timeouts."""

    def test_grants_min_of_size_and_budget_and_releases_exactly(self):
        budget = IngestBudget(budget_bytes=1000, wait_seconds=5)
        admission = budget.acquire(5000)
        self.assertEqual(admission.granted_bytes, 1000)  # the whole budget
        self.assertEqual(budget.held_bytes, 1000)
        budget.release(admission.granted_bytes)
        self.assertEqual(budget.held_bytes, 0)

    def test_oversized_grant_never_deadlocks_against_itself(self):
        budget = IngestBudget(budget_bytes=1000, wait_seconds=5)
        admission = budget.acquire(5000)
        # A second identical request still fits the accounting exactly: the
        # first released the same amount it was granted.
        budget.release(admission.granted_bytes)
        second = budget.acquire(5000)
        self.assertEqual(second.granted_bytes, 1000)

    def test_waiter_wakes_when_holder_releases(self):
        budget = IngestBudget(budget_bytes=1000, wait_seconds=30)
        holder = budget.acquire(700)

        waiter_entered = threading.Event()
        result = {}

        def _wait():
            waiter_entered.set()
            result["admission"] = budget.acquire(700)

        t = threading.Thread(target=_wait)
        t.start()
        self.assertTrue(waiter_entered.wait(timeout=10))
        # 700 held + 700 wanted > 1000 budget — the waiter MUST still be
        # parked inside acquire, holding nothing.
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and "admission" in result:
            time.sleep(0.01)
        self.assertNotIn("admission", result)
        self.assertEqual(budget.held_bytes, 700)

        budget.release(holder.granted_bytes)
        t.join(timeout=10)
        self.assertIn("admission", result)
        self.assertEqual(result["admission"].granted_bytes, 700)
        budget.release(result["admission"].granted_bytes)
        self.assertEqual(budget.held_bytes, 0)

    def test_timeout_raises_leaving_held_bytes_untouched(self):
        budget = IngestBudget(budget_bytes=1000, wait_seconds=30)
        holder = budget.acquire(1000)
        with self.assertRaises(AdmissionTimeout) as ctx:
            budget.acquire(500, wait_seconds=0.05)
        self.assertGreaterEqual(ctx.exception.waited_seconds, 0.05)
        self.assertIn("busy", str(ctx.exception))
        self.assertEqual(budget.held_bytes, 1000)  # the holder's grant, intact
        budget.release(holder.granted_bytes)
        self.assertEqual(budget.held_bytes, 0)


class TestAdmissionWaitCap(unittest.TestCase):
    """D8: the admission wait is capped by the RPC's remaining deadline."""

    def test_capped_by_context_time_remaining(self):
        self.assertEqual(_admission_wait_for(_FakeContext(5.0), 300.0), 5.0)
        # 0 or negative remaining deadline: the RPC is already past its
        # deadline — a busy budget must fail fast, not wait.
        self.assertEqual(_admission_wait_for(_FakeContext(0.0), 300.0), 0.0)
        self.assertEqual(_admission_wait_for(_FakeContext(-3.0), 300.0), 0.0)

    def test_default_when_context_has_no_deadline(self):
        class _NoDeadlineContext:
            def set_code(self, code):
                self._code = code

            def set_details(self, details):
                self._details = details

        self.assertEqual(_admission_wait_for(_NoDeadlineContext(), 300.0), 300.0)

    def test_non_numeric_time_remaining_ignored(self):
        ctx = MagicMock()
        ctx.time_remaining.return_value = "soon"
        self.assertEqual(_admission_wait_for(ctx, 300.0), 300.0)


class TestAdmissionTimeoutUnavailable(_SqliteServicerTest):
    """D8: a timed-out admission returns retryable UNAVAILABLE and leaves the
    quota counters, the ledger and the page table untouched."""

    def test_timeout_returns_unavailable_with_counters_untouched(self):
        svc = ArchiveServicer()
        budget = IngestBudget(budget_bytes=len(HTML), wait_seconds=0.3)
        svc.ingest_budget = budget
        self._seed_quota()  # pages=0, bytes=0 — must stay that way

        # A foreign large ingest holds the whole budget while this one tries.
        holder = budget.acquire(len(HTML))
        self.addCleanup(budget.release, holder.granted_bytes)

        ctx = _FakeContext()
        resp = svc.IngestPage(_build_ingest_request(), ctx)

        self.assertFalse(resp.success)
        self.assertEqual(ctx._code, grpc.StatusCode.UNAVAILABLE)
        self.assertIn("retry", ctx._details)
        # Counters untouched, NO reservation/ledger row, no page row.
        self.assertEqual(self._quota_row(), {"pages": 0, "bytes": 0})
        self.assertEqual(self._ledger_rows(), [])
        self.assertEqual(self._page_count(), 0)
        # The failed ingest released nothing extra: only the holder's grant.
        self.assertEqual(budget.held_bytes, len(HTML))


class TestOverBudgetSingleIngest(_SqliteServicerTest):
    """D8: a single ingest larger than the budget acquires the whole budget
    and runs — alone — while the quota counters count its FULL size."""

    def test_runs_alone_and_counts_full_size(self):
        svc = ArchiveServicer()
        budget = IngestBudget(budget_bytes=len(HTML) - 10, wait_seconds=30)
        svc.ingest_budget = budget
        self._seed_quota()

        ctx = _FakeContext()
        resp = svc.IngestPage(_build_ingest_request(), ctx)

        self.assertTrue(resp.success, f"ingest failed ({ctx._code} {ctx._details})")
        # The reservation counts the full payload, not the granted budget.
        self.assertEqual(self._quota_row(), {"pages": 1, "bytes": len(HTML)})
        self.assertEqual(self._ledger_rows(), [])  # confirmed → drained
        self.assertEqual(self._page_count(), 1)
        # And the whole-budget grant is back once the ingest finished.
        self.assertEqual(budget.held_bytes, 0)


class TestBudgetReleasedOnFailure(_SqliteServicerTest):
    """D8: the admission grant is freed on every exit path — here, a
    sanitisation failure inside the refunding envelope."""

    def test_sanitise_failure_frees_the_grant_and_the_budget_is_reusable(self):
        svc = ArchiveServicer()
        budget = IngestBudget(budget_bytes=2 * len(HTML), wait_seconds=30)
        svc.ingest_budget = budget
        self._seed_quota(pages=5, total_bytes=1000)

        with patch("servicer.sanitise_and_rewrite",
                   side_effect=RuntimeError("soup exploded")), \
             self.assertRaises(RuntimeError):
            svc.IngestPage(_build_ingest_request(), _FakeContext())

        # The failed ingest released its reservation AND its admission grant.
        self.assertEqual(budget.held_bytes, 0)
        self.assertEqual(self._quota_row(), {"pages": 5, "bytes": 1000})

        # The freed budget is reusable: with a same-size holder occupying half
        # of it, a full-size ingest is still admitted immediately.
        holder = budget.acquire(len(HTML))
        try:
            ctx = _FakeContext()
            resp = svc.IngestPage(
                _build_ingest_request(extension_job_id="job2"), ctx
            )
            self.assertTrue(resp.success, f"ingest failed ({ctx._code} {ctx._details})")
            self.assertEqual(self._page_count(), 1)
        finally:
            budget.release(holder.granted_bytes)
        self.assertEqual(budget.held_bytes, 0)


class TestConcurrentAdmissionSerialises(unittest.TestCase):
    """D8: two ingests whose combined payload exceeds the budget — the second
    waits at the admission gate (holding NO reservation) until the first
    releases, then completes."""

    def setUp(self):
        # File-backed sqlite shared across threads (in-memory sqlite is
        # per-thread with the default pool — same as the memory benchmark).
        from sqlalchemy import create_engine as ce
        tmp = tempfile.TemporaryDirectory(prefix="ingest-budget-")
        self.addCleanup(tmp.cleanup)
        self.engine = ce(
            f"sqlite:///{tmp.name}/ledger.db",
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        Base.metadata.create_all(self.engine)
        engine_patcher = patch("servicer.get_engine", return_value=self.engine)
        engine_patcher.start()
        self.addCleanup(engine_patcher.stop)

        self.r2 = MagicMock()
        r2_patcher = patch("servicer.R2Client", return_value=self.r2)
        r2_patcher.start()
        self.addCleanup(r2_patcher.stop)

        search_patcher = patch("servicer._get_search_stub", return_value=None)
        search_patcher.start()
        self.addCleanup(search_patcher.stop)

        for name in ("cache_get", "cache_set", "cache_delete",
                     "cache_invalidate_pattern"):
            cache_patcher = patch(f"servicer.{name}", return_value=None)
            cache_patcher.start()
            self.addCleanup(cache_patcher.stop)

    def _seed_quota(self, user_id):
        from models import UserQuota
        with db_session(self.engine) as session:
            session.add(UserQuota(
                user_id=user_id,
                pages_this_month=0,
                total_bytes=0,
                quota_reset_at=datetime.now(UTC).replace(tzinfo=None)
                + timedelta(days=30),
            ))

    def _quota_row(self, user_id):
        from models import UserQuota
        from sqlalchemy import select
        with db_session(self.engine) as session:
            row = session.execute(
                select(UserQuota).where(UserQuota.user_id == user_id)
            ).scalar_one_or_none()
            if row is None:
                return None
            # Read before the session closes (commit expires instances).
            return {"pages": row.pages_this_month, "bytes": row.total_bytes}

    def _ledger_rows(self):
        from models import QuotaReservation
        from sqlalchemy import select
        with db_session(self.engine) as session:
            rows = session.execute(select(QuotaReservation)).scalars().all()
            return [(r.id, r.user_id, r.bytes) for r in rows]

    def _page_count(self):
        from models import Page
        from sqlalchemy import func, select
        with db_session(self.engine) as session:
            return session.execute(select(func.count()).select_from(Page)).scalar()

    def test_second_ingest_waits_at_the_gate_without_a_reservation(self):
        self._seed_quota("u1")
        self._seed_quota("u2")
        gate_budget = _GateBudget(budget_bytes=len(HTML) + 10, wait_seconds=60)
        svc = ArchiveServicer()
        svc.ingest_budget = gate_budget

        real_sanitise = servicer.sanitise_and_rewrite
        first_entered = threading.Event()
        first_release = threading.Event()
        second_entered = threading.Event()
        call_lock = threading.Lock()
        calls = []

        def _gated(html, asset_map):
            with call_lock:
                calls.append(1)
                n = len(calls)
            if n == 1:
                first_entered.set()
                # Park the FIRST ingest mid-flight: it holds its grant and its
                # reservation while the second waits at the gate.
                first_release.wait(timeout=30)
            else:
                second_entered.set()
            return real_sanitise(html, asset_map)

        def _run(outcome, user_id, job_id):
            ctx = _FakeContext()
            resp = svc.IngestPage(
                _build_ingest_request(user_id=user_id, extension_job_id=job_id),
                ctx,
            )
            outcome["success"] = resp.success
            outcome["code"] = ctx._code
            outcome["details"] = ctx._details

        first_outcome = {}
        second_outcome = {}
        with patch("servicer.sanitise_and_rewrite", side_effect=_gated):
            t1 = threading.Thread(target=_run, args=(first_outcome, "u1", "job-a"))
            t1.start()
            self.assertTrue(
                first_entered.wait(timeout=10),
                "first ingest never reached sanitise",
            )

            t2 = threading.Thread(target=_run, args=(second_outcome, "u2", "job-b"))
            t2.start()
            # Deterministic: the second ingest's acquire is call #2, and the
            # budget math (held=len, want=len, budget=len+10) guarantees it is
            # still parked inside that call right now.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and gate_budget.acquire_calls < 2:
                time.sleep(0.005)
            self.assertEqual(
                gate_budget.acquire_calls, 2,
                "second ingest never reached the admission gate",
            )

            # While the second waits at the gate it holds NO reservation: the
            # ledger contains exactly the first ingest's row.
            rows = self._ledger_rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][1], "u1")
            self.assertEqual(rows[0][2], len(HTML))

            # The first releases → the second is admitted and completes.
            first_release.set()
            # Both joins INSIDE the patched context: the side effect must
            # still be installed while the threads finish their runs.
            t1.join(timeout=30)
            t2.join(timeout=30)

        self.assertTrue(first_outcome.get("success"), f"first: {first_outcome}")
        self.assertTrue(second_outcome.get("success"), f"second: {second_outcome}")
        self.assertTrue(second_entered.is_set())
        # Both confirmed: ledger drained, two page rows, both counters exact.
        self.assertEqual(self._ledger_rows(), [])
        self.assertEqual(self._page_count(), 2)
        self.assertEqual(self._quota_row("u1"), {"pages": 1, "bytes": len(HTML)})
        self.assertEqual(self._quota_row("u2"), {"pages": 1, "bytes": len(HTML)})
        # The second ingest actually WAITED at the gate (first's grant held).
        self.assertGreater(gate_budget.admissions[1].waited_seconds, 0.0)


if __name__ == "__main__":
    unittest.main()
