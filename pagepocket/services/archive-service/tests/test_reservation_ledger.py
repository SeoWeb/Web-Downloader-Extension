"""Crash-safe quota reservation ledger (fix-quota-meter-drift tasks 2.x).

Covers the D3 ledger transitions and their consumers: reserve writes the
counter increments AND the ledger row in one transaction (a refused reserve
writes neither); confirm deletes the ledger row in the same transaction as
the page insert and reports the distinct "expired" result when the sweeper
already released it (gRPC ABORTED, no page row, no second decrement, no
refund envelope); release_reservation is idempotent (a double release
decrements exactly once) and rollover-aware (D5: pages only while the
window is current, bytes always); the stale-reservation sweeper (D6)
releases stale rows and leaves fresh ones, absorbing per-row failures; boot
reclaim (D6) releases foreign-instance rows unless
RESERVATION_BOOT_RECLAIM=false; the shutdown drain (D9) lets a running
ingest finish within the grace period and releases reservations still
pending after it; and the archive-maintenance sidecar calls the sweep RPC,
absorbing errors (log + re-dial pattern).
"""

import importlib.util
import os
import sys
import tempfile
import threading
import unittest
from concurrent import futures
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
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
import archive_pb2_grpc
import grpc
import models  # noqa: F401  -- register ORM tables on Base.metadata before create_all
import servicer
from db import Base, db_session
from servicer import ArchiveServicer

for _name in ("models", "page_processor", "quota", "servicer"):
    sys.modules[_PP_ALIAS + _name] = sys.modules[_name]

# The sidecar scheduler script (loaded by path — it lives outside the
# service tree) and the entry-point module (boot reclaim gate + D9 shutdown
# release helpers). Both are exercised below.
_LOOP_PATH = (
    Path(__file__).resolve().parents[4]
    / "scripts" / "prod" / "archive-maintenance" / "loop.py"
)

HTML = b"<html><body>Hello</body></html>"
HTML_LEN = len(HTML)


def _build_ingest_request(**overrides):
    defaults = {
        "user_id": "u1", "url": "https://example.com", "title": "Test",
        "html_content": HTML,
        "assets": [], "extension_job_id": "job1", "plan": "free",
    }
    defaults.update(overrides)
    return archive_pb2.IngestPageRequest(**defaults)


class _FakeContext:
    def __init__(self):
        self._code = None
        self._details = None

    def set_code(self, code):
        self._code = code

    def set_details(self, details):
        self._details = details


class _SqliteServicerTest(unittest.TestCase):
    """Real SQLite DB + mocked R2/search (same style as test_quota_drift.py):
    quota counters, page rows and ledger rows are readable back and the
    mocked R2 calls are inspectable."""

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

        self.search_stub = MagicMock()
        search_patcher = patch(
            "servicer._get_search_stub", return_value=self.search_stub
        )
        search_patcher.start()
        self.addCleanup(search_patcher.stop)

        for name in ("cache_get", "cache_set", "cache_delete",
                     "cache_invalidate_pattern"):
            cache_patcher = patch(f"servicer.{name}", return_value=None)
            cache_patcher.start()
            self.addCleanup(cache_patcher.stop)

    def _seed_quota(self, user_id="u1", pages=0, total_bytes=0, reset_at=None):
        from models import UserQuota
        reset_at = reset_at or (
            datetime.now(UTC).replace(tzinfo=None) + timedelta(days=30)
        )
        with db_session(self.engine) as session:
            session.add(UserQuota(
                user_id=user_id,
                pages_this_month=pages,
                total_bytes=total_bytes,
                quota_reset_at=reset_at,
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

    def _page_count(self):
        from models import Page
        from sqlalchemy import func, select
        with db_session(self.engine) as session:
            return session.execute(select(func.count()).select_from(Page)).scalar()

    def _ledger_row(self, reservation_id):
        from models import QuotaReservation
        from sqlalchemy import select
        with db_session(self.engine) as session:
            row = session.execute(
                select(QuotaReservation).where(
                    QuotaReservation.id == reservation_id
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            # Read before the session closes (commit expires instances).
            return {
                "id": row.id,
                "user_id": row.user_id,
                "bytes": row.bytes,
                "pages": row.pages,
                "extension_job_id": row.extension_job_id,
                "instance_id": row.instance_id,
                "quota_window_reset_at": row.quota_window_reset_at,
                "created_at": row.created_at,
            }

    def _ledger_rows(self):
        from models import QuotaReservation
        from sqlalchemy import select
        with db_session(self.engine) as session:
            rows = session.execute(select(QuotaReservation)).scalars().all()
            return [r.id for r in rows]

    def _insert_reservation(self, user_id, reservation_id, byte_amount,
                            instance_id="inst-A", age_seconds=0):
        """Insert a ledger row the way a real reserve would have (window =
        the quota row's current reset_at), oldest rows first via age."""
        from models import QuotaReservation, UserQuota
        from sqlalchemy import select
        now = datetime.now(UTC).replace(tzinfo=None)
        with db_session(self.engine) as session:
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == user_id)
            ).scalar_one()
            session.add(QuotaReservation(
                id=reservation_id,
                user_id=user_id,
                extension_job_id=None,
                bytes=byte_amount,
                pages=1,
                quota_window_reset_at=quota.quota_reset_at,
                instance_id=instance_id,
                created_at=now - timedelta(seconds=age_seconds),
            ))

    def _bump_quota(self, user_id, pages, total_bytes):
        """Set the counters to what the outstanding reservations sum to."""
        from models import UserQuota
        from sqlalchemy import select
        with db_session(self.engine) as session:
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == user_id)
            ).scalar_one()
            quota.pages_this_month = pages
            quota.total_bytes = total_bytes


# ---------------------------------------------------------------------------
# D3 — reserve: counters + ledger row in ONE transaction
# ---------------------------------------------------------------------------

class TestReserveWritesLedgerAtomically(_SqliteServicerTest):
    """D3: the quota_reservations row commits in the SAME transaction as the
    counter increment — and a refused reserve writes neither."""

    def _reserve(self, user_id="u1", size=1000, reservation_id="r1",
                 job_id=None, instance_id="inst-1"):
        from quota import reserve_quota
        with db_session(self.engine) as session:
            return reserve_quota(
                session, user_id, "free", size,
                reservation_id=reservation_id,
                job_id=job_id,
                instance_id=instance_id,
            )

    def test_reserve_writes_counters_and_ledger_row_together(self):
        self._seed_quota(pages=2, total_bytes=500)

        self.assertIsNone(self._reserve(job_id="job1"))

        self.assertEqual(self._quota_row(), {"pages": 3, "bytes": 1500})
        row = self._ledger_row("r1")
        self.assertIsNotNone(row)
        self.assertEqual(row["user_id"], "u1")
        self.assertEqual(row["bytes"], 1000)
        self.assertEqual(row["pages"], 1)
        self.assertEqual(row["extension_job_id"], "job1")
        self.assertEqual(row["instance_id"], "inst-1")
        self.assertIsNotNone(row["created_at"])
        # The window recorded is the quota_reset_at in effect AFTER any
        # rollover reset in the reserve transaction (D5) — here: unchanged.
        quota_reset_at = self._ledger_row("r1")["quota_window_reset_at"]
        with db_session(self.engine) as session:
            from models import UserQuota
            from sqlalchemy import select
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == "u1")
            ).scalar_one()
            self.assertEqual(quota_reset_at, quota.quota_reset_at)

    def test_reserve_in_stale_window_records_post_rollover_window(self):
        """D5: a reserve into a rolled window resets the counters first and
        records the NEW window on the ledger row."""
        past = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=31)
        self._seed_quota(pages=40, total_bytes=100, reset_at=past)

        self.assertIsNone(self._reserve())

        # Rollover: pages reset to 0, then +1 for this reservation.
        self.assertEqual(self._quota_row()["pages"], 1)
        row = self._ledger_row("r1")
        self.assertGreater(row["quota_window_reset_at"], past)
        with db_session(self.engine) as session:
            from models import UserQuota
            from sqlalchemy import select
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == "u1")
            ).scalar_one()
            self.assertEqual(row["quota_window_reset_at"], quota.quota_reset_at)

    def test_rolled_back_reserve_discards_counters_and_ledger(self):
        """Atomicity: an exception after reserve_quota in the same
        transaction discards BOTH the increments and the ledger row."""
        self._seed_quota(pages=2, total_bytes=500)

        with self.assertRaises(RuntimeError), db_session(self.engine) as session:
            from quota import reserve_quota
            reserve_quota(session, "u1", "free", 1000, reservation_id="r1")
            raise RuntimeError("crash before commit")

        self.assertEqual(self._quota_row(), {"pages": 2, "bytes": 500})
        self.assertIsNone(self._ledger_row("r1"))

    def test_refused_reserve_writes_no_ledger_and_keeps_counters(self):
        from models import PLAN_LIMITS
        from quota import reserve_quota

        # Page limit reached — refused.
        self._seed_quota(pages=PLAN_LIMITS["free"]["pages_per_month"],
                         total_bytes=100)
        with db_session(self.engine) as session:
            error = reserve_quota(session, "u1", "free", 1000,
                                  reservation_id="r1")
        self.assertEqual(error, "exhausted:quota|Monthly page limit reached")
        self.assertEqual(self._quota_row(), {"pages": 50, "bytes": 100})
        self.assertIsNone(self._ledger_row("r1"))

        # Byte limit reached — refused (fresh user).
        self._seed_quota(user_id="u2", pages=0,
                         total_bytes=PLAN_LIMITS["free"]["max_bytes"])
        with db_session(self.engine) as session:
            error = reserve_quota(session, "u2", "free", 1, reservation_id="r2")
        self.assertEqual(error, "exhausted:size|Storage limit reached")
        self.assertEqual(
            self._quota_row("u2"),
            {"pages": 0, "bytes": PLAN_LIMITS["free"]["max_bytes"]},
        )
        self.assertIsNone(self._ledger_row("r2"))


# ---------------------------------------------------------------------------
# D3 — confirm: ledger row + page insert share one transaction
# ---------------------------------------------------------------------------

class TestConfirmLedgerTransitions(_SqliteServicerTest):
    """D3: confirm deletes the ledger row in the same transaction as the
    page insert — a rolled-back confirm restores the row, a committed one
    leaves neither a row nor a reservation."""

    def test_successful_ingest_deletes_ledger_row_with_page_insert(self):
        resp = ArchiveServicer().IngestPage(
            _build_ingest_request(), _FakeContext()
        )

        self.assertTrue(resp.success)
        self.assertEqual(self._page_count(), 1)
        # The ledger row is gone — the reservation became a page row.
        self.assertIsNone(self._ledger_row(resp.page_id))
        self.assertEqual(self._ledger_rows(), [])
        self.assertEqual(self._quota_row(), {"pages": 1, "bytes": HTML_LEN})

    def test_rolled_back_confirm_keeps_ledger_row_for_release(self):
        """The page INSERT fails at commit (the old MySQL 1406 shape): the
        ledger DELETE rolls back WITH it — one transaction — and the failed
        reservation stays releasable (here via the mocked envelope; its real
        release restores both counters)."""
        from sqlalchemy.exc import DataError

        self._seed_quota(pages=5, total_bytes=1000)
        data_error = DataError(
            "INSERT INTO pages",
            {},
            Exception('(pymysql.exceptions.DataError) (1406, '
                      '"Data too long for column \'title\' at row 1")'),
        )

        with patch("servicer.Page", side_effect=data_error), \
             patch.object(ArchiveServicer, "_release_reservation") as mock_release, \
             self.assertRaises(DataError):
            ArchiveServicer().IngestPage(
                _build_ingest_request(extension_job_id=""), _FakeContext()
            )

        self.assertEqual(self._page_count(), 0)
        # Atomic confirm: the ledger row survived the rolled-back DELETE.
        self.assertEqual(self._ledger_rows(), [mock_release.call_args.kwargs["reservation_id"]])
        # The counters still carry the reservation (the release was mocked).
        self.assertEqual(
            self._quota_row(), {"pages": 6, "bytes": 1000 + HTML_LEN}
        )


# ---------------------------------------------------------------------------
# D3/D5 — release: idempotent, rollover-aware
# ---------------------------------------------------------------------------

class TestReleaseReservationIdempotent(_SqliteServicerTest):
    """D3: a release decrements BOTH counters by the ledger row's stored
    amounts exactly once; D5: pages only while the window is current."""

    def _reserve(self, reservation_id, size=1000):
        from quota import reserve_quota
        with db_session(self.engine) as session:
            error = reserve_quota(
                session, "u1", "free", size, reservation_id=reservation_id
            )
        self.assertIsNone(error)

    def test_double_release_decrements_exactly_once(self):
        from quota import release_reservation

        self._seed_quota(pages=3, total_bytes=500)
        self._reserve("r1")
        self.assertEqual(self._quota_row(), {"pages": 4, "bytes": 1500})

        with db_session(self.engine) as session:
            released = release_reservation(session, "r1")
        self.assertEqual(released, 1000)
        self.assertEqual(self._quota_row(), {"pages": 3, "bytes": 500})

        # The second release of the same reservation is a no-op — no double
        # decrement, no error.
        with db_session(self.engine) as session:
            released_again = release_reservation(session, "r1")
        self.assertIsNone(released_again)
        self.assertEqual(self._quota_row(), {"pages": 3, "bytes": 500})

    def test_release_unknown_reservation_is_noop(self):
        from quota import release_reservation

        self._seed_quota(pages=3, total_bytes=500)
        with db_session(self.engine) as session:
            self.assertIsNone(release_reservation(session, "does-not-exist"))
        self.assertEqual(self._quota_row(), {"pages": 3, "bytes": 500})

    def test_release_after_window_rolled_decrements_bytes_not_pages(self):
        """D5: the ledger row recorded the OLD window; after the window
        rolled forward, bytes are restored but pages_this_month is NOT
        decremented (that credit belonged to the old month)."""
        from models import UserQuota
        from quota import release_reservation
        from sqlalchemy import select

        self._seed_quota(pages=2, total_bytes=500)
        self._reserve("r1")  # (3, 1500); ledger window == quota window
        # Roll the window forward without the reserve-time reset — the exact
        # mismatch D5 guards against.
        with db_session(self.engine) as session:
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == "u1")
            ).scalar_one()
            quota.quota_reset_at = (
                datetime.now(UTC).replace(tzinfo=None) + timedelta(days=60)
            )

        with db_session(self.engine) as session:
            released = release_reservation(session, "r1")

        self.assertEqual(released, 1000)
        row = self._quota_row()
        self.assertEqual(row["bytes"], 500)   # bytes always restored
        self.assertEqual(row["pages"], 3)     # pages NOT decremented

    def test_release_after_monthly_rollover_releases_bytes_only(self):
        """D5 end to end: the quota_reset_at actually rolls past (window in
        the past at release time) — _locked_quota resets the page counter and
        the release restores bytes without touching the new window's count."""
        from quota import release_reservation

        self._seed_quota(pages=2, total_bytes=500)
        self._reserve("r1")  # (3, 1500)
        with db_session(self.engine) as session:
            from models import UserQuota
            from sqlalchemy import select
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == "u1")
            ).scalar_one()
            quota.quota_reset_at = (
                datetime.now(UTC).replace(tzinfo=None) - timedelta(days=1)
            )

        with db_session(self.engine) as session:
            release_reservation(session, "r1")

        # Rollover reset pages to 0; the release must not decrement further
        # (ledger window != the rolled window) — bytes restored.
        self.assertEqual(self._quota_row(), {"pages": 0, "bytes": 500})


# ---------------------------------------------------------------------------
# D6 — stale-reservation sweeper
# ---------------------------------------------------------------------------

class TestStaleReservationSweeper(_SqliteServicerTest):
    """D6: SweepStaleReservations releases stale rows (counters restored, R2
    prefix deleted, per-row WARNING logged) and leaves fresh rows alone; one
    row's failure never stops the sweep (D11)."""

    def _sweep(self, **overrides):
        request = archive_pb2.SweepStaleReservationsRequest(**overrides)
        return ArchiveServicer().SweepStaleReservations(request, _FakeContext())

    def test_sweeper_releases_stale_row_and_leaves_fresh_row(self):
        self._seed_quota(pages=0, total_bytes=0)
        self._insert_reservation("u1", "stale1", 1000, age_seconds=3600)
        self._insert_reservation("u1", "fresh1", 2000, age_seconds=0)
        self._bump_quota("u1", pages=2, total_bytes=3000)

        resp = self._sweep(stale_after_seconds=1800, limit=100)

        self.assertEqual(resp.released, 1)
        self.assertEqual(resp.bytes_released, 1000)
        self.assertEqual(list(resp.errors), [])
        self.assertEqual(self._quota_row(), {"pages": 1, "bytes": 2000})
        self.assertIsNone(self._ledger_row("stale1"))
        self.assertIsNotNone(self._ledger_row("fresh1"))
        # The released row's R2 prefix was cleaned best-effort (derivable
        # from the row alone — the id IS the ingest's page id, D3).
        self.r2.delete_prefix.assert_called_once_with("u1/stale1/")

    def test_sweeper_defaults_cover_the_documented_values(self):
        """stale_after_seconds=0 means the service default (1800 s): a 1 h
        old row is stale, a 10 s old row is not."""
        self._seed_quota(pages=0, total_bytes=0)
        self._insert_reservation("u1", "old1", 1000, age_seconds=3600)
        self._insert_reservation("u1", "new1", 500, age_seconds=10)
        self._bump_quota("u1", pages=2, total_bytes=1500)

        resp = self._sweep()  # zeros → service defaults

        self.assertEqual(resp.released, 1)
        self.assertEqual(resp.bytes_released, 1000)
        self.assertEqual(self._ledger_rows(), ["new1"])

    def test_sweeper_continues_after_row_failure(self):
        from quota import release_reservation as real_release

        self._seed_quota(pages=0, total_bytes=0)
        self._insert_reservation("u1", "stale1", 1000, age_seconds=3600)
        self._insert_reservation("u1", "stale2", 500, age_seconds=3500)
        self._bump_quota("u1", pages=2, total_bytes=1500)

        attempts = {"n": 0}

        def _flaky_release(session, reservation_id):
            # First row's release fails (D11); the second does the real one.
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("db down")
            return real_release(session, reservation_id)

        with patch("servicer.release_reservation",
                   side_effect=_flaky_release):
            resp = self._sweep(stale_after_seconds=1800, limit=100)

        # One row's failure did not stop the sweep (D11): the other row was
        # released and the failure was reported.
        self.assertEqual(resp.released, 1)
        self.assertEqual(resp.bytes_released, 500)
        self.assertEqual(len(resp.errors), 1)
        self.assertIn("stale1", resp.errors[0])
        # The failed row's ledger entry survives for the next pass; the
        # released row is gone and only its counters were restored.
        self.assertIsNotNone(self._ledger_row("stale1"))
        self.assertIsNone(self._ledger_row("stale2"))
        self.assertEqual(self._quota_row(), {"pages": 1, "bytes": 1000})

    def test_sweeper_logs_per_row_warning(self):
        self._seed_quota(pages=0, total_bytes=0)
        self._insert_reservation("u1", "stale1", 1000, age_seconds=3600)
        self._bump_quota("u1", pages=1, total_bytes=1000)

        with self.assertLogs("servicer", level="WARNING") as captured:
            self._sweep(stale_after_seconds=1800, limit=100)

        line = "\n".join(captured.output)
        self.assertIn("quota_reservation_swept", line)
        self.assertIn("stale1", line)
        self.assertIn("(user u1)", line)         # 8-char user prefix
        self.assertIn("1000 bytes", line)


# ---------------------------------------------------------------------------
# D3/D6 — confirm after the sweeper released: ABORTED, no double action
# ---------------------------------------------------------------------------

class TestConfirmAfterSweepAborted(_SqliteServicerTest):
    """D3: a confirm whose reservation the sweeper already released returns
    ABORTED ("reservation expired") — no page row, no second decrement, and
    the refunding envelope never fires (the return inside the try never hits
    the except)."""

    def test_confirm_after_sweep_returns_aborted(self):
        from models import QuotaReservation

        self._seed_quota(pages=5, total_bytes=1000)
        svc = ArchiveServicer()
        real_sanitise = servicer.sanitise_and_rewrite
        sweep_summaries = []

        def _sweep_mid_ingest(html, asset_map):
            rewritten, _title, preview, body = real_sanitise(html, asset_map)
            # The sweeper's engine (reclaim_reservations backs the RPC, D6)
            # with an "everything is stale" cutoff: releases THIS ingest's
            # own reservation between its reserve and its confirm — exactly
            # what a 30-min sweeper pass does to a wedged ingest.
            sweep_summaries.append(svc.reclaim_reservations(
                QuotaReservation.created_at
                < datetime.now(UTC).replace(tzinfo=None),
            ))
            return rewritten, _title, preview, body

        with patch("servicer.sanitise_and_rewrite",
                   side_effect=_sweep_mid_ingest):
            ctx = _FakeContext()
            resp = svc.IngestPage(_build_ingest_request(), ctx)

        # The sweep released exactly the ingest's own reservation.
        self.assertEqual(sweep_summaries[0]["released"], 1)
        self.assertFalse(resp.success)
        self.assertEqual(ctx._code, grpc.StatusCode.ABORTED)
        self.assertIn("reservation expired", ctx._details)
        # No page row, no ledger row, counters unchanged (the sweep already
        # restored them — the abort path must not decrement again).
        self.assertEqual(self._page_count(), 0)
        self.assertEqual(self._ledger_rows(), [])
        self.assertEqual(self._quota_row(), {"pages": 5, "bytes": 1000})
        # The attempt's R2 prefix was cleaned (sweep and/or abort path).
        prefixes = [c.args[0] for c in self.r2.delete_prefix.call_args_list]
        self.assertRegex(prefixes[0], r"^u1/[0-9a-f-]{36}/?$")


# ---------------------------------------------------------------------------
# D6 — boot reclaim (main.boot_reclaim, gated by RESERVATION_BOOT_RECLAIM)
# ---------------------------------------------------------------------------

class TestBootReclaim(_SqliteServicerTest):
    """D6: before serving traffic, every ledger row carrying a FOREIGN
    instance_id (a dead process's pending reservation) is released; the
    RESERVATION_BOOT_RECLAIM=false gate skips the reclaim entirely."""

    def _seed_two_rows(self, svc):
        self._seed_quota(pages=2, total_bytes=500)
        self._insert_reservation(
            "u1", "r-foreign", 1000, instance_id="dead-instance",
            age_seconds=3600,
        )
        self._insert_reservation(
            "u1", "r-own", 2000, instance_id=svc.instance_id, age_seconds=10,
        )
        self._bump_quota("u1", pages=4, total_bytes=3500)

    def test_boot_reclaim_releases_foreign_rows_only(self):
        import main  # archive-service entry point (dev config passes)

        svc = ArchiveServicer()
        self._seed_two_rows(svc)

        summary = main.boot_reclaim(svc)

        self.assertEqual(summary["released"], 1)
        self.assertEqual(summary["bytes_released"], 1000)
        self.assertEqual(list(summary["errors"]), [])
        self.assertEqual(self._quota_row(), {"pages": 3, "bytes": 2500})
        self.assertIsNone(self._ledger_row("r-foreign"))
        self.assertIsNotNone(self._ledger_row("r-own"))
        self.r2.delete_prefix.assert_called_once_with("u1/r-foreign/")

    def test_boot_reclaim_disabled_by_flag(self):
        import main

        svc = ArchiveServicer()
        self._seed_two_rows(svc)

        with patch.dict(os.environ, {"RESERVATION_BOOT_RECLAIM": "false"}):
            summary = main.boot_reclaim(svc)

        self.assertIsNone(summary)
        self.assertEqual(self._quota_row(), {"pages": 4, "bytes": 3500})
        self.assertEqual(sorted(self._ledger_rows()), ["r-foreign", "r-own"])
        self.r2.delete_prefix.assert_not_called()

    def test_boot_reclaim_enabled_by_flag(self):
        import main

        svc = ArchiveServicer()
        self._seed_two_rows(svc)

        with patch.dict(os.environ, {"RESERVATION_BOOT_RECLAIM": "true"}):
            summary = main.boot_reclaim(svc)

        self.assertEqual(summary["released"], 1)


# ---------------------------------------------------------------------------
# D9 — graceful shutdown drain + shutdown release
# ---------------------------------------------------------------------------

class TestShutdownDrain(_SqliteServicerTest):
    """D9: a running ingest completes within the grace period (graceful
    drain, reservation confirmed); a reservation still pending after the
    grace period is released with R2 cleanup before exit. A REAL in-process
    gRPC server drives the drain semantics (no signal simulation needed)."""

    def setUp(self):
        super().setUp()
        # The entry-point module under test: its release helper runs after
        # every drain, exactly like main.serve()'s shutdown flow.
        import main
        self._main = main
        self._server = None
        # A real FILE DB: the client thread and the gRPC handler threads
        # must share one database (in-memory SQLite is per-thread — see
        # TestIngestRace in test_archive.py).
        self._tmp = tempfile.TemporaryDirectory(prefix="pp-archive-drain-")
        self.addCleanup(self._tmp.cleanup)
        from sqlalchemy import create_engine as ce
        self.engine = ce(f"sqlite:///{self._tmp.name}/drain.db")
        Base.metadata.create_all(self.engine)
        # Re-bind servicer.get_engine: the base class patch captured the
        # per-thread in-memory engine; threads must get THIS engine.
        engine_patcher = patch("servicer.get_engine", return_value=self.engine)
        engine_patcher.start()
        self.addCleanup(engine_patcher.stop)

    def _start_server(self, svc):
        """Bind a REAL in-process gRPC server on an ephemeral port."""
        server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
        archive_pb2_grpc.add_ArchiveServiceServicer_to_server(svc, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        self._server = server
        self.addCleanup(server.stop, 0)
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        grpc.channel_ready_future(channel).result(timeout=5)
        self.addCleanup(channel.close)
        return archive_pb2_grpc.ArchiveServiceStub(channel)

    def _ingest_blocked_at_sanitise(self, svc, entered, resume):
        """Patch sanitise_and_rewrite so the ingest reserves, then blocks
        mid-flight until ``resume`` is set (simulating a slow ingest)."""
        real_sanitise = servicer.sanitise_and_rewrite

        def _blocking(html, asset_map):
            entered.set()
            resume.wait(timeout=30)
            return real_sanitise(html, asset_map)

        return patch("servicer.sanitise_and_rewrite", side_effect=_blocking)

    def test_running_ingest_completes_within_grace(self):
        svc = ArchiveServicer()
        self._seed_quota(pages=1, total_bytes=500)
        stub = self._start_server(svc)

        entered = threading.Event()
        resume = threading.Event()
        result = {}

        def _push():
            try:
                result["resp"] = stub.IngestPage(
                    _build_ingest_request(), timeout=15
                )
            except grpc.RpcError as exc:
                result["error"] = exc

        with self._ingest_blocked_at_sanitise(svc, entered, resume):
            worker = threading.Thread(target=_push)
            worker.start()
            self.assertTrue(entered.wait(timeout=5))  # reserve committed

            # The drain starts while the ingest is in flight; the ingest
            # then finishes inside the grace period (like production, where
            # in-flight ingests get up to SHUTDOWN_GRACE_SECONDS).
            terminated = self._server.stop(grace=10)
            resume.set()
            terminated.wait(timeout=15)
            summary = self._main.release_own_reservations(svc)
            worker.join(timeout=15)

        self.assertNotIn("error", result, f"ingest failed: {result.get('error')}")
        self.assertTrue(result["resp"].success)
        # The reservation was CONFIRMED (page row + ledger row deleted), so
        # the shutdown release finds nothing of ours left to release.
        self.assertEqual(self._page_count(), 1)
        self.assertEqual(self._ledger_rows(), [])
        self.assertEqual(summary["released"], 0)
        self.assertEqual(
            self._quota_row(), {"pages": 2, "bytes": 500 + HTML_LEN}
        )

    def test_drain_and_release_running_ingest_completes(self):
        """main.drain_and_release itself: stop(grace) → wait → release — the
        in-flight ingest finishes inside the grace period and the release
        finds nothing left of ours (it was confirmed)."""
        svc = ArchiveServicer()
        self._seed_quota(pages=1, total_bytes=500)
        stub = self._start_server(svc)

        entered = threading.Event()
        resume = threading.Event()
        result = {}

        def _push():
            try:
                result["resp"] = stub.IngestPage(
                    _build_ingest_request(), timeout=15
                )
            except grpc.RpcError as exc:
                result["error"] = exc

        def _drain():
            result["summary"] = self._main.drain_and_release(
                self._server, svc, grace_seconds=10
            )

        with self._ingest_blocked_at_sanitise(svc, entered, resume):
            worker = threading.Thread(target=_push)
            worker.start()
            self.assertTrue(entered.wait(timeout=5))  # reserve committed

            drainer = threading.Thread(target=_drain)
            drainer.start()
            # In-flight RPCs get the full grace period to finish.
            resume.set()
            worker.join(timeout=15)
            drainer.join(timeout=15)

        self.assertTrue(result["resp"].success)
        self.assertEqual(result["summary"]["released"], 0)
        self.assertEqual(self._page_count(), 1)
        self.assertEqual(self._ledger_rows(), [])

    def test_reservation_pending_after_grace_is_released(self):
        svc = ArchiveServicer()
        self._seed_quota(pages=2, total_bytes=500)
        stub = self._start_server(svc)

        entered = threading.Event()
        resume = threading.Event()  # never set: the ingest is cut off
        result = {}

        def _push():
            try:
                result["resp"] = stub.IngestPage(
                    _build_ingest_request(), timeout=15
                )
            except grpc.RpcError as exc:
                result["error"] = exc

        # The blocked handler finishes only via the cleanup below; its
        # confirm then hits the expired path (no page row, no decrement).
        self.addCleanup(resume.set)

        with self._ingest_blocked_at_sanitise(svc, entered, resume):
            worker = threading.Thread(target=_push)
            worker.start()
            self.assertTrue(entered.wait(timeout=5))  # reserve committed

            # The grace period expires with the ingest still blocked: the
            # server terminates, the reservation is still pending — the
            # shutdown release must restore the counters (D9).
            terminated = self._server.stop(grace=0.3)
            terminated.wait(timeout=5)
            summary = self._main.release_own_reservations(svc)
            worker.join(timeout=15)

        # The client saw the drain (a gRPC error), the page row was never
        # inserted and the counters are back to their pre-reserve values.
        self.assertIn("error", result)
        self.assertEqual(self._page_count(), 0)
        self.assertEqual(self._ledger_rows(), [])
        self.assertEqual(summary["released"], 1)
        self.assertEqual(summary["bytes_released"], HTML_LEN)
        self.assertEqual(self._quota_row(), {"pages": 2, "bytes": 500})
        # The dead attempt's R2 prefix was cleaned best-effort.
        prefixes = [c.args[0] for c in self.r2.delete_prefix.call_args_list]
        self.assertRegex(prefixes[0], r"^u1/[0-9a-f-]{36}/$")


# ---------------------------------------------------------------------------
# 2.7 — the archive-maintenance sidecar's sweep job
# ---------------------------------------------------------------------------

class TestSidecarSweepJob(unittest.TestCase):
    """The sidecar's third job calls SweepStaleReservations with the
    configured staleness threshold and absorbs RPC errors (log + re-dial
    pattern — the job returns False so main() re-dials the channel)."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "archive_maintenance_loop", _LOOP_PATH
        )
        cls.loop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.loop)

    def test_sweep_job_calls_rpc_and_logs_summary(self):
        stub = MagicMock()
        stub.SweepStaleReservations.return_value = SimpleNamespace(
            released=2, bytes_released=3000, errors=["stale1: db down"],
        )

        with self.assertLogs("archive-maintenance", level="INFO") as captured:
            self.assertTrue(self.loop.sweep_stale_reservations(stub))

        req = stub.SweepStaleReservations.call_args.args[0]
        self.assertEqual(
            req.stale_after_seconds, self.loop.RESERVATION_STALE_SECONDS
        )
        line = "\n".join(captured.output)
        self.assertIn("SweepStaleReservations: released=2", line)
        self.assertIn("bytes_released=3000", line)
        self.assertIn("stale1: db down", line)

    def test_sweep_job_absorbs_rpc_errors(self):
        class _FakeRpcError(grpc.RpcError):
            def code(self):
                return grpc.StatusCode.UNAVAILABLE

            def details(self):
                return "transport closing"

        stub = MagicMock()
        stub.SweepStaleReservations.side_effect = _FakeRpcError()

        with self.assertLogs("archive-maintenance", level="ERROR"):
            self.assertFalse(self.loop.sweep_stale_reservations(stub))


if __name__ == "__main__":
    unittest.main()
