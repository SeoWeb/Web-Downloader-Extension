"""One-off quota drift repair script (fix-quota-meter-drift D10, tasks 4.1–4.3).

Covers the quota-drift-repair spec scenarios: the dry run reports every
drifting user and writes nothing; the script refuses to run without the
``quota_reservations`` ledger; ``--apply`` lowers leaked counters to the
recomputed expected values (stored pages + pending reservations) per user
under lock; pending reservation bytes/pages survive the repair; under-counted
rows are not raised without ``--allow-increase``; a second run is a no-op;
and a missing/stale backup blocks apply.

The script is loaded by path (it lives in scripts/prod/, outside the service
packages) and runs in-process against real SQLite file databases built with
the archive-service models — the same engine conventions as test_quota_drift.
Two subprocess tests pin the real CLI: the documented runbook invocation
(``python - < script``, stdin execution) and a non-zero exit code path.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# ---------------------------------------------------------------------------
# Shared per-service module names (same contract as test_quota_drift.py — see
# the note there and tests/conftest.py): register this suite's copies under a
# unique alias so combined multi-suite pytest runs stay isolated. The repair
# script's own `import models` reuses the registered module (never re-imports
# it), so the tables created below are the tables the script reads.
# ---------------------------------------------------------------------------
_PP_ALIAS = "_ppsvc_archive-service_"
if _PP_ALIAS + "models" not in sys.modules:
    for _name in ("models", "servicer", "quota", "page_processor"):
        sys.modules.pop(_name, None)

import models  # -- register ORM tables on Base.metadata before create_all
from db import Base, db_session

for _name in ("models",):
    sys.modules[_PP_ALIAS + _name] = sys.modules[_name]

_REPO_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
)
_SCRIPT_PATH = os.path.join(_REPO_ROOT, "scripts", "prod", "repair-quota-drift.py")


def _load_script():
    spec = importlib.util.spec_from_file_location("_repair_quota_drift", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RQD = _load_script()  # the script's `import models` reused the aliased module above


def _naive_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt


# ---------------------------------------------------------------------------
# Pure-logic unit tests (no database)
# ---------------------------------------------------------------------------


class TestWindowMath(unittest.TestCase):
    """D10: the current window opens at quota_reset_at - 30 days."""

    def test_window_start_is_reset_minus_30_days(self):
        reset = datetime(2026, 12, 31, 12, 0, 0)
        self.assertEqual(RQD.window_start(reset), datetime(2026, 12, 1, 12, 0, 0))

    def test_window_constant_is_30_days(self):
        self.assertEqual(RQD.WINDOW_DAYS, 30)
        reset = datetime(2026, 3, 15, 0, 0)
        self.assertEqual(
            RQD.window_start(reset), reset - timedelta(days=RQD.WINDOW_DAYS)
        )


class TestExpectedTotals(unittest.TestCase):
    """D10 formula: stored + pending reservations, with the window split."""

    def test_bytes_count_all_stored_pages_plus_all_reservations(self):
        usage = {
            "stored_bytes": 7000,   # SUM(pages.size_bytes) — not windowed
            "reserved_bytes": 3000,  # ALL pending reservations (total_bytes is
            "window_pages": 2,       #  not windowed, D5)
            "reserved_pages": 1,
        }
        self.assertEqual(
            RQD.expected_totals(usage), {"expected_bytes": 10000, "expected_pages": 3}
        )

    def test_pages_count_window_pages_plus_current_window_reservations(self):
        usage = {"stored_bytes": 10**9, "reserved_bytes": 0, "window_pages": 4,
                 "reserved_pages": 2}
        self.assertEqual(RQD.expected_totals(usage)["expected_pages"], 6)


class TestDetectDrift(unittest.TestCase):
    """Meter vs expected per counter; positive delta = leak, negative = under-count."""

    def test_no_drift_returns_none(self):
        self.assertIsNone(RQD.detect_drift(100, 3, 100, 3))

    def test_leak_on_both_counters(self):
        drift = RQD.detect_drift(10000, 12, 7000, 2)
        self.assertEqual(drift["delta_bytes"], 3000)
        self.assertEqual(drift["delta_pages"], 10)
        self.assertTrue(drift["bytes_leak"] and drift["pages_leak"])
        self.assertFalse(drift["under_counted"])

    def test_under_count_flagged(self):
        drift = RQD.detect_drift(100, 5, 5000, 5)
        self.assertEqual(drift["delta_bytes"], -4900)
        self.assertTrue(drift["under_counted"])
        self.assertFalse(drift["bytes_leak"])

    def test_zero_delta_counters_do_not_flag(self):
        drift = RQD.detect_drift(7000, 2, 7000, 2)
        self.assertIsNone(drift)


class TestDecideActions(unittest.TestCase):
    """Lower-only by default (D10); raising needs --allow-increase."""

    def test_positive_deltas_lower_by_default(self):
        self.assertEqual(
            RQD.decide_actions(3000, 10, allow_increase=False),
            {"bytes": "lower", "pages": "lower"},
        )

    def test_negative_deltas_kept_without_allow_increase(self):
        self.assertEqual(
            RQD.decide_actions(-4900, -2, allow_increase=False),
            {"bytes": "keep", "pages": "keep"},
        )

    def test_negative_deltas_raise_with_allow_increase(self):
        self.assertEqual(
            RQD.decide_actions(-4900, -2, allow_increase=True),
            {"bytes": "raise", "pages": "raise"},
        )

    def test_policy_is_per_counter(self):
        # bytes leak + pages under-count: bytes lowered, pages kept (default)
        self.assertEqual(
            RQD.decide_actions(500, -3, allow_increase=False),
            {"bytes": "lower", "pages": "keep"},
        )
        self.assertEqual(
            RQD.decide_actions(500, -3, allow_increase=True),
            {"bytes": "lower", "pages": "raise"},
        )

    def test_zero_delta_is_keep(self):
        self.assertEqual(
            RQD.decide_actions(0, 0, allow_increase=True),
            {"bytes": "keep", "pages": "keep"},
        )


class TestBackupGateAndRedaction(unittest.TestCase):
    """--apply requires a backup file younger than one hour (spec: "Missing
    backup blocks apply"); DB URLs are redacted before printing."""

    def test_missing_file_is_not_fresh(self):
        self.assertFalse(RQD.backup_is_fresh("/nonexistent/nope.sql.gz"))

    def test_stale_backup_is_not_fresh(self):
        with tempfile.NamedTemporaryFile(suffix=".sql.gz") as fh:
            stale = time.time() - (RQD.BACKUP_MAX_AGE_SECONDS + 60)
            os.utime(fh.name, (stale, stale))
            self.assertFalse(RQD.backup_is_fresh(fh.name))

    def test_fresh_backup_passes(self):
        with tempfile.NamedTemporaryFile(suffix=".sql.gz") as fh:
            recent = time.time() - 600  # 10 minutes old
            os.utime(fh.name, (recent, recent))
            self.assertTrue(RQD.backup_is_fresh(fh.name))

    def test_backup_age_limit_is_one_hour(self):
        self.assertEqual(RQD.BACKUP_MAX_AGE_SECONDS, 3600)

    def test_db_url_password_redacted(self):
        url = "mysql+pymysql://pagepocket_archive:s3cret@mysql:3306/archive_db"
        self.assertEqual(
            RQD.redact_db_url(url),
            "mysql+pymysql://pagepocket_archive:***@mysql:3306/archive_db",
        )

    def test_urls_without_password_unchanged(self):
        url = "sqlite:////tmp/repairtest/drift.db"
        self.assertEqual(RQD.redact_db_url(url), url)


class TestSnapshotDoc(unittest.TestCase):
    """The pre-repair JSON snapshot carries EVERY user_quotas column and is
    valid JSON (the rollback source of truth, D10 apply step 1)."""

    def test_snapshot_holds_all_columns_and_serializes(self):
        doc = RQD.build_snapshot_doc(
            [
                {
                    "user_id": "u-1",
                    "pages_this_month": 12,
                    "total_bytes": 10000,
                    "quota_reset_at": datetime(2026, 12, 31, 0, 0, 0),
                },
                {
                    "user_id": "u-2",
                    "pages_this_month": 0,
                    "total_bytes": 0,
                    "quota_reset_at": "2027-01-01T00:00:00Z",
                },
            ],
            datetime(2026, 12, 21, 12, 0, 0),
        )
        self.assertEqual(doc["tool"], "scripts/prod/repair-quota-drift.py")
        self.assertEqual(len(doc["rows"]), 2)
        self.assertEqual(
            set(doc["rows"][0]),
            {"user_id", "pages_this_month", "total_bytes", "quota_reset_at"},
        )
        # Round-trips through JSON: datetimes ISO-ified with the Z suffix.
        payload = json.loads(json.dumps(doc))
        self.assertEqual(payload["rows"][0]["quota_reset_at"], "2026-12-31T00:00:00Z")
        self.assertEqual(payload["rows"][1]["quota_reset_at"], "2027-01-01T00:00:00Z")


class TestDryRunReportFormat(unittest.TestCase):
    """The report prints every drifting user (8-char prefix, both counters)
    plus totals, and documents the lenient window recount."""

    def _user(self, user_id, meter_b, exp_b, meter_p, exp_p, reserved_rows=0):
        drift = RQD.detect_drift(meter_b, meter_p, exp_b, exp_p)
        return {
            "user_id": user_id,
            "meter_bytes": meter_b,
            "meter_pages": meter_p,
            "expected_bytes": exp_b,
            "expected_pages": exp_p,
            "usage": {"reserved_rows": reserved_rows},
            "drift": drift,
        }

    def test_report_lists_drifting_users_totals_and_notes(self):
        users = [
            self._user("leaked-user-1", 10000, 7000, 12, 2),
            self._user("pending-user", 12000, 10000, 5, 2, reserved_rows=1),
            self._user("underc-user", 100, 5000, 1, 1),
        ]
        report = RQD.format_dry_run_report(users, checked=5, orphan_users=1,
                                           db_label="sqlite:///test.db")
        self.assertIn("DRY RUN (no writes)", report)
        # 8-char prefixes of every drifting user, and none of the clean one.
        self.assertIn("leaked-u", report)
        self.assertIn("pending-", report)
        self.assertIn("underc-u", report)
        self.assertNotIn("clean-u", report)
        # The mandated documentation: lenient window + in-flight reservations.
        self.assertIn("errs in the user's favour", report)
        self.assertIn("in-flight", report)
        # Totals + summary.
        self.assertIn("drift totals:", report)
        self.assertIn("5 user_quotas row(s) checked, 3 with drift", report)
        self.assertIn("1 user(s) with stored pages but no quota row", report)
        self.assertIn("no changes written (dry run)", report)

    def test_report_without_drift_is_explicit(self):
        report = RQD.format_dry_run_report([], checked=2, orphan_users=0,
                                           db_label="db")
        self.assertIn("no drifting users", report)
        self.assertIn("2 user_quotas row(s) checked, 0 with drift", report)


# ---------------------------------------------------------------------------
# SQLite end-to-end tests (real file DBs built from the archive-service models)
# ---------------------------------------------------------------------------

_RESET = _naive_utc(datetime.now(UTC)) + timedelta(days=10)
_OLD_ARCHIVED = _RESET - timedelta(days=40)  # outside the current window
_OLD_WINDOW_RESET = _RESET - timedelta(days=40)  # a rolled-over reservation window


class TestRepairScriptSqlite(unittest.TestCase):
    """End-to-end against a real sqlite DB (create_all — the tests have no
    alembic; the script must work with that schema as-is)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "archive.db")
        self.db_url = f"sqlite:///{self.db_path}"
        from sqlalchemy import create_engine

        self.engine = create_engine(self.db_url)
        Base.metadata.create_all(self.engine)  # ledger included — preconditions met
        self._seed()
        self.engine.dispose()

    # ---- seeding ----------------------------------------------------------

    def _seed(self):
        """Five users covering every spec scenario:

        - leaked: meter ahead of stored (the classic leak) → lowered
        - pending: leak + an IN-FLIGHT reservation → reservation survives
        - underc: meter below stored → NOT raised without --allow-increase
        - clean: meter matches (incl. an out-of-window page) → absent
        - pageunder: bytes match, pages under-counted → per-counter policy
        - rolled: pending reservation from a ROLLED-OVER window (D5)
        """
        P, Q, R = models.Page, models.UserQuota, models.QuotaReservation

        def page(pid, user, size, archived):
            return P(id=pid, user_id=user, url=f"https://x/{pid}", title=pid,
                     r2_key=f"{user}/{pid}/index.html", size_bytes=size,
                     archived_at=archived)

        with db_session(self.engine) as s:
            s.add(Q(user_id="leaked-user-1", pages_this_month=12,
                    total_bytes=10000, quota_reset_at=_RESET))
            s.add(page("p1", "leaked-user-1", 4000, _naive_utc(datetime.now(UTC)) - timedelta(days=1)))
            s.add(page("p2", "leaked-user-1", 3000, _naive_utc(datetime.now(UTC)) - timedelta(days=2)))

            s.add(Q(user_id="pending-user", pages_this_month=5,
                    total_bytes=12000, quota_reset_at=_RESET))
            s.add(page("p3", "pending-user", 7000, _naive_utc(datetime.now(UTC)) - timedelta(days=3)))
            s.add(R(id="res-1", user_id="pending-user", bytes=3000, pages=1,
                    quota_window_reset_at=_RESET, instance_id="inst-a",
                    created_at=_naive_utc(datetime.now(UTC))))

            s.add(Q(user_id="underc-user", pages_this_month=1,
                    total_bytes=100, quota_reset_at=_RESET))
            s.add(page("p4", "underc-user", 5000, _naive_utc(datetime.now(UTC)) - timedelta(days=1)))

            s.add(Q(user_id="clean-user-1", pages_this_month=3,
                    total_bytes=8000, quota_reset_at=_RESET))
            s.add(page("p5", "clean-user-1", 1000, _naive_utc(datetime.now(UTC)) - timedelta(days=1)))
            s.add(page("p6", "clean-user-1", 1000, _naive_utc(datetime.now(UTC)) - timedelta(days=2)))
            s.add(page("p7", "clean-user-1", 1000, _naive_utc(datetime.now(UTC)) - timedelta(days=3)))
            s.add(page("p8", "clean-user-1", 5000, _OLD_ARCHIVED))  # outside window

            s.add(Q(user_id="pageunder-u", pages_this_month=1,
                    total_bytes=3000, quota_reset_at=_RESET))
            s.add(page("p9", "pageunder-u", 1000, _naive_utc(datetime.now(UTC)) - timedelta(days=1)))
            s.add(page("p10", "pageunder-u", 1000, _naive_utc(datetime.now(UTC)) - timedelta(days=2)))
            s.add(page("p11", "pageunder-u", 1000, _naive_utc(datetime.now(UTC)) - timedelta(days=3)))

            s.add(Q(user_id="rolled-user", pages_this_month=3,
                    total_bytes=3000, quota_reset_at=_RESET))
            s.add(page("p12", "rolled-user", 1000, _naive_utc(datetime.now(UTC)) - timedelta(days=1)))
            s.add(page("p13", "rolled-user", 1000, _naive_utc(datetime.now(UTC)) - timedelta(days=2)))
            s.add(page("p14", "rolled-user", 1000, _naive_utc(datetime.now(UTC)) - timedelta(days=3)))
            s.add(R(id="res-old", user_id="rolled-user", bytes=1000, pages=1,
                    quota_window_reset_at=_OLD_WINDOW_RESET,  # rolled over (D5)
                    instance_id="inst-a", created_at=_naive_utc(datetime.now(UTC)) - timedelta(hours=1)))

    def _quota_rows(self):
        from sqlalchemy import create_engine
        from sqlalchemy import text as sa_text

        engine = create_engine(self.db_url)
        self.addCleanup(engine.dispose)
        with engine.connect() as conn:
            return {
                r["user_id"]: (r["pages_this_month"], r["total_bytes"])
                for r in conn.execute(
                    sa_text("SELECT user_id, pages_this_month, total_bytes "
                            "FROM user_quotas ORDER BY user_id")
                ).mappings()
            }

    def _run(self, *args):
        """In-process run; returns (exit_code, stdout, stderr)."""
        import contextlib
        import io

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = RQD.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def _fresh_backup(self):
        path = os.path.join(self._tmp.name, "backup.sql.gz")
        with open(path, "wb"):
            pass
        return path

    # ---- dry run (spec: "Dry run reports and writes nothing") -------------

    def test_dry_run_reports_drift_and_writes_nothing(self):
        before = self._quota_rows()
        code, out, _err = self._run("--db-url", self.db_url, "--dry-run")

        self.assertEqual(code, 0)
        self.assertIn("DRY RUN (no writes)", out)
        # Every drifting user appears; the clean one does not.
        for prefix in ("leaked-u", "pending-", "underc-u", "pageunde", "rolled"):
            self.assertIn(prefix, out)
        self.assertNotIn("clean-u", out)
        self.assertIn("no changes written (dry run)", out)
        self.assertEqual(self._quota_rows(), before)  # user_quotas unchanged

    def test_dry_run_deltas_are_meter_minus_expected(self):
        _code, out, _err = self._run("--db-url", self.db_url)
        # leaked: meter 10000/12 vs expected 7000/2 (stored 7000, no pending)
        self.assertRegex(out, r"leaked-u\s+9\.8 KB\s+6\.8 KB\s+2\.9 KB\s+12\s+2\s+10")
        # pending: expected bytes include the 3000-byte reservation, pages
        # include its 1 page → 10000/2 vs meter 12000/5
        self.assertRegex(out, r"pending-\s+11\.7 KB\s+9\.8 KB\s+2\.0 KB\s+5\s+2\s+3")

    def test_dry_run_counts_out_of_window_bytes_but_not_pages(self):
        """Bytes are NOT windowed (all stored pages count), the page COUNT is:
        clean-user stores 3000 in-window + 5000 out-of-window bytes and is
        NOT drifting (meter 8000/3)."""
        _code, out, _err = self._run("--db-url", self.db_url)
        self.assertNotIn("clean-u", out)

    def test_dry_run_excludes_rolled_over_reservation_from_pages(self):
        """D5: a pending reservation from a rolled-over window does not back a
        pages credit — rolled-user's expected pages stay at 3 (its meter), so
        only its bytes under-count shows up."""
        _code, out, _err = self._run("--db-url", self.db_url)
        line = next(l for l in out.splitlines() if l.startswith("rolled"))
        self.assertRegex(line, r"rolled-u\s+2\.9 KB\s+3\.9 KB\s+-1000 B\s+3\s+3\s+0")

    # ---- apply (spec: "Apply lowers leaked counters") ----------------------

    def test_apply_lowers_leaked_counters_and_snapshots_before_write(self):
        backup = self._fresh_backup()
        snapshot = os.path.join(self._tmp.name, "snap.json")
        code, out, err = self._run(
            "--db-url", self.db_url, "--apply", "--backup-file", backup,
            "--snapshot", snapshot,
        )

        self.assertEqual(code, 0)
        rows = self._quota_rows()
        # leaked: lowered to stored bytes / window page count.
        self.assertEqual(rows["leaked-user-1"], (2, 7000))
        # pending: lowered to stored + reservation (3000 bytes / 1 page kept).
        self.assertEqual(rows["pending-user"], (2, 10000))
        # Under-counted rows left unchanged by default.
        self.assertEqual(rows["underc-user"], (1, 100))
        self.assertEqual(rows["pageunder-u"], (1, 3000))
        self.assertEqual(rows["rolled-user"], (3, 3000))
        self.assertEqual(rows["clean-user-1"], (3, 8000))

        # The snapshot holds the pre-change rows (all columns) and was written
        # before the first UPDATE ("before the first UPDATE" in stderr).
        with open(snapshot, encoding="utf-8") as fh:
            doc = json.load(fh)
        self.assertEqual(
            {r["user_id"]: (r["pages_this_month"], r["total_bytes"]) for r in doc["rows"]},
            {"leaked-user-1": (12, 10000), "pending-user": (5, 12000)},
        )
        self.assertIn("before the first UPDATE", err)
        self.assertIn("totals: 2 row(s) changed", out)
        self.assertIn("13 pages reclaimed", out)

    def test_apply_preserves_pending_reservation(self):
        """Spec: "Pending reservations are preserved" — the repaired counters
        still include the in-flight reservation's bytes and page."""
        backup = self._fresh_backup()
        code, _out, _err = self._run(
            "--db-url", self.db_url, "--apply", "--backup-file", backup,
            "--snapshot", os.path.join(self._tmp.name, "s.json"),
        )
        self.assertEqual(code, 0)
        rows = self._quota_rows()
        # stored 7000 + reservation 3000 / 1 window page + 1 reservation page
        self.assertEqual(rows["pending-user"], (2, 10000))

        from sqlalchemy import create_engine, select

        engine = create_engine(self.db_url)
        self.addCleanup(engine.dispose)
        with db_session(engine) as session:
            remaining = session.execute(
                select(models.QuotaReservation).where(
                    models.QuotaReservation.id == "res-1"
                )
            ).scalars().all()
            # Read before the session closes (commit expires instances).
            self.assertEqual(len(remaining), 1)  # the ledger row survived
            self.assertEqual(remaining[0].bytes, 3000)

    def test_apply_does_not_raise_undercount_by_default(self):
        """Spec: "Under-counted rows are not raised by default" — reported,
        left unchanged."""
        backup = self._fresh_backup()
        code, out, _err = self._run(
            "--db-url", self.db_url, "--apply", "--backup-file", backup,
            "--snapshot", os.path.join(self._tmp.name, "s.json"),
        )
        self.assertEqual(code, 0)
        rows = self._quota_rows()
        self.assertEqual(rows["underc-user"], (1, 100))       # unchanged
        self.assertEqual(rows["pageunder-u"], (1, 3000))      # unchanged
        self.assertEqual(rows["rolled-user"], (3, 3000))      # unchanged
        self.assertIn("6 user_quotas row(s) checked, 5 with drift, 2 row(s) to change", out)

    def test_apply_allow_increase_raises_undercounted_rows(self):
        backup = self._fresh_backup()
        code, _out, _err = self._run(
            "--db-url", self.db_url, "--apply", "--allow-increase",
            "--backup-file", backup,
            "--snapshot", os.path.join(self._tmp.name, "s.json"),
        )
        self.assertEqual(code, 0)
        rows = self._quota_rows()
        self.assertEqual(rows["underc-user"], (1, 5000))      # bytes raised
        self.assertEqual(rows["pageunder-u"], (3, 3000))      # pages raised
        self.assertEqual(rows["rolled-user"], (3, 4000))      # bytes raised
        self.assertEqual(rows["leaked-user-1"], (2, 7000))    # still lowered
        self.assertEqual(rows["clean-user-1"], (3, 8000))     # still untouched

    def test_second_apply_is_a_noop(self):
        """Spec: "Second run is a no-op" — zero drifting users, no writes, no
        snapshot (nothing is about to change)."""
        backup = self._fresh_backup()
        snapshot = os.path.join(self._tmp.name, "snap.json")
        first, _o, _e = self._run(
            "--db-url", self.db_url, "--apply", "--backup-file", backup,
            "--snapshot", snapshot,
        )
        self.assertEqual(first, 0)
        after_first = self._quota_rows()

        second, out, _err = self._run(
            "--db-url", self.db_url, "--apply", "--backup-file", backup,
            "--snapshot", snapshot + ".2",
        )
        self.assertEqual(second, 0)
        self.assertIn("no drifting rows to repair", out)
        self.assertFalse(os.path.exists(snapshot + ".2"))
        self.assertEqual(self._quota_rows(), after_first)

    def test_apply_stdout_snapshot_mode_is_valid_json(self):
        """Without --snapshot the JSON snapshot goes to stdout (the human
        summary moves to stderr) — parseable capture stays possible."""
        import contextlib
        import io

        backup = self._fresh_backup()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = RQD.main([
                "--db-url", self.db_url, "--apply", "--backup-file", backup,
            ])
        self.assertEqual(code, 0)
        doc = json.loads(out.getvalue())
        self.assertEqual(
            {r["user_id"] for r in doc["rows"]},
            {"leaked-user-1", "pending-user"},
        )
        self.assertIn("totals:", err.getvalue())

    # ---- gates (spec: "Refuses to run without the ledger" / "Missing
    #      backup blocks apply") --------------------------------------------

    def _make_db_without_ledger(self):
        """A DB with user_quotas only — the ledger (alembic 004) missing."""
        path = os.path.join(self._tmp.name, "no_ledger.db")
        from sqlalchemy import create_engine

        engine = create_engine(f"sqlite:///{path}")
        self.addCleanup(engine.dispose)
        models.UserQuota.__table__.create(engine)
        with db_session(engine) as session:
            session.add(models.UserQuota(user_id="u-1", pages_this_month=9,
                                         total_bytes=9999,
                                         quota_reset_at=_RESET))
        return path

    def test_missing_ledger_refuses_in_process(self):
        path = self._make_db_without_ledger()
        code, out, err = self._run("--db-url", f"sqlite:///{path}")
        self.assertEqual(code, RQD.EXIT_PRECONDITION)
        self.assertEqual(out, "")  # no report at all
        self.assertIn("quota_reservations", err)
        self.assertIn("ledger", err)
        # user_quotas untouched.
        from sqlalchemy import create_engine
        from sqlalchemy import text as sa_text

        engine = create_engine(f"sqlite:///{path}")
        self.addCleanup(engine.dispose)
        with engine.connect() as conn:
            row = conn.execute(
                sa_text("SELECT pages_this_month, total_bytes FROM user_quotas")
            ).one()
        self.assertEqual((row[0], row[1]), (9, 9999))

    def test_missing_ledger_refuses_apply_too(self):
        path = self._make_db_without_ledger()
        code, _out, _err = self._run(
            "--db-url", f"sqlite:///{path}", "--apply", "--skip-backup-check", "--yes",
        )
        self.assertEqual(code, RQD.EXIT_PRECONDITION)

    def test_apply_without_backup_file_refuses(self):
        code, _out, err = self._run("--db-url", self.db_url, "--apply")
        self.assertEqual(code, RQD.EXIT_PRECONDITION)
        self.assertIn("--backup-file", err)

    def test_apply_with_missing_backup_file_refuses(self):
        code, _out, err = self._run(
            "--db-url", self.db_url, "--apply", "--backup-file", "/nonexistent.sql.gz",
        )
        self.assertEqual(code, RQD.EXIT_PRECONDITION)
        self.assertIn("missing or older", err)

    def test_apply_with_stale_backup_file_refuses(self):
        stale = os.path.join(self._tmp.name, "stale.sql.gz")
        with open(stale, "wb"):
            pass
        old = time.time() - (RQD.BACKUP_MAX_AGE_SECONDS + 60)
        os.utime(stale, (old, old))
        code, _out, err = self._run(
            "--db-url", self.db_url, "--apply", "--backup-file", stale,
        )
        self.assertEqual(code, RQD.EXIT_PRECONDITION)
        self.assertIn("missing or older", err)

    def test_skip_backup_check_requires_yes(self):
        """--skip-backup-check alone is rejected; it needs the second explicit
        confirmation flag (no interactive prompt on purpose — stdin is the
        piped script itself)."""
        with self.assertRaises(SystemExit) as caught:
            RQD.main([
                "--db-url", self.db_url, "--apply", "--skip-backup-check",
            ])
        self.assertEqual(caught.exception.code, 2)

    def test_skip_backup_check_with_yes_proceeds(self):
        code, out, _err = self._run(
            "--db-url", self.db_url, "--apply", "--skip-backup-check", "--yes",
            "--snapshot", os.path.join(self._tmp.name, "s.json"),
        )
        self.assertEqual(code, 0)
        self.assertIn("totals: 2 row(s) changed", out)

    def test_apply_and_dry_run_are_mutually_exclusive(self):
        with self.assertRaises(SystemExit) as caught:
            RQD.main(["--db-url", self.db_url, "--apply", "--dry-run"])
        self.assertEqual(caught.exception.code, 2)

    # ---- real subprocess / CLI paths ---------------------------------------

    def test_subprocess_dry_run_end_to_end(self):
        """The exact CLI shape from the runbook (minus docker): the script
        runs standalone with --db-url against a file DB."""
        result = subprocess.run(
            [sys.executable, _SCRIPT_PATH, "--db-url", self.db_url, "--dry-run"],
            capture_output=True,
            text=True,
            check=False,  # return code asserted below (this one expects 0)
            cwd=self._tmp.name,  # import strategy must not depend on cwd
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("== repair-quota-drift", result.stdout)
        self.assertIn("no changes written (dry run)", result.stdout)

    def test_subprocess_missing_ledger_exit_code(self):
        path = self._make_db_without_ledger()
        result = subprocess.run(
            [sys.executable, _SCRIPT_PATH, "--db-url", f"sqlite:///{path}"],
            capture_output=True,
            text=True,
            check=False,  # the non-zero exit code IS the assertion
            cwd=self._tmp.name,
            timeout=120,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")  # refuses without reporting
        self.assertIn("reservation ledger", result.stderr)

    def test_stdin_execution_from_runbook_cwds(self):
        """The documented invocation pipes the script into `python -` (the
        container has no __file__): the import strategy must resolve the
        archive-service models from BOTH documented cwds — pagepocket/
        (the compose files live there, §8b) and the repo root (design D10)."""
        for cwd in (os.path.join(_REPO_ROOT, "pagepocket"), _REPO_ROOT):
            with self.subTest(cwd=cwd):
                with open(_SCRIPT_PATH, "rb") as script:
                    result = subprocess.run(
                        [sys.executable, "-", "--db-url", self.db_url],
                        stdin=script,
                        capture_output=True,
                        text=True,
                        check=False,
                        cwd=cwd,
                        timeout=120,
                    )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("DRY RUN (no writes)", result.stdout)


if __name__ == "__main__":
    unittest.main()
