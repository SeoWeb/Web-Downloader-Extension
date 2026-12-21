"""Quota meter drift fixes (fix-quota-meter-drift tasks 1.1–1.7).

Covers the pagepocket-archive-service spec scenarios: an over-long title is
fitted to the pages.title column with the SAME fitted value in the row, in
meta.json, and in the IndexPage call; a URL over the TEXT column's byte
capacity is rejected with INVALID_ARGUMENT before anything is reserved; every
post-reserve failure (sanitisation/text extraction, R2 upload, DataError/
OperationalError at confirm/insert) releases the whole reservation and cleans
the attempt's R2 prefix; a post-commit indexing failure never refunds;
confirm_quota restores BOTH counters on either over-limit branch; DeletePage
takes the quota row lock before the page DELETE; a failed refund is
logged at ERROR with the ``quota_refund_failed`` marker; the reserve
transaction commits before the R2 upload phase (no lock held across
uploads); and the PLAN_LIMITS table matches the spec's exact values.
"""

import contextlib
import json
import os
import sys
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
import models  # noqa: F401  -- register ORM tables on Base.metadata before create_all
import servicer  # register the suite's servicer module (alias contract)
from db import Base, db_session
from servicer import ArchiveServicer

for _name in ("models", "page_processor", "quota", "servicer"):
    sys.modules[_PP_ALIAS + _name] = sys.modules[_name]

HTML = b"<html><body>Hello</body></html>"
MD = b"# Hello World\n\nSome **markdown** body."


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
    """Real SQLite DB + mocked R2/search (same style as TestPerUserIdempotency
    in test_archive.py): quota counters and page rows are readable back and
    the mocked R2 calls are inspectable."""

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

    def _page_count(self):
        from models import Page
        from sqlalchemy import func, select
        with db_session(self.engine) as session:
            return session.execute(select(func.count()).select_from(Page)).scalar()

    def _page_rows(self):
        from models import Page
        from sqlalchemy import select
        with db_session(self.engine) as session:
            rows = session.execute(select(Page)).scalars().all()
            return [
                {
                    "id": r.id,
                    "title": r.title,
                    "url": r.url,
                    "size_bytes": r.size_bytes,
                    "search_indexed": r.search_indexed,
                }
                for r in rows
            ]

    def _uploads(self):
        """Uploaded R2 objects as {key: (data, content_type)}."""
        return {
            c.args[0]: (c.args[1], c.args[2]) for c in self.r2.upload.call_args_list
        }

    def _meta(self, page_id, user_id="u1"):
        data, _ct = self._uploads()[f"{user_id}/{page_id}/meta.json"]
        return json.loads(data.decode("utf-8"))

    def _attempt_prefix(self):
        """The R2 prefix the attempt uploaded to (first upload key)."""
        return self.r2.upload.call_args_list[0].args[0].rsplit("/", 1)[0]


class TestLongTitleFitted(_SqliteServicerTest):
    """Spec scenario "Over-long title is truncated, not fatal" (D2): a title
    longer than the pages.title column is fitted, not fatal, and the SAME
    fitted value lands in the row, meta.json, and IndexPage."""

    def test_600_char_title_ingests_fitted_with_exact_counters(self):
        request_title = "  " + "T" * 600 + "  "  # strip + truncate both apply
        expected_title = "T" * 499 + "…"

        resp = ArchiveServicer().IngestPage(
            _build_ingest_request(title=request_title), _FakeContext()
        )

        self.assertTrue(resp.success)
        rows = self._page_rows()
        self.assertEqual(len(rows), 1)
        stored = rows[0]["title"]
        self.assertEqual(len(stored), 500)
        self.assertEqual(stored, expected_title)

        # The same fitted title in meta.json and in the IndexPage call.
        meta = self._meta(resp.page_id)
        self.assertEqual(meta["title"], stored)
        sent = self.search_stub.IndexPage.call_args.args[0]
        self.assertEqual(sent.title, stored)

        # Counters equal the page size / 1 page.
        self.assertEqual(
            self._quota_row(), {"pages": 1, "bytes": len(HTML)},
        )
        self.assertEqual(rows[0]["size_bytes"], len(HTML))

    def test_title_truncation_counts_characters_not_bytes(self):
        """The column is String(500) on utf8mb4 — CHARACTERS, not bytes: a
        300-char CJK title (900 UTF-8 bytes) fits without truncation."""
        cjk_title = "页" * 300

        resp = ArchiveServicer().IngestPage(
            _build_ingest_request(title=cjk_title), _FakeContext()
        )

        self.assertTrue(resp.success)
        self.assertEqual(self._page_rows()[0]["title"], cjk_title)

    def test_title_at_500_chars_kept_without_ellipsis(self):
        exact_title = "A" * 500

        resp = ArchiveServicer().IngestPage(
            _build_ingest_request(title=exact_title), _FakeContext()
        )

        self.assertTrue(resp.success)
        self.assertEqual(self._page_rows()[0]["title"], exact_title)

    def test_title_whitespace_stripped(self):
        resp = ArchiveServicer().IngestPage(
            _build_ingest_request(title="  Hello World  "), _FakeContext()
        )

        self.assertTrue(resp.success)
        self.assertEqual(self._page_rows()[0]["title"], "Hello World")


class TestOversizeUrlRejected(_SqliteServicerTest):
    """Spec scenario "Over-long URL rejected before reserve" (D2): a url over
    the TEXT column's 65,535-byte capacity is INVALID_ARGUMENT with the quota
    counters untouched and nothing uploaded."""

    def test_oversize_url_invalid_argument_counters_untouched(self):
        url = "https://example.com/" + "a" * 70_000  # > 65,535 UTF-8 bytes

        ctx = _FakeContext()
        resp = ArchiveServicer().IngestPage(
            _build_ingest_request(url=url), ctx
        )

        self.assertFalse(resp.success)
        self.assertEqual(ctx._code, grpc.StatusCode.INVALID_ARGUMENT)
        # Nothing reserved (no quota row was ever created) and nothing uploaded.
        self.assertIsNone(self._quota_row())
        self.assertEqual(self._page_count(), 0)
        self.r2.upload.assert_not_called()
        self.r2.delete_prefix.assert_not_called()

    def test_url_at_65535_bytes_accepted(self):
        url = "https://example.com/" + "a" * (65_535 - 20)  # exactly the cap
        self.assertEqual(len(url.encode("utf-8")), 65_535)

        resp = ArchiveServicer().IngestPage(
            _build_ingest_request(url=url), _FakeContext()
        )

        self.assertTrue(resp.success)
        self.assertEqual(self._page_rows()[0]["url"], url)

    def test_multibyte_url_rejected_by_bytes_not_characters(self):
        """40,000 chars but 120,000+ UTF-8 bytes — over the BYTE capacity."""
        url = "https://例え.test/" + "あ" * 40_000
        self.assertLess(len(url), 65_535)          # chars are under the cap
        self.assertGreater(len(url.encode("utf-8")), 65_535)  # bytes are over

        ctx = _FakeContext()
        resp = ArchiveServicer().IngestPage(
            _build_ingest_request(url=url), ctx
        )

        self.assertFalse(resp.success)
        self.assertEqual(ctx._code, grpc.StatusCode.INVALID_ARGUMENT)
        self.assertIsNone(self._quota_row())
        self.r2.upload.assert_not_called()


class TestSanitiseFailureRefunds(_SqliteServicerTest):
    """Spec scenario "Exception during sanitisation releases the reservation"
    (D1): the sanitise/extract phase sits inside the refunding envelope, so a
    failure returns both counters to their pre-reserve values, leaves no page
    row, and cleans up the attempt's R2 prefix."""

    def test_sanitise_failure_restores_counters_and_cleans_r2(self):
        self._seed_quota(pages=5, total_bytes=1000)

        with patch("servicer.sanitise_and_rewrite",
                   side_effect=RuntimeError("soup exploded")), \
             self.assertRaises(RuntimeError):
            ArchiveServicer().IngestPage(_build_ingest_request(), _FakeContext())

        # Both counters back to the pre-reserve values — no half-kept leak.
        self.assertEqual(self._quota_row(), {"pages": 5, "bytes": 1000})
        self.assertEqual(self._page_count(), 0)
        # The attempt's R2 prefix was deleted best-effort (nothing had been
        # uploaded yet — the prefix is the dead attempt's page id).
        self.r2.delete_prefix.assert_called_once()
        self.assertRegex(
            self.r2.delete_prefix.call_args.args[0],
            r"^u1/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        )

    def test_text_extract_failure_restores_counters_and_cleans_r2(self):
        self._seed_quota(pages=5, total_bytes=1000)
        request = _build_ingest_request(
            html_content=b"",
            content_documents=[
                archive_pb2.ContentDocument(content_format="markdown", data=MD)
            ],
        )

        with patch("servicer._text_document_extract",
                   side_effect=RuntimeError("decode exploded")), \
             self.assertRaises(RuntimeError):
            ArchiveServicer().IngestPage(request, _FakeContext())

        self.assertEqual(self._quota_row(), {"pages": 5, "bytes": 1000})
        self.assertEqual(self._page_count(), 0)
        self.r2.delete_prefix.assert_called_once()


class TestConfirmInsertFailureRefunds(_SqliteServicerTest):
    """Spec scenario "Non-integrity database error at confirm releases the
    reservation" (D1/D7): a DataError (the old long-title MySQL 1406 killer)
    or an OperationalError deadlock at confirm/insert refunds the reservation
    and deletes the attempt's R2 prefix before the error is surfaced."""

    def _assert_refunded_and_cleaned(self, pre_pages, pre_bytes):
        self.assertEqual(self._quota_row(), {"pages": pre_pages, "bytes": pre_bytes})
        self.assertEqual(self._page_count(), 0)
        # Everything the attempt uploaded was deleted best-effort.
        self.r2.delete_prefix.assert_called_once_with(self._attempt_prefix())

    def test_data_error_at_insert_refunds_and_cleans_r2(self):
        from sqlalchemy.exc import DataError

        self._seed_quota(pages=5, total_bytes=1000)
        # Simulate the production failure: a value too long for a bounded
        # column (MySQL 1406 via pymysql → SQLAlchemy DataError) raised when
        # the page row is inserted at confirm time.
        data_error = DataError(
            "INSERT INTO pages",
            {},
            Exception('(pymysql.exceptions.DataError) (1406, '
                      '"Data too long for column \'title\' at row 1")'),
        )

        with patch("servicer.Page", side_effect=data_error), \
             self.assertRaises(DataError):
            # extension_job_id="" skips the replay check's select(Page) — the
            # DataError must surface from the INSERT itself, like MySQL 1406.
            ArchiveServicer().IngestPage(
                _build_ingest_request(extension_job_id=""), _FakeContext()
            )

        self._assert_refunded_and_cleaned(5, 1000)

    def test_operational_error_at_confirm_refunds_and_cleans_r2(self):
        from sqlalchemy.exc import OperationalError

        self._seed_quota(pages=5, total_bytes=1000)
        # Simulate an InnoDB deadlock (1213) raised inside the confirm
        # transaction.
        op_error = OperationalError(
            "SELECT ... FOR UPDATE",
            {},
            Exception("(pymysql.err.OperationalError) (1213, 'Deadlock found "
                      "when trying to get lock; try restarting transaction')"),
        )

        with patch("servicer.confirm_quota", side_effect=op_error), \
             self.assertRaises(OperationalError):
            ArchiveServicer().IngestPage(_build_ingest_request(), _FakeContext())

        self._assert_refunded_and_cleaned(5, 1000)


class TestPostCommitFailureDoesNotRefund(_SqliteServicerTest):
    """D1: the finalised flag is set only after the confirm transaction
    commits, so a failure in the post-commit indexing phase must NEVER
    release the reservation — the page row already exists."""

    def test_indexing_failure_after_commit_does_not_refund(self):
        self._seed_quota(pages=2, total_bytes=500)

        with patch.object(ArchiveServicer, "_index_page_with_retry",
                          side_effect=RuntimeError("indexer exploded")), \
             self.assertRaises(RuntimeError):
            ArchiveServicer().IngestPage(_build_ingest_request(), _FakeContext())

        # The page row is committed and the reservation STAYS confirmed:
        # pre-reserve (2, 500) + this ingest (1 page, 31 bytes).
        rows = self._page_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["size_bytes"], len(HTML))
        self.assertFalse(rows[0]["search_indexed"])  # left pending for retry
        self.assertEqual(self._quota_row(), {"pages": 3, "bytes": 500 + len(HTML)})
        self.r2.delete_prefix.assert_not_called()


class TestConfirmQuotaReleasesWholeReservation(_SqliteServicerTest):
    """Spec scenarios "Confirm-time page/byte limit overrun releases the whole
    reservation" (D4): either over-limit branch decrements BOTH counters by
    the ledger row's stored amounts (fix-quota-meter-drift D3/D4), deletes the
    ledger row, and keeps the pages-first exhausted:<kind>| precedence. Real
    SQLite DB so the ledger transition is observable."""

    def _confirm_over_limit(self, seed_pages, seed_bytes, byte_kind: bool):
        """Reserve under the limits, push a counter past its limit (simulating
        a concurrent ingest consuming the budget while this one uploaded),
        then confirm against the ledger row."""
        from models import PLAN_LIMITS, UserQuota
        from quota import confirm_quota, reserve_quota
        from sqlalchemy import select

        self._seed_quota(pages=seed_pages, total_bytes=seed_bytes)
        with db_session(self.engine) as session:
            error = reserve_quota(
                session, "u1", "free", 1000, reservation_id="r-confirm",
            )
        assert error is None

        with db_session(self.engine) as session:
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == "u1")
            ).scalar_one()
            if byte_kind:
                quota.total_bytes = PLAN_LIMITS["free"]["max_bytes"] + 500
            else:
                quota.pages_this_month = PLAN_LIMITS["free"]["pages_per_month"] + 1

        with db_session(self.engine) as session:
            return confirm_quota(session, "u1", "free", "r-confirm")

    def test_confirm_over_pages_restores_both_counters(self):
        from models import PLAN_LIMITS

        # Pre-reserve (49, 400): the reserve itself must succeed.
        result = self._confirm_over_limit(
            seed_pages=PLAN_LIMITS["free"]["pages_per_month"] - 1,
            seed_bytes=400,
            byte_kind=False,
        )

        self.assertEqual(result, "exhausted:quota|Monthly page limit reached")
        # The WHOLE reservation released: our +1 page AND its 1000 bytes are
        # both gone (the concurrent ingest's +1 page stays).
        self.assertEqual(self._quota_row(), {"pages": 50, "bytes": 400})
        # The ledger row is gone — the reservation no longer exists.
        self.assertIsNone(self._ledger_row("r-confirm"))

    def test_confirm_over_bytes_restores_both_counters(self):
        from models import PLAN_LIMITS

        max_bytes = PLAN_LIMITS["free"]["max_bytes"]
        # Pre-reserve (10, max - 1000): the reserve itself must succeed.
        result = self._confirm_over_limit(
            seed_pages=10,
            seed_bytes=max_bytes - 1000,
            byte_kind=True,
        )

        self.assertEqual(result, "exhausted:size|Storage limit reached")
        self.assertEqual(self._quota_row(), {"pages": 10, "bytes": max_bytes - 500})
        self.assertIsNone(self._ledger_row("r-confirm"))

    def _ledger_row(self, reservation_id):
        from models import QuotaReservation
        from sqlalchemy import select
        with db_session(self.engine) as session:
            return session.execute(
                select(QuotaReservation).where(
                    QuotaReservation.id == reservation_id
                )
            ).scalar_one_or_none()


class TestDeletePageLockOrder(_SqliteServicerTest):
    """Spec scenario "Quota row locked before page row" (D7): DeletePage
    issues the user_quotas FOR UPDATE select before the pages DELETE is
    flushed — captured as executed-statement order via the
    before_cursor_execute event."""

    def test_quota_lock_issued_before_page_delete(self):
        from models import Page, UserQuota
        from sqlalchemy import event

        with db_session(self.engine) as session:
            session.add(Page(id="p1", user_id="u1", url="https://example.com",
                             title="t", r2_key="u1/p1/index.html",
                             size_bytes=1234))
            session.add(UserQuota(
                user_id="u1", pages_this_month=2, total_bytes=10000,
                quota_reset_at=datetime.now(UTC).replace(tzinfo=None)
                + timedelta(days=30),
            ))

        captured = []  # (sql text, FOR UPDATE requested on the clause)

        def _capture(_conn, _cursor, statement, _parameters, context, _executemany):
            clause = getattr(getattr(context, "compiled", None), "statement", None)
            for_update = getattr(clause, "_for_update_arg", None) is not None
            captured.append((statement, for_update))

        event.listen(self.engine, "before_cursor_execute", _capture)
        self.addCleanup(event.remove, self.engine, "before_cursor_execute", _capture)

        with patch("servicer._get_share_stub", return_value=None), \
             patch("servicer._get_library_stub", return_value=None):
            resp = ArchiveServicer().DeletePage(
                archive_pb2.DeletePageRequest(page_id="p1", user_id="u1"),
                _FakeContext(),
            )

        self.assertTrue(resp.success)

        quota_selects = [
            (i, sql) for i, (sql, for_update) in enumerate(captured)
            if "user_quotas" in sql and sql.lstrip().upper().startswith("SELECT")
            and for_update
        ]
        page_deletes = [
            i for i, (sql, _for_update) in enumerate(captured)
            if sql.lstrip().upper().startswith("DELETE FROM PAGES")
        ]

        self.assertEqual(len(quota_selects), 1, captured)
        self.assertEqual(len(page_deletes), 1, captured)
        # The quota lock select precedes the page DELETE — the ingest
        # confirm/refund transactions lock in the same order (no deadlock).
        self.assertLess(quota_selects[0][0], page_deletes[0])

        # And the delete transaction's own effects committed.
        self.assertEqual(self._page_count(), 0)
        self.assertEqual(self._quota_row(), {"pages": 2, "bytes": 10000 - 1234})


class TestRefundFailureVisibility(_SqliteServicerTest):
    """Spec scenario "Refund failure is visible and recoverable" (D11): a
    failed release is logged at ERROR with the ``quota_refund_failed`` marker,
    the reservation id, the 8-char user prefix, and the byte amount — while
    the ingest continues its abort path (the exception is swallowed)."""

    def test_failed_refund_logs_quota_refund_failed_marker(self):
        from sqlalchemy.exc import OperationalError

        with patch("servicer.release_reservation",
                   side_effect=OperationalError("stmt", {}, Exception("db down"))), \
             patch("servicer.sanitise_and_rewrite",
                   side_effect=RuntimeError("soup exploded")), \
             self.assertLogs("servicer", level="ERROR") as captured, \
             self.assertRaises(RuntimeError):
            ArchiveServicer().IngestPage(_build_ingest_request(), _FakeContext())

        line = "\n".join(captured.output)
        self.assertIn("quota_refund_failed", line)
        # The reservation id (= the ingest's page_id) is included.
        self.assertRegex(
            line, r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        )
        # The 8-char user prefix and the byte amount are included.
        self.assertIn("(user u1, 31 bytes)", line)


class TestQuotaLockNotHeldAcrossUploads(_SqliteServicerTest):
    """Spec scenario "Quota lock not held across R2 uploads" (2.14): the
    reserve transaction commits BEFORE the R2 upload phase, so on MySQL the
    quota row's FOR UPDATE lock is never held across uploads and overlapping
    ingests cannot hit the 50 s lock-wait timeout. sqlite cannot reproduce an
    InnoDB lock wait, so this pins the structural guarantee instead: at
    upload time every session opened so far is already out of its
    transaction."""

    def test_no_open_transaction_during_r2_uploads(self):
        real_db_session = servicer.db_session
        opened: list = []

        @contextlib.contextmanager
        def tracking_db_session(engine):
            with real_db_session(engine) as session:
                opened.append(session)
                yield session

        def assert_no_open_txn(*_args, **_kwargs):
            for session in opened:
                self.assertFalse(
                    session.in_transaction(),
                    "a DB transaction is still open while R2 uploads run — "
                    "on MySQL this would hold the quota row's FOR UPDATE "
                    "lock across the upload phase (50 s lock-wait risk)",
                )
            return MagicMock()

        self.r2.upload.side_effect = assert_no_open_txn

        with patch("servicer.db_session", tracking_db_session):
            resp = ArchiveServicer().IngestPage(
                _build_ingest_request(), _FakeContext()
            )

        self.assertTrue(resp.success)
        # The upload phase actually ran (so the assertion was exercised).
        self.assertGreater(self.r2.upload.call_count, 0)


class TestPlanLimitsTable(unittest.TestCase):
    """Spec scenario "Plan limits table": the exact PLAN_LIMITS values are
    contractual — free = 50 pages/month + 500 MB, pro = 99999 + 10 GB,
    team = 99999 + 50 GB — so pin them against silent drift."""

    def test_plan_limits_match_spec(self):
        from models import PLAN_LIMITS

        self.assertEqual(PLAN_LIMITS, {
            "free": {"pages_per_month": 50, "max_bytes": 500 * 1024 * 1024},
            "pro": {"pages_per_month": 99999,
                    "max_bytes": 10 * 1024 * 1024 * 1024},
            "team": {"pages_per_month": 99999,
                     "max_bytes": 50 * 1024 * 1024 * 1024},
        })


if __name__ == "__main__":
    unittest.main()
