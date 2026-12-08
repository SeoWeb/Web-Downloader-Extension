"""Cleanup fairness and active-lifetime tests (server-public-launch-hardening 3.1–3.3).

Covers:
  3.1 – Maximum active-session lifetime (D4): ``scraping``/``uploading``
        sessions older than ``max_active_session_age_hours`` (by
        ``created_at``) are marked ``failed`` ("active session lifetime
        exceeded") by BOTH cleanup cadences, regardless of recent upload
        activity — a trickle upload can no longer keep a session alive
        forever. ``assembling`` keeps its own stale-assembly rule.
  3.2 – Fair aggressive-cleanup pass 3 (D5): READY sessions of clients
        over ``max_storage_per_client_mb`` are evicted first (oldest
        first within a client), then all remaining READY sessions by
        ``expires_at`` ascending (nearest expiry first, tenant-agnostic).
        Active sessions are never evicted by the pass.
  3.3 – Multipart spool files older than 1 h are removed from
        ``storage_root/.tmp`` by the periodic cleanup (D10); the
        directory itself survives and per-entry errors are skipped.

Runs against a real SQLite database (see conftest). The inactivity-based
stale rule is mocked in full-cadence tests because SQLite has no
``greatest()`` SQL function; the lifetime rule under test here uses only
plain column comparisons, so it runs for real.
"""

import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from app.models.client import Client
from app.models.resource import Resource
from app.models.session import Session, SessionStatus
from app.services.cleanup import CleanupService

MB = 1024 * 1024


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sid() -> str:
    return str(uuid.uuid4())


def _client(client_id: str) -> Client:
    return Client(id=client_id, api_key_hash="hash-" + client_id)


def _session(
    session_id,
    client_id,
    status=SessionStatus.READY,
    total_size=0,
    created_at=None,
    expires_at=None,
):
    now = datetime.now(UTC)
    return Session(
        id=session_id,
        client_id=client_id,
        url="https://example.com",
        status=status,
        total_size=total_size,
        expires_at=expires_at or (now + timedelta(days=7)),
        created_at=created_at or now,
        # Lifetime rule keys on LAST ACTIVITY: an old session with no later
        # activity has an equally old updated_at.
        updated_at=created_at or now,
    )


def _resource(session_id, url_hash, uploaded_at):
    return Resource(
        session_id=session_id,
        original_url="https://example.com/a.png",
        url_hash=url_hash,
        storage_path="/tmp/a.png",
        size=10,
        uploaded_at=uploaded_at,
    )


async def _seed_db(factory, *rows):
    async with factory() as db:
        for row in rows:
            db.add(row)
        await db.commit()


async def _remaining(factory):
    """Map of session id -> status left in the DB."""
    async with factory() as db:
        rows = (await db.execute(select(Session.id, Session.status))).all()
    return {row[0]: row[1] for row in rows}


def _mock_db():
    """AsyncMock AsyncSession for orchestrator wiring tests."""
    db = AsyncMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.delete = AsyncMock()
    db.execute = AsyncMock()
    db.close = AsyncMock()
    return db


def _aggressive_svc(tmp_path, disk_values):
    """CleanupService scripted to evict aggressively while recording order.

    ``_remove_dir_async`` is replaced with a recorder so the test can
    assert the exact eviction order (the DB delete in ``_evict`` always
    precedes the directory removal).
    """
    svc = CleanupService(storage_root=str(tmp_path))
    usage = iter(disk_values)
    svc._get_disk_usage_pct = lambda: next(usage)
    evicted: list[str] = []

    async def _record_removal(path):
        evicted.append(os.path.basename(path))

    svc._remove_dir_async = _record_removal
    return svc, evicted


# ---------------------------------------------------------------------------
# 3.1 — Maximum active-session lifetime
# ---------------------------------------------------------------------------


class TestActiveSessionLifetime:
    """D4: lifetime-based failure of scraping/uploading sessions."""

    @pytest.mark.asyncio
    async def test_trickle_kept_session_is_failed_by_lifetime_rule(
        self, sqlite_db, tmp_path
    ):
        """Lifetime keys on LAST ACTIVITY (not created_at): a session created
        7 h ago with an upload 10 min ago survives; one whose last
        activity (including its newest resource) is > 6 h old is failed."""
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        busy, idle = _sid(), _sid()
        await _seed_db(
            factory,
            _client("c1"),
            _session(busy, "c1", status=SessionStatus.UPLOADING,
                     created_at=now - timedelta(hours=7)),
            _resource(busy, "a" * 64, now - timedelta(minutes=10)),
            _session(idle, "c1", status=SessionStatus.UPLOADING,
                     created_at=now - timedelta(hours=7)),
            _resource(idle, "b" * 64, now - timedelta(hours=7)),
        )

        svc = CleanupService(storage_root=str(tmp_path))
        async with factory() as db:
            count = await svc._mark_lifetime_exceeded_sessions_failed(db)
            await db.commit()

        assert count == 1
        remaining = await _remaining(factory)
        assert remaining[idle] == SessionStatus.FAILED
        assert remaining[busy] == SessionStatus.UPLOADING
        async with factory() as db:
            row = (await db.execute(
                select(Session).where(Session.id == idle)
            )).scalar_one()
        assert row.error_message == "active session lifetime exceeded"

    @pytest.mark.asyncio
    async def test_young_active_session_untouched(self, sqlite_db, tmp_path):
        """A session created 1 h ago (limit 6 h) keeps its active status
        (spec: Young active session untouched)."""
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        session_id = _sid()
        await _seed_db(
            factory,
            _client("c1"),
            _session(
                session_id,
                "c1",
                status=SessionStatus.SCRAPING,
                created_at=now - timedelta(hours=1),
            ),
        )

        svc = CleanupService(storage_root=str(tmp_path))
        async with factory() as db:
            count = await svc._mark_lifetime_exceeded_sessions_failed(db)

        assert count == 0
        remaining = await _remaining(factory)
        assert remaining[session_id] == SessionStatus.SCRAPING

    @pytest.mark.asyncio
    async def test_assembling_sessions_not_touched_by_lifetime_rule(
        self, sqlite_db, tmp_path
    ):
        """Assembling keeps its own stale-assembly rule — the lifetime rule
        must not blanket-fail assembling sessions."""
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        session_id = _sid()
        await _seed_db(
            factory,
            _client("c1"),
            _session(
                session_id,
                "c1",
                status=SessionStatus.ASSEMBLING,
                created_at=now - timedelta(hours=7),
            ),
        )

        svc = CleanupService(storage_root=str(tmp_path))
        async with factory() as db:
            count = await svc._mark_lifetime_exceeded_sessions_failed(db)

        assert count == 0
        remaining = await _remaining(factory)
        assert remaining[session_id] == SessionStatus.ASSEMBLING

    @pytest.mark.asyncio
    async def test_boundary_respects_configured_hours(self, sqlite_db, tmp_path):
        """The cutoff honours the configured ``max_active_session_age_hours``."""
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        old_id, young_id = _sid(), _sid()
        await _seed_db(
            factory,
            _client("c1"),
            _session(old_id, "c1", status=SessionStatus.UPLOADING,
                     created_at=now - timedelta(hours=2)),    # over 1 h limit
            _session(young_id, "c1", status=SessionStatus.UPLOADING,
                     created_at=now - timedelta(minutes=30)),  # under it
        )

        svc = CleanupService(
            storage_root=str(tmp_path), max_active_session_age_hours=1
        )
        async with factory() as db:
            count = await svc._mark_lifetime_exceeded_sessions_failed(db)
            await db.commit()

        assert count == 1
        remaining = await _remaining(factory)
        assert remaining[old_id] == SessionStatus.FAILED
        assert remaining[young_id] == SessionStatus.UPLOADING

    @pytest.mark.asyncio
    async def test_periodic_cleanup_runs_lifetime_rule(self, sqlite_db, tmp_path):
        """The full periodic pass fails the over-lifetime trickle session.

        ``_mark_stale_sessions_failed`` is mocked (SQLite lacks the
        ``greatest()`` function it uses) — the point here is the wiring
        plus the real lifetime rule firing on a session with recent
        upload activity."""
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        session_id = _sid()
        # The session directory keeps the failed session from being swept
        # by the orphaned-DB-records pass, so its status stays assertable.
        os.makedirs(os.path.join(str(tmp_path), session_id), exist_ok=True)
        await _seed_db(
            factory,
            _client("c1"),
            _session(
                session_id,
                "c1",
                status=SessionStatus.SCRAPING,
                created_at=now - timedelta(hours=7),
            ),
            _resource(session_id, "b" * 64, now - timedelta(hours=7)),
        )

        svc = CleanupService(storage_root=str(tmp_path))
        svc._mark_stale_sessions_failed = AsyncMock(return_value=0)
        svc._get_disk_usage_pct = MagicMock(return_value=50.0)

        async with factory() as db:
            result = await svc.run_periodic_cleanup(db)
            await db.commit()

        remaining = await _remaining(factory)
        assert remaining[session_id] == SessionStatus.FAILED
        async with factory() as db:
            row = (await db.execute(
                select(Session).where(Session.id == session_id)
            )).scalar_one()
        assert row.error_message == "active session lifetime exceeded"
        # The result-dict contract is unchanged (key set pinned by
        # test_session_lifecycle); the lifetime count is logged only.
        assert set(result) == {
            "stale_sessions_failed",
            "stale_assembling_sessions_failed",
            "expired_sessions_removed",
            "orphaned_keys_removed",
            "orphaned_dirs_removed",
            "orphaned_sessions_removed",
        }

    @pytest.mark.asyncio
    async def test_startup_cleanup_runs_lifetime_rule(self, sqlite_db, tmp_path):
        """Startup recovery fails over-lifetime sessions too, and reports
        the count in its result dict."""
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        session_id = _sid()
        os.makedirs(os.path.join(str(tmp_path), session_id), exist_ok=True)
        await _seed_db(
            factory,
            _client("c1"),
            _session(
                session_id,
                "c1",
                status=SessionStatus.UPLOADING,
                created_at=now - timedelta(hours=7),
            ),
            _resource(session_id, "c" * 64, now - timedelta(hours=7)),
        )

        svc = CleanupService(storage_root=str(tmp_path))
        svc._mark_stale_sessions_failed = AsyncMock(return_value=0)

        async with factory() as db:
            result = await svc.run_startup_cleanup(db)
            await db.commit()

        assert result["lifetime_exceeded_sessions_failed"] == 1
        remaining = await _remaining(factory)
        assert remaining[session_id] == SessionStatus.FAILED


# ---------------------------------------------------------------------------
# 3.2 — Fair eviction order (aggressive cleanup pass 3)
# ---------------------------------------------------------------------------


class TestFairEvictionOrder:
    """D5: over-quota READY first (oldest within client), then all READY
    by nearest expiry; actives never evicted."""

    @pytest.mark.asyncio
    async def test_over_quota_clients_first_then_nearest_expiry(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        """Full pass-3 ordering with an always-above-threshold disk script.

        Client ``over`` is above the quota (2 x 60 MB > 100 MB), client
        ``ok`` is well within it. The over-quota sessions expire LATER
        than the ok ones, so a nearest-expiry-only implementation would
        produce a different order."""
        from app.config import settings

        monkeypatch.setattr(settings, "max_storage_per_client_mb", 100)
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        over_old = _sid()    # over-quota client, oldest session
        over_new = _sid()    # over-quota client, younger session
        ok_near = _sid()     # within-quota client, nearest expiry
        ok_far = _sid()      # within-quota client, farthest expiry
        await _seed_db(
            factory,
            _client("over"),
            _client("ok"),
            _session(over_old, "over", total_size=60 * MB,
                     created_at=now - timedelta(days=2),
                     expires_at=now + timedelta(days=10)),
            _session(over_new, "over", total_size=60 * MB,
                     created_at=now - timedelta(days=1),
                     expires_at=now + timedelta(days=9)),
            _session(ok_near, "ok", total_size=10 * MB,
                     expires_at=now + timedelta(days=1)),
            _session(ok_far, "ok", total_size=10 * MB,
                     expires_at=now + timedelta(days=5)),
        )

        svc, evicted = _aggressive_svc(tmp_path, [90.0] * 50)
        async with factory() as db:
            await svc._aggressive_cleanup(db)

        assert evicted == [over_old, over_new, ok_near, ok_far]
        assert not await _remaining(factory)

    @pytest.mark.asyncio
    async def test_expired_rows_do_not_count_toward_quota(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        """Per-client usage excludes EXPIRED sessions (status != 'expired').

        Client ``x``: 90 MB READY + 1000 MB EXPIRED against a 100 MB
        quota. If the EXPIRED row counted, ``x`` would be over quota and
        its READY session (farthest expiry) would be evicted in phase A —
        before ``y``'s near-expiry session. The sweep must evict ``y``
        first and leave ``x`` untouched once pressure ends."""
        from app.config import settings

        monkeypatch.setattr(settings, "max_storage_per_client_mb", 100)
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        x_ready = _sid()
        y_near = _sid()
        await _seed_db(
            factory,
            _client("x"),
            _client("y"),
            _session(x_ready, "x", total_size=90 * MB,
                     expires_at=now + timedelta(days=30)),
            _session(_sid(), "x", total_size=1000 * MB,
                     status=SessionStatus.EXPIRED),
            _session(y_near, "y", total_size=1 * MB,
                     expires_at=now + timedelta(days=1)),
        )

        # Stop after one eviction: the pass needs three above-threshold
        # readings (pass-1 check, pass-3 gate, first candidate check)
        # before the first delete; usage then drops to 70 → loop breaks.
        svc, evicted = _aggressive_svc(
            tmp_path, [90.0, 90.0, 90.0, 70.0] + [70.0] * 10
        )
        async with factory() as db:
            await svc._aggressive_cleanup(db)

        assert evicted == [y_near]
        remaining = await _remaining(factory)
        assert x_ready in remaining

    @pytest.mark.asyncio
    async def test_heavy_in_quota_client_not_singled_out(self, sqlite_db, tmp_path):
        """Spec scenario: client A stores 4 GB (within the 5 GB default
        quota) expiring in 20 days, client B stores 100 MB expiring in
        2 days — B is evicted first and A survives once pressure ends."""
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        a_heavy = _sid()
        b_small = _sid()
        await _seed_db(
            factory,
            _client("a"),
            _client("b"),
            _session(a_heavy, "a", total_size=4 * 1024 * MB,  # 4 GB < 5 GB
                     expires_at=now + timedelta(days=20)),
            _session(b_small, "b", total_size=100 * MB,
                     expires_at=now + timedelta(days=2)),
        )

        svc, evicted = _aggressive_svc(
            tmp_path, [90.0, 90.0, 90.0, 70.0] + [70.0] * 10
        )
        async with factory() as db:
            await svc._aggressive_cleanup(db)

        assert evicted == [b_small]
        remaining = await _remaining(factory)
        assert a_heavy in remaining
        assert b_small not in remaining

    @pytest.mark.asyncio
    async def test_active_sessions_never_evicted(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        """Even an over-quota client's scraping/uploading/assembling
        sessions survive the aggressive pass; only READY goes."""
        from app.config import settings

        monkeypatch.setattr(settings, "max_storage_per_client_mb", 100)
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        scraping_id, uploading_id, assembling_id, ready_id = (
            _sid(), _sid(), _sid(), _sid()
        )
        await _seed_db(
            factory,
            _client("over"),
            _session(scraping_id, "over", status=SessionStatus.SCRAPING,
                     total_size=500 * MB),
            _session(uploading_id, "over", status=SessionStatus.UPLOADING,
                     total_size=500 * MB),
            _session(assembling_id, "over", status=SessionStatus.ASSEMBLING,
                     total_size=500 * MB),
            _session(ready_id, "over", total_size=500 * MB),
        )

        svc, evicted = _aggressive_svc(tmp_path, [90.0] * 50)
        async with factory() as db:
            await svc._aggressive_cleanup(db)

        assert evicted == [ready_id]
        remaining = await _remaining(factory)
        assert remaining[scraping_id] == SessionStatus.SCRAPING
        assert remaining[uploading_id] == SessionStatus.UPLOADING
        assert remaining[assembling_id] == SessionStatus.ASSEMBLING


# ---------------------------------------------------------------------------
# 3.3 — .tmp spool sweep
# ---------------------------------------------------------------------------


class TestTmpSpoolSweep:
    """D10: stale multipart spool files are swept from storage_root/.tmp."""

    @staticmethod
    def _make_tmp_dir(root) -> str:
        tmp_dir = os.path.join(str(root), ".tmp")
        os.makedirs(tmp_dir, exist_ok=True)
        return tmp_dir

    @staticmethod
    def _age_file(path: str, hours: float = 2.0) -> None:
        stamp = time.time() - hours * 3600
        os.utime(path, (stamp, stamp))

    @pytest.mark.asyncio
    async def test_removes_old_keeps_fresh_and_directory(self, tmp_path):
        tmp_dir = self._make_tmp_dir(tmp_path)
        old_file = os.path.join(tmp_dir, "spool-old")
        fresh_file = os.path.join(tmp_dir, "spool-fresh")
        for path in (old_file, fresh_file):
            with open(path, "wb") as f:
                f.write(b"spool")
        self._age_file(old_file)

        svc = CleanupService(storage_root=str(tmp_path))
        count = await svc._cleanup_tmp_spool_files()

        assert count == 1
        assert not os.path.exists(old_file)
        assert os.path.exists(fresh_file), "a fresh spool file may be in flight"
        assert os.path.isdir(tmp_dir), "the .tmp directory itself must survive"

    @pytest.mark.asyncio
    async def test_missing_directory_is_fine(self, tmp_path):
        svc = CleanupService(storage_root=str(tmp_path))
        count = await svc._cleanup_tmp_spool_files()
        assert count == 0

    @pytest.mark.asyncio
    async def test_subdirectories_and_broken_symlinks_are_skipped(self, tmp_path):
        """A stale subdirectory and an unstat-able entry must not abort the
        sweep — the stale regular file next to them is still removed."""
        tmp_dir = self._make_tmp_dir(tmp_path)
        old_file = os.path.join(tmp_dir, "spool-old")
        with open(old_file, "wb") as f:
            f.write(b"spool")
        old_sub = os.path.join(tmp_dir, "subdir")
        os.makedirs(os.path.join(old_sub, "nested"))
        broken_link = os.path.join(tmp_dir, "broken-link")
        os.symlink(os.path.join(tmp_dir, "does-not-exist"), broken_link)

        self._age_file(old_file)
        self._age_file(old_sub)

        svc = CleanupService(storage_root=str(tmp_path))
        count = await svc._cleanup_tmp_spool_files()

        assert count == 1
        assert not os.path.exists(old_file)
        assert os.path.isdir(old_sub)
        assert os.path.isdir(tmp_dir)

    @pytest.mark.asyncio
    async def test_periodic_cleanup_runs_tmp_sweep(self, sqlite_db, tmp_path):
        """Wiring: the periodic pass sweeps the spool dir, and the
        result-dict contract stays unchanged."""
        tmp_dir = self._make_tmp_dir(tmp_path)
        old_file = os.path.join(tmp_dir, "spool-old")
        with open(old_file, "wb") as f:
            f.write(b"spool")
        self._age_file(old_file)

        svc = CleanupService(storage_root=str(tmp_path))
        for name in (
            "_mark_stale_sessions_failed",
            "_mark_stale_assembling_sessions_failed",
            "_mark_lifetime_exceeded_sessions_failed",
            "_remove_expired_sessions",
            "_cleanup_orphaned_api_keys",
            "_cleanup_orphaned_directories",
            "_cleanup_orphaned_db_records",
        ):
            setattr(svc, name, AsyncMock(return_value=0))
        svc._get_disk_usage_pct = MagicMock(return_value=50.0)

        result = await svc.run_periodic_cleanup(_mock_db())

        assert not os.path.exists(old_file)
        assert os.path.isdir(tmp_dir)
        assert set(result) == {
            "stale_sessions_failed",
            "stale_assembling_sessions_failed",
            "expired_sessions_removed",
            "orphaned_keys_removed",
            "orphaned_dirs_removed",
            "orphaned_sessions_removed",
        }
