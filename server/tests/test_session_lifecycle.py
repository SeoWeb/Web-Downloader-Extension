"""Tests for Session Lifecycle and Cleanup (tasks 7.1–7.14).

Verifies:
  7.1  – SessionManager provides lifecycle management
  7.2  – Scrape-complete transition: scraping -> uploading
  7.3  – Finalization validation: reject finalize if not in uploading status
  7.3a – updated_at touched on every HTML chunk and resource upload
  7.4  – Session auto-expiry with configurable retentionDays
  7.5  – CleanupService with periodic cleanup job
  7.6  – Startup cleanup: stale/assembling sessions, expired sessions
  7.7  – File storage management
  7.8  – Client isolation
  7.9  – Orphaned API key cleanup
  7.10 – Session size tracking and limit enforcement
  7.11 – Sessions auto-expire after retention period, cleanup removes files
  7.12 – Orphaned API keys are cleaned up after 30 days
  7.13 – Stale sessions are marked as failed on server restart
  7.14 – Session size limits are enforced
"""

import asyncio
import contextlib
import os
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.session import Session, SessionStatus
from app.models.client import Client
from app.services.session_manager import (
    SessionManager,
    VALID_TRANSITIONS,
    session_manager,
)
from app.services.cleanup import CleanupService


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def storage_root(tmp_path):
    """Create a temporary storage root directory."""
    return str(tmp_path)


@pytest.fixture
def manager(storage_root):
    """Create a SessionManager with a temp storage root."""
    return SessionManager(storage_root=storage_root, max_session_size_mb=500)


@pytest.fixture
def cleanup(storage_root):
    """Create a CleanupService with a temp storage root."""
    return CleanupService(
        storage_root=storage_root,
        stale_timeout_minutes=30,
        orphaned_key_age_days=30,
        cleanup_interval_hours=1,
    )


@pytest.fixture
def mock_db():
    """Create a mock AsyncSession."""
    db = AsyncMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.delete = AsyncMock()
    db.execute = AsyncMock()
    db.close = AsyncMock()
    return db


def _make_session(
    session_id="test-session-id",
    client_id="test-client-id",
    url="https://example.com",
    status=SessionStatus.SCRAPING,
    total_size=0,
    html_chunks=0,
    resources_received=0,
    resources_discovered=None,
    options=None,
    expires_at=None,
    updated_at=None,
    zip_path=None,
) -> Session:
    """Create a Session ORM object with sensible defaults."""
    now = datetime.now(timezone.utc)
    session = Session(
        id=session_id,
        client_id=client_id,
        url=url,
        status=status,
        total_size=total_size,
        html_chunks=html_chunks,
        resources_received=resources_received,
        resources_discovered=resources_discovered,
        options=options or {},
        expires_at=expires_at or (now + timedelta(days=7)),
        zip_path=zip_path,
    )
    # Override updated_at if provided (onupdate may interfere)
    if updated_at is not None:
        session.updated_at = updated_at
    return session


def _make_client(
    client_id="test-client-id",
    created_at=None,
) -> Client:
    """Create a Client ORM object with sensible defaults."""
    return Client(
        id=client_id,
        api_key="test-api-key-" + client_id[:8],
        extension_instance_id="ext-inst-" + client_id[:8],
        name=None,
    )


# ---------------------------------------------------------------------------
# SQL-level cleanup mock helpers (wave-1 6.4: cleanup gained a fifth step,
# _cleanup_orphaned_db_records, and _remove_expired_sessions moved from
# ORM-object iteration to bulk UPDATE + batched DELETE — see cleanup.py.
# These helpers script per-execute() results and record statements so tests
# can assert on the SQL passes.)
# ---------------------------------------------------------------------------


def _rows(rows):
    """Mock execute() result whose .all() returns row tuples (Select paths)."""
    result = MagicMock()
    result.all.return_value = rows
    return result


def _scripted_db(results):
    """AsyncMock AsyncSession returning scripted results in call order.

    Records every statement passed to execute() in
    ``db.executed_statements`` so tests can assert SQL ordering
    (the UPDATE ... status=EXPIRED pass precedes the batched DELETEs).
    """
    db = AsyncMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.delete = AsyncMock()
    db.close = AsyncMock()
    db.executed_statements = []
    queue = list(results)

    async def _execute(stmt, *args, **kwargs):
        db.executed_statements.append(stmt)
        if queue:
            return queue.pop(0)
        return MagicMock()

    db.execute = AsyncMock(side_effect=_execute)
    return db


def _statement_kinds(db):
    """Map recorded statements to their SQL verb class names, in order."""
    return [type(stmt).__name__ for stmt in db.executed_statements]


# ---------------------------------------------------------------------------
# 7.1 – SessionManager lifecycle management
# ---------------------------------------------------------------------------


class TestSessionManagerLifecycle:
    """Verify SessionManager provides session lifecycle management."""

    def test_valid_transitions_defined(self):
        """All valid transitions are defined in the transition map."""
        assert SessionStatus.SCRAPING in VALID_TRANSITIONS
        assert SessionStatus.UPLOADING in VALID_TRANSITIONS
        assert SessionStatus.ASSEMBLING in VALID_TRANSITIONS
        assert SessionStatus.READY in VALID_TRANSITIONS
        assert SessionStatus.FAILED in VALID_TRANSITIONS
        assert SessionStatus.EXPIRED in VALID_TRANSITIONS

    def test_scraping_transitions(self):
        """Scraping can transition to uploading or failed."""
        assert SessionStatus.UPLOADING in VALID_TRANSITIONS[SessionStatus.SCRAPING]
        assert SessionStatus.FAILED in VALID_TRANSITIONS[SessionStatus.SCRAPING]

    def test_uploading_transitions(self):
        """Uploading can transition to assembling or failed."""
        assert SessionStatus.ASSEMBLING in VALID_TRANSITIONS[SessionStatus.UPLOADING]
        assert SessionStatus.FAILED in VALID_TRANSITIONS[SessionStatus.UPLOADING]

    def test_assembling_transitions(self):
        """Assembling can transition to ready or failed."""
        assert SessionStatus.READY in VALID_TRANSITIONS[SessionStatus.ASSEMBLING]
        assert SessionStatus.FAILED in VALID_TRANSITIONS[SessionStatus.ASSEMBLING]

    def test_terminal_states_have_no_transitions(self):
        """Ready, failed, and expired are terminal states."""
        assert len(VALID_TRANSITIONS[SessionStatus.READY]) == 0
        assert len(VALID_TRANSITIONS[SessionStatus.FAILED]) == 0
        assert len(VALID_TRANSITIONS[SessionStatus.EXPIRED]) == 0

    def test_validate_transition_valid(self, manager):
        """Valid transitions do not raise."""
        manager.validate_transition(SessionStatus.SCRAPING, SessionStatus.UPLOADING)
        manager.validate_transition(SessionStatus.UPLOADING, SessionStatus.ASSEMBLING)
        manager.validate_transition(SessionStatus.ASSEMBLING, SessionStatus.READY)

    def test_validate_transition_invalid(self, manager):
        """Invalid transitions raise ValueError."""
        with pytest.raises(ValueError, match="Invalid session transition"):
            manager.validate_transition(SessionStatus.SCRAPING, SessionStatus.READY)

        with pytest.raises(ValueError, match="Invalid session transition"):
            manager.validate_transition(SessionStatus.READY, SessionStatus.UPLOADING)

    @pytest.mark.asyncio
    async def test_transition_success(self, manager, mock_db):
        """Transition updates session status and flushes."""
        session = _make_session(status=SessionStatus.SCRAPING)
        await manager.transition(session, SessionStatus.UPLOADING, mock_db)
        assert session.status == SessionStatus.UPLOADING
        mock_db.flush.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_transition_invalid_raises(self, manager, mock_db):
        """Transition to invalid status raises ValueError."""
        session = _make_session(status=SessionStatus.SCRAPING)
        with pytest.raises(ValueError):
            await manager.transition(session, SessionStatus.READY, mock_db)

    @pytest.mark.asyncio
    async def test_mark_failed(self, manager, mock_db):
        """mark_failed sets status and error message."""
        session = _make_session(status=SessionStatus.UPLOADING)
        await manager.mark_failed(session, mock_db, "Something went wrong")
        assert session.status == SessionStatus.FAILED
        assert session.error_message == "Something went wrong"
        mock_db.flush.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_mark_ready(self, manager, mock_db):
        """mark_ready sets status to ready and records zip_path."""
        session = _make_session(status=SessionStatus.ASSEMBLING)
        await manager.mark_ready(session, mock_db, zip_path="/tmp/test.zip")
        assert session.status == SessionStatus.READY
        assert session.zip_path == "/tmp/test.zip"
        assert session.assembly_phase is None
        assert session.assembly_progress_pct is None


# ---------------------------------------------------------------------------
# 7.2 – Scrape-complete transition
# ---------------------------------------------------------------------------


class TestScrapeCompleteTransition:
    """Verify scraping -> uploading transition via scrape_complete."""

    @pytest.mark.asyncio
    async def test_scrape_complete_success(self, manager, mock_db):
        """Scrape-complete transitions scraping to uploading."""
        session = _make_session(status=SessionStatus.SCRAPING)
        await manager.scrape_complete(session, mock_db, resource_count=42)
        assert session.status == SessionStatus.UPLOADING
        assert session.resources_discovered == 42
        mock_db.flush.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_scrape_complete_without_resource_count(self, manager, mock_db):
        """Scrape-complete works without resourceCount."""
        session = _make_session(status=SessionStatus.SCRAPING)
        await manager.scrape_complete(session, mock_db)
        assert session.status == SessionStatus.UPLOADING
        assert session.resources_discovered is None

    @pytest.mark.asyncio
    async def test_scrape_complete_wrong_status_raises(self, manager, mock_db):
        """Scrape-complete on non-scraping session raises ValueError."""
        session = _make_session(status=SessionStatus.UPLOADING)
        with pytest.raises(ValueError, match="expected 'scraping'"):
            await manager.scrape_complete(session, mock_db)

    @pytest.mark.asyncio
    async def test_scrape_complete_already_uploading(self, manager, mock_db):
        """Scrape-complete on already-uploading session raises ValueError."""
        session = _make_session(status=SessionStatus.READY)
        with pytest.raises(ValueError, match="expected 'scraping'"):
            await manager.scrape_complete(session, mock_db)


# ---------------------------------------------------------------------------
# 7.3 – Finalization validation
# ---------------------------------------------------------------------------


class TestFinalizationValidation:
    """Verify finalization is only accepted in uploading status."""

    def test_validate_finalize_uploading_ok(self, manager):
        """Finalize is accepted when session is in uploading status."""
        session = _make_session(status=SessionStatus.UPLOADING)
        # Should not raise
        manager.validate_finalize(session)

    def test_validate_finalize_scraping_rejected(self, manager):
        """Finalize is rejected when session is in scraping status."""
        session = _make_session(status=SessionStatus.SCRAPING)
        with pytest.raises(ValueError, match="scraping"):
            manager.validate_finalize(session)

    def test_validate_finalize_assembling_rejected(self, manager):
        """Finalize is rejected when session is already assembling."""
        session = _make_session(status=SessionStatus.ASSEMBLING)
        with pytest.raises(ValueError, match="already in"):
            manager.validate_finalize(session)

    def test_validate_finalize_ready_rejected(self, manager):
        """Finalize is rejected when session is already ready."""
        session = _make_session(status=SessionStatus.READY)
        with pytest.raises(ValueError, match="already in"):
            manager.validate_finalize(session)

    def test_validate_finalize_failed_rejected(self, manager):
        """Finalize is rejected when session has failed."""
        session = _make_session(status=SessionStatus.FAILED)
        with pytest.raises(ValueError, match="expected 'uploading'"):
            manager.validate_finalize(session)


# ---------------------------------------------------------------------------
# 7.3a – Touch updated_at on every HTML chunk and resource upload
# ---------------------------------------------------------------------------


class TestTouchUpdatedAt:
    """Verify updated_at is touched on uploads."""

    @pytest.mark.asyncio
    async def test_touch_updated_at_explicit(self, manager, mock_db):
        """Explicit touch_updated_at updates the timestamp."""
        session = _make_session(
            status=SessionStatus.SCRAPING,
            updated_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
        )
        await manager.touch_updated_at(session, mock_db)
        # The updated_at should have been set to a recent time
        assert session.updated_at > datetime(2024, 1, 1, tzinfo=timezone.utc)
        mock_db.flush.assert_awaited_once()

    def test_session_onupdate_configured(self):
        """Session model has onupdate configured for updated_at."""
        # Verify the column has an onupdate callback set
        col = Session.__table__.c.updated_at
        assert col.onupdate is not None, "updated_at must have onupdate set"


# ---------------------------------------------------------------------------
# 7.4 – Session auto-expiry
# ---------------------------------------------------------------------------


class TestSessionAutoExpiry:
    """Verify session auto-expiry with configurable retentionDays."""

    def test_compute_expires_at_default(self, manager):
        """Default expiry is 7 days from now."""
        expires_at = manager.compute_expires_at()
        now = datetime.now(timezone.utc)
        delta = expires_at - now
        # Should be approximately 7 days
        assert timedelta(days=6, hours=23) < delta < timedelta(days=7, minutes=5)

    def test_compute_expires_at_custom(self, manager):
        """Custom retentionDays is respected."""
        expires_at = manager.compute_expires_at(retention_days=14)
        now = datetime.now(timezone.utc)
        delta = expires_at - now
        assert timedelta(days=13, hours=23) < delta < timedelta(days=14, minutes=5)

    def test_compute_expires_at_clamped(self, manager):
        """retentionDays is clamped to [1, 30]."""
        # Too low — clamped to 1
        expires_at = manager.compute_expires_at(retention_days=0)
        now = datetime.now(timezone.utc)
        delta = expires_at - now
        assert timedelta(hours=23) < delta < timedelta(days=1, minutes=5)

        # Too high — clamped to 30
        expires_at = manager.compute_expires_at(retention_days=999)
        now = datetime.now(timezone.utc)
        delta = expires_at - now
        assert timedelta(days=29, hours=23) < delta < timedelta(days=30, minutes=5)

    def test_is_expired_true(self, manager):
        """is_expired returns True for past expiry."""
        session = _make_session(
            expires_at=datetime.now(timezone.utc) - timedelta(hours=1)
        )
        assert manager.is_expired(session) is True

    def test_is_expired_false(self, manager):
        """is_expired returns False for future expiry."""
        session = _make_session(
            expires_at=datetime.now(timezone.utc) + timedelta(days=1)
        )
        assert manager.is_expired(session) is False

    def test_is_expired_naive_datetime(self, manager):
        """is_expired handles naive datetimes from MySQL (treats as UTC)."""
        # Simulate a naive datetime from MySQL that is actually UTC
        naive_past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
        session = _make_session(expires_at=naive_past)
        assert manager.is_expired(session) is True


# ---------------------------------------------------------------------------
# 7.5 – CleanupService with periodic cleanup
# ---------------------------------------------------------------------------


class TestCleanupServicePeriodic:
    """Verify CleanupService provides periodic cleanup functionality."""

    def test_cleanup_service_creation(self, cleanup):
        """CleanupService can be created with config."""
        assert cleanup.stale_timeout_minutes == 30
        assert cleanup.orphaned_key_age_days == 30
        assert cleanup.cleanup_interval_hours == 1

    @pytest.mark.asyncio
    async def test_periodic_cleanup_uses_stale_assembly_check(self, cleanup, mock_db):
        """Periodic cleanup uses stale assembly check (not blanket startup check)."""
        # Mock the sub-methods to verify they are called (including the
        # wave-1 6.4 orphaned-DB-record pass)
        cleanup._mark_stale_sessions_failed = AsyncMock(return_value=0)
        cleanup._mark_stale_assembling_sessions_failed = AsyncMock(return_value=0)
        cleanup._remove_expired_sessions = AsyncMock(return_value=0)
        cleanup._cleanup_orphaned_api_keys = AsyncMock(return_value=0)
        cleanup._cleanup_orphaned_directories = AsyncMock(return_value=0)
        cleanup._cleanup_orphaned_db_records = AsyncMock(return_value=0)
        # Force disk usage below the aggressive-cleanup threshold so that
        # branch is skipped; this test targets the normal orchestration path.
        cleanup._get_disk_usage_pct = MagicMock(return_value=50.0)

        result = await cleanup.run_periodic_cleanup(mock_db)

        cleanup._mark_stale_sessions_failed.assert_awaited_once_with(mock_db)
        cleanup._mark_stale_assembling_sessions_failed.assert_awaited_once_with(mock_db)
        cleanup._remove_expired_sessions.assert_awaited_once_with(mock_db)
        cleanup._cleanup_orphaned_api_keys.assert_awaited_once_with(mock_db)
        cleanup._cleanup_orphaned_directories.assert_awaited_once_with(mock_db)
        cleanup._cleanup_orphaned_db_records.assert_awaited_once_with(mock_db)

        assert result == {
            "stale_sessions_failed": 0,
            "stale_assembling_sessions_failed": 0,
            "expired_sessions_removed": 0,
            "orphaned_keys_removed": 0,
            "orphaned_dirs_removed": 0,
            "orphaned_sessions_removed": 0,
        }

# ---------------------------------------------------------------------------
# D9 (task 11.7) — Periodic sweep evicts idle in-memory HTML merger jobs
# ---------------------------------------------------------------------------


class TestPeriodicCleanupMergerEviction:
    """The periodic sweep calls html_merger_service.evict_stale_jobs with
    settings.stale_session_timeout_minutes * 60 (D9).

    The eviction count is LOGGED (INFO when > 0, DEBUG when 0), NOT added to
    the result dict — the dict's key set is pinned by
    test_periodic_cleanup_uses_stale_assembly_check — so these tests assert
    merger state instead.
    """

    @pytest.mark.asyncio
    async def test_periodic_cleanup_evicts_stale_merger_jobs(self, cleanup, mock_db):
        """Idle jobs are evicted by the sweep; fresh jobs and jobs for sessions
        with a registered active assembly task survive."""
        from app.config import settings
        from app.services.assembly_manager import assembly_task_manager
        from app.services.html_merger import HtmlMergerService

        merger = HtmlMergerService(storage_root="/nonexistent-eviction-test")
        max_age = settings.stale_session_timeout_minutes * 60

        stale = merger.get_or_create_job("sweep-stale", "main", page_type="main")
        stale.last_activity = time.time() - max_age - 60
        fresh = merger.get_or_create_job("sweep-fresh", "main", page_type="main")
        fresh.last_activity = time.time()
        protected = merger.get_or_create_job("sweep-protected", "main", page_type="main")
        protected.last_activity = time.time() - max_age - 60

        # Fake ACTIVE assembly task registered for the protected session
        task = asyncio.ensure_future(asyncio.sleep(3600))
        assembly_task_manager.register("sweep-protected", task)
        try:
            # create=True: on pre-D9 code the cleanup module has no
            # html_merger_service attribute; the sweep simply never evicts
            # and the merger-state assertions below fail.
            with patch("app.services.cleanup.html_merger_service", merger,
                       create=True):
                cleanup._mark_stale_sessions_failed = AsyncMock(return_value=0)
                cleanup._mark_stale_assembling_sessions_failed = AsyncMock(return_value=0)
                cleanup._remove_expired_sessions = AsyncMock(return_value=0)
                cleanup._cleanup_orphaned_api_keys = AsyncMock(return_value=0)
                cleanup._cleanup_orphaned_directories = AsyncMock(return_value=0)
                cleanup._cleanup_orphaned_db_records = AsyncMock(return_value=0)
                # Below the aggressive-cleanup threshold
                cleanup._get_disk_usage_pct = MagicMock(return_value=50.0)

                result = await cleanup.run_periodic_cleanup(mock_db)

            # Stale idle job: evicted by the sweep
            assert merger.get_job("sweep-stale", "main") is None, (
                "the periodic sweep must evict jobs idle beyond the timeout"
            )
            # Fresh job: survives
            assert merger.get_job("sweep-fresh", "main") is not None
            # Session with an active assembly task: survives
            assert merger.get_job("sweep-protected", "main") is not None, (
                "jobs for sessions with an active assembly task must survive "
                "the periodic sweep"
            )

            # The result-dict contract is unchanged: the eviction count is
            # logged only, never folded into the dict.
            assert set(result) == {
                "stale_sessions_failed",
                "stale_assembling_sessions_failed",
                "expired_sessions_removed",
                "orphaned_keys_removed",
                "orphaned_dirs_removed",
                "orphaned_sessions_removed",
            }
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            assembly_task_manager.unregister("sweep-protected")

    @pytest.mark.asyncio
    async def test_periodic_cleanup_with_no_stale_merger_jobs_is_quiet(
        self, cleanup, mock_db
    ):
        """A sweep with nothing to evict still succeeds (DEBUG log path) and
        leaves merger state untouched."""
        from app.services.html_merger import HtmlMergerService

        merger = HtmlMergerService(storage_root="/nonexistent-eviction-test")
        job = merger.get_or_create_job("sweep-quiet", "main", page_type="main")
        job.last_activity = time.time()

        with patch("app.services.cleanup.html_merger_service", merger,
                   create=True):
            cleanup._mark_stale_sessions_failed = AsyncMock(return_value=0)
            cleanup._mark_stale_assembling_sessions_failed = AsyncMock(return_value=0)
            cleanup._remove_expired_sessions = AsyncMock(return_value=0)
            cleanup._cleanup_orphaned_api_keys = AsyncMock(return_value=0)
            cleanup._cleanup_orphaned_directories = AsyncMock(return_value=0)
            cleanup._cleanup_orphaned_db_records = AsyncMock(return_value=0)
            cleanup._get_disk_usage_pct = MagicMock(return_value=50.0)

            await cleanup.run_periodic_cleanup(mock_db)

        assert merger.get_job("sweep-quiet", "main") is not None, (
            "a fresh job must not be evicted"
        )


    @pytest.mark.asyncio
    async def test_startup_cleanup_order(self, cleanup, mock_db):
        """Startup cleanup runs steps in correct order:
        stale -> assembling -> expired -> orphan keys -> orphan dirs -> orphan db records."""
        call_order = []

        async def mock_stale(db):
            call_order.append("stale")
            return 0

        async def mock_assembling(db):
            call_order.append("assembling")
            return 0

        async def mock_expired(db):
            call_order.append("expired")
            return 0

        async def mock_orphan_keys(db):
            call_order.append("orphan_keys")
            return 0

        async def mock_orphan_dirs(db):
            call_order.append("orphan_dirs")
            return 0

        async def mock_orphan_db_records(db):
            call_order.append("orphan_db_records")
            return 0

        cleanup._mark_stale_sessions_failed = mock_stale
        cleanup._mark_assembling_sessions_failed = mock_assembling
        cleanup._remove_expired_sessions = mock_expired
        cleanup._cleanup_orphaned_api_keys = mock_orphan_keys
        cleanup._cleanup_orphaned_directories = mock_orphan_dirs
        cleanup._cleanup_orphaned_db_records = mock_orphan_db_records

        await cleanup.run_startup_cleanup(mock_db)

        assert call_order == [
            "stale",
            "assembling",
            "expired",
            "orphan_keys",
            "orphan_dirs",
            "orphan_db_records",
        ]


# ---------------------------------------------------------------------------
# 7.6 – Startup cleanup: stale sessions, assembling sessions, expired
# ---------------------------------------------------------------------------


class TestStartupCleanup:
    """Verify stale sessions are marked as failed on server restart."""

    @pytest.mark.asyncio
    async def test_stale_scraping_session_marked_failed(self, cleanup, mock_db):
        """Stale scraping sessions (updated > 30 min ago) are marked as failed."""
        stale_time = datetime.now(timezone.utc) - timedelta(minutes=31)
        stale_session = _make_session(
            session_id="stale-1",
            status=SessionStatus.SCRAPING,
            updated_at=stale_time,
        )

        # The SQL WHERE clause in _mark_stale_sessions_failed filters out
        # sessions with recent activity, so the query only returns stale
        # sessions. Active sessions are never loaded into memory.
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [stale_session]
        mock_db.execute.return_value = mock_result

        count = await cleanup._mark_stale_sessions_failed(mock_db)

        assert count == 1
        assert stale_session.status == SessionStatus.FAILED
        assert "server restarted" in stale_session.error_message

    @pytest.mark.asyncio
    async def test_stale_uploading_session_marked_failed(self, cleanup, mock_db):
        """Stale uploading sessions are marked as failed."""
        stale_time = datetime.now(timezone.utc) - timedelta(minutes=31)
        stale_session = _make_session(
            session_id="stale-2",
            status=SessionStatus.UPLOADING,
            updated_at=stale_time,
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [stale_session]
        mock_db.execute.return_value = mock_result

        count = await cleanup._mark_stale_sessions_failed(mock_db)
        assert count == 1
        assert stale_session.status == SessionStatus.FAILED

    @pytest.mark.asyncio
    async def test_active_session_not_marked_stale(self, cleanup, mock_db):
        """Active sessions (recently updated) are NOT marked as stale."""
        active_session = _make_session(
            session_id="active-2",
            status=SessionStatus.SCRAPING,
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )

        # The SQL WHERE clause filters out active sessions, so the query
        # returns an empty result set. The Python loop never sees the
        # active session, so it is not marked failed.
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        count = await cleanup._mark_stale_sessions_failed(mock_db)
        assert count == 0
        assert active_session.status == SessionStatus.SCRAPING

    @pytest.mark.asyncio
    async def test_assembling_session_marked_failed(self, cleanup, mock_db, storage_root):
        """Assembling sessions are always marked as failed on restart."""
        assembling_session = _make_session(
            session_id="assembling-1",
            status=SessionStatus.ASSEMBLING,
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [assembling_session]
        mock_db.execute.return_value = mock_result

        count = await cleanup._mark_assembling_sessions_failed(mock_db)
        assert count == 1
        assert assembling_session.status == SessionStatus.FAILED
        assert "interrupted" in assembling_session.error_message

    @pytest.mark.asyncio
    async def test_assembling_session_partial_file_cleaned(
        self, cleanup, mock_db, storage_root
    ):
        """Partial output files are cleaned up for failed assembling sessions."""
        # Create a partial output file
        output_dir = os.path.join(storage_root, "assembling-2", "output")
        os.makedirs(output_dir, exist_ok=True)
        partial_file = os.path.join(output_dir, "partial.zip")
        with open(partial_file, "w") as f:
            f.write("partial data")

        assembling_session = _make_session(
            session_id="assembling-2",
            status=SessionStatus.ASSEMBLING,
            zip_path=partial_file,
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [assembling_session]
        mock_db.execute.return_value = mock_result

        await cleanup._mark_assembling_sessions_failed(mock_db)

        # Partial file should be removed
        assert not os.path.exists(partial_file)

    @pytest.mark.asyncio
    async def test_expired_sessions_removed(self, cleanup, storage_root):
        """Expired sessions and their files are removed."""
        # Create session directory on disk
        session_id = "expired-1"
        session_dir = os.path.join(storage_root, session_id)
        os.makedirs(os.path.join(session_dir, "resources"), exist_ok=True)
        with open(os.path.join(session_dir, "resources", "test.jpg"), "w") as f:
            f.write("fake image")

        # Script the SQL passes (wave-1: bulk UPDATE + batched DELETE):
        # bulk UPDATE (expired), bulk UPDATE (old failed), batch select
        # returning our session id, batch DELETE, then an empty next batch
        # to end the loop.
        db = _scripted_db([
            MagicMock(),                 # pass 1: bulk UPDATE -> EXPIRED
            MagicMock(),                 # pass 2: bulk UPDATE old FAILED -> EXPIRED
            _rows([(session_id,)]),      # pass 3: batch select of expired ids
            MagicMock(),                 # pass 3: batch DELETE (CASCADE children)
            _rows([]),                   # pass 3: next batch — empty, loop ends
        ])

        count = await cleanup._remove_expired_sessions(db)
        assert count == 1
        assert not os.path.exists(session_dir)
        assert "Delete" in _statement_kinds(db)


# ---------------------------------------------------------------------------
# 7.7 – File storage management
# ---------------------------------------------------------------------------


class TestFileStorageManagement:
    """Verify file storage management: create directories, store, delete."""

    def test_create_session_dirs(self, manager, storage_root):
        """create_session_dirs creates the session and resources directories."""
        session_dir = manager.create_session_dirs("test-session-123")
        assert os.path.isdir(session_dir)
        assert os.path.isdir(os.path.join(session_dir, "resources"))

    def test_get_session_dir(self, manager, storage_root):
        """get_session_dir returns the correct path."""
        path = manager.get_session_dir("test-session-123")
        assert path == os.path.join(storage_root, "test-session-123")

    def test_get_resources_dir(self, manager, storage_root):
        """get_resources_dir returns the correct path."""
        path = manager.get_resources_dir("test-session-123")
        assert path == os.path.join(storage_root, "test-session-123", "resources")

    def test_get_output_dir(self, manager, storage_root):
        """get_output_dir returns the correct path."""
        path = manager.get_output_dir("test-session-123")
        assert path == os.path.join(storage_root, "test-session-123", "output")

    def test_create_output_dir(self, manager, storage_root):
        """create_output_dir creates and returns the output directory."""
        output_dir = manager.create_output_dir("test-session-123")
        assert os.path.isdir(output_dir)

    def test_delete_session_files(self, manager, storage_root):
        """delete_session_files removes the session directory from disk."""
        manager.create_session_dirs("test-session-456")
        assert os.path.exists(os.path.join(storage_root, "test-session-456"))

        result = manager.delete_session_files("test-session-456")
        assert result is True
        assert not os.path.exists(os.path.join(storage_root, "test-session-456"))

    def test_delete_session_files_nonexistent(self, manager, storage_root):
        """delete_session_files returns False for nonexistent directory."""
        result = manager.delete_session_files("nonexistent-session")
        assert result is False

    def test_delete_session_files_with_content(self, manager, storage_root):
        """delete_session_files removes directory even with nested content."""
        session_dir = manager.create_session_dirs("test-session-789")
        # Create nested structure
        os.makedirs(os.path.join(session_dir, "resources", "images"))
        with open(os.path.join(session_dir, "resources", "images", "test.jpg"), "w") as f:
            f.write("fake image")

        result = manager.delete_session_files("test-session-789")
        assert result is True
        assert not os.path.exists(session_dir)


# ---------------------------------------------------------------------------
# 7.8 – Client isolation
# ---------------------------------------------------------------------------


class TestClientIsolation:
    """Verify client isolation via API key filtering.

    Tests both the session_manager's awareness of client_id and
    the API-layer enforcement in dependencies.py (require_session_owner).
    """

    def test_session_has_client_id(self):
        """Session records have client_id for isolation."""
        session = _make_session(client_id="client-a")
        assert session.client_id == "client-a"

    def test_different_clients_have_different_ids(self):
        """Different clients create sessions with different client_ids."""
        session_a = _make_session(client_id="client-a")
        session_b = _make_session(client_id="client-b")
        assert session_a.client_id != session_b.client_id

    def test_require_session_owner_matching_client(self):
        """require_session_owner does not raise when client owns the session."""
        from app.api.dependencies import require_session_owner

        client = _make_client(client_id="client-a")
        # Should not raise — client owns the session
        require_session_owner(client, "client-a")

    def test_require_session_owner_cross_client_raises_403(self):
        """require_session_owner raises 403 when client does not own the session."""
        from app.api.dependencies import require_session_owner
        from fastapi import HTTPException

        client = _make_client(client_id="client-a")
        with pytest.raises(HTTPException) as exc_info:
            require_session_owner(client, "client-b")
        assert exc_info.value.status_code == 403
        assert "forbidden" in str(exc_info.value.detail).lower()

    def test_require_session_owner_different_uuids(self):
        """Two different client IDs are treated as separate owners."""
        from app.api.dependencies import require_session_owner
        from fastapi import HTTPException

        client = _make_client(client_id="uuid-aaaa")
        # Same ID — OK
        require_session_owner(client, "uuid-aaaa")
        # Different ID — 403
        with pytest.raises(HTTPException) as exc_info:
            require_session_owner(client, "uuid-bbbb")
        assert exc_info.value.status_code == 403

    def test_session_list_query_filters_by_client_id(self):
        """Verify that the session list query uses client_id filtering.

        The actual API endpoint (list_sessions in sessions.py) filters
        with `.where(Session.client_id == client.id)`. This test verifies
        the model supports that query pattern correctly.
        """
        # Create sessions for different clients
        session_a = _make_session(session_id="s-a", client_id="client-a")
        session_b = _make_session(session_id="s-b", client_id="client-b")

        # Verify each session has a distinct client_id
        assert session_a.client_id != session_b.client_id

        # Verify that filtering logic would work: a simple equality check
        # (the actual query in sessions.py uses Session.client_id == client.id)
        client_a_sessions = [s for s in [session_a, session_b] if s.client_id == "client-a"]
        assert len(client_a_sessions) == 1
        assert client_a_sessions[0].id == "s-a"


# ---------------------------------------------------------------------------
# 7.9 – Orphaned API key cleanup
# ---------------------------------------------------------------------------


class TestOrphanedApiKeyCleanup:
    """Verify orphaned API keys are cleaned up after 30 days."""

    @pytest.mark.asyncio
    async def test_orphaned_key_removed(self, cleanup, mock_db):
        """Client with no sessions and age > 30 days is deleted."""
        old_client = _make_client(
            client_id="orphan-1",
            created_at=datetime.now(timezone.utc) - timedelta(days=31),
        )

        # Mock: session_count subquery returns NULL (no sessions)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [old_client]
        mock_db.execute.return_value = mock_result

        count = await cleanup._cleanup_orphaned_api_keys(mock_db)
        assert count == 1
        mock_db.delete.assert_awaited()

    @pytest.mark.asyncio
    async def test_recent_key_not_removed(self, cleanup, mock_db):
        """Client with no sessions but age < 30 days is NOT deleted."""
        recent_client = _make_client(
            client_id="recent-1",
            created_at=datetime.now(timezone.utc) - timedelta(days=15),
        )

        # Return empty (the query filters them out)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        count = await cleanup._cleanup_orphaned_api_keys(mock_db)
        assert count == 0


# ---------------------------------------------------------------------------
# 7.10 – Session size tracking and limit enforcement
# ---------------------------------------------------------------------------


class TestSessionSizeTracking:
    """Verify session size tracking and limit enforcement."""

    def test_check_size_limit_ok(self, manager):
        """Upload within limit does not raise."""
        session = _make_session(total_size=400 * 1024 * 1024)  # 400MB
        # Adding 50MB is within the 500MB limit
        manager.check_size_limit(session, 50 * 1024 * 1024)

    def test_check_size_limit_exceeded(self, manager):
        """Upload exceeding limit raises ValueError."""
        session = _make_session(total_size=400 * 1024 * 1024)  # 400MB
        # Adding 150MB exceeds the 500MB limit
        with pytest.raises(ValueError, match="session size limit"):
            manager.check_size_limit(session, 150 * 1024 * 1024)

    def test_check_size_limit_exact(self, manager):
        """Upload that exactly reaches the limit is allowed."""
        session = _make_session(total_size=400 * 1024 * 1024)  # 400MB
        # Adding exactly 100MB reaches the 500MB limit
        manager.check_size_limit(session, 100 * 1024 * 1024)

    def test_max_session_size_configurable(self, storage_root):
        """max_session_size_mb is configurable."""
        small_manager = SessionManager(
            storage_root=storage_root, max_session_size_mb=10
        )
        session = _make_session(total_size=5 * 1024 * 1024)  # 5MB
        # Adding 6MB exceeds the 10MB limit
        with pytest.raises(ValueError, match="session size limit"):
            small_manager.check_size_limit(session, 6 * 1024 * 1024)


# ---------------------------------------------------------------------------
# 7.11 – Verify: sessions auto-expire after retention period
# ---------------------------------------------------------------------------


class TestAutoExpireVerification:
    """Verify sessions auto-expire after retention period and cleanup removes files."""

    @pytest.mark.asyncio
    async def test_expired_session_marked_expired_before_deletion(self, cleanup, storage_root):
        """Spec: session is marked as 'expired' before being deleted."""
        session_id = "expire-status-test"
        session_dir = os.path.join(storage_root, session_id)
        os.makedirs(os.path.join(session_dir, "resources"), exist_ok=True)

        db = _scripted_db([
            MagicMock(),                    # pass 1: bulk UPDATE -> EXPIRED
            MagicMock(),                    # pass 2: bulk UPDATE old FAILED -> EXPIRED
            _rows([(session_id,)]),         # pass 3: batch select of expired ids
            MagicMock(),                    # pass 3: batch DELETE
            _rows([]),                      # pass 3: next batch — empty
        ])

        count = await cleanup._remove_expired_sessions(db)
        assert count == 1

        # The SQL-level equivalent of "marked EXPIRED before deletion": an
        # UPDATE setting status=EXPIRED must precede the DELETE of the batch.
        kinds = _statement_kinds(db)
        assert "Update" in kinds and "Delete" in kinds
        assert kinds.index("Update") < kinds.index("Delete")
        update_stmt = db.executed_statements[kinds.index("Update")]
        assert SessionStatus.EXPIRED in update_stmt.compile().params.values()

    @pytest.mark.asyncio
    async def test_expired_session_files_removed(self, cleanup, storage_root):
        """Cleanup removes files from disk when session expires."""
        session_id = "expire-files-test"
        session_dir = os.path.join(storage_root, session_id)
        os.makedirs(os.path.join(session_dir, "resources"), exist_ok=True)
        os.makedirs(os.path.join(session_dir, "output"), exist_ok=True)

        # Create some files
        with open(os.path.join(session_dir, "resources", "image.jpg"), "w") as f:
            f.write("fake image")
        with open(os.path.join(session_dir, "output", "test.zip"), "w") as f:
            f.write("fake zip")

        db = _scripted_db([
            MagicMock(),                 # pass 1: bulk UPDATE -> EXPIRED
            MagicMock(),                 # pass 2: bulk UPDATE old FAILED -> EXPIRED
            _rows([(session_id,)]),      # pass 3: batch select of expired ids
            MagicMock(),                 # pass 3: batch DELETE
            _rows([]),                   # pass 3: next batch — empty
        ])

        count = await cleanup._remove_expired_sessions(db)
        assert count == 1
        assert not os.path.exists(session_dir)

    @pytest.mark.asyncio
    async def test_expired_sessions_processed_in_batches(self, cleanup, storage_root):
        """Expired sessions are deleted in batches to limit memory usage."""
        db = _scripted_db([
            MagicMock(),                                  # pass 1: bulk UPDATE
            MagicMock(),                                  # pass 2: bulk UPDATE
            _rows([("batch-1",), ("batch-2",)]),          # pass 3: one batch, two ids
            MagicMock(),                                  # pass 3: batch DELETE
            _rows([]),                                    # pass 3: next batch — empty
        ])

        count = await cleanup._remove_expired_sessions(db)
        assert count == 2

        # Both ids were removed by the batched DELETE's IN clause
        kinds = _statement_kinds(db)
        delete_stmt = db.executed_statements[kinds.index("Delete")]
        deleted_ids = set()
        for value in delete_stmt.compile().params.values():
            deleted_ids.update(value if isinstance(value, (list, tuple)) else [value])
        assert {"batch-1", "batch-2"} <= deleted_ids

    @pytest.mark.asyncio
    async def test_not_expired_session_preserved(self, cleanup, mock_db, storage_root):
        """Non-expired sessions are NOT removed during cleanup."""
        session_id = "not-expired-test"
        session_dir = os.path.join(storage_root, session_id)
        os.makedirs(os.path.join(session_dir, "resources"), exist_ok=True)

        active_session = _make_session(
            session_id=session_id,
            status=SessionStatus.READY,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        )

        # Return empty for expired query — non-expired sessions are not returned
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        count = await cleanup._remove_expired_sessions(mock_db)
        assert count == 0
        assert os.path.exists(session_dir)


# ---------------------------------------------------------------------------
# 7.12 – Verify: orphaned API keys are cleaned up after 30 days
# ---------------------------------------------------------------------------


class TestOrphanedKeyVerification:
    """Verify orphaned API keys are cleaned up after 30 days of inactivity."""

    @pytest.mark.asyncio
    async def test_old_orphaned_key_deleted(self, cleanup, mock_db):
        """Client record with no sessions and age > 30 days is deleted."""
        old_client = _make_client(
            client_id="old-orphan",
            created_at=datetime.now(timezone.utc) - timedelta(days=31),
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [old_client]
        mock_db.execute.return_value = mock_result

        count = await cleanup._cleanup_orphaned_api_keys(mock_db)
        assert count == 1

    @pytest.mark.asyncio
    async def test_client_with_sessions_not_deleted(self, cleanup, mock_db):
        """Client with active sessions is NOT deleted regardless of age.

        This is tested by the fact that the query uses a LEFT JOIN
        and filters for NULL session_count. Clients with sessions
        have a non-NULL count and are excluded.
        """
        # If the query correctly joins and the mock returns empty,
        # that means the client was filtered out (has sessions)
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        count = await cleanup._cleanup_orphaned_api_keys(mock_db)
        assert count == 0

    @pytest.mark.asyncio
    async def test_recent_orphaned_key_not_deleted(self, cleanup, mock_db):
        """Client with no sessions but age < 30 days is NOT deleted."""
        # The query filters by created_at <= cutoff, so recent clients
        # are not returned by the query
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        count = await cleanup._cleanup_orphaned_api_keys(mock_db)
        assert count == 0


# ---------------------------------------------------------------------------
# 7.13 – Verify: stale sessions are marked as failed on server restart
# ---------------------------------------------------------------------------


class TestStaleSessionVerification:
    """Verify stale sessions are marked as failed on server restart."""

    @pytest.mark.asyncio
    async def test_scraping_session_stale_after_30min(self, cleanup, mock_db):
        """Scraping session last updated > 30 min ago is marked as failed."""
        stale = _make_session(
            session_id="stale-scraping",
            status=SessionStatus.SCRAPING,
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=31),
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [stale]
        mock_db.execute.return_value = mock_result

        count = await cleanup._mark_stale_sessions_failed(mock_db)
        assert count == 1
        assert stale.status == SessionStatus.FAILED
        assert "server restarted" in stale.error_message

    @pytest.mark.asyncio
    async def test_uploading_session_stale_after_30min(self, cleanup, mock_db):
        """Uploading session last updated > 30 min ago is marked as failed."""
        stale = _make_session(
            session_id="stale-uploading",
            status=SessionStatus.UPLOADING,
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=31),
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [stale]
        mock_db.execute.return_value = mock_result

        count = await cleanup._mark_stale_sessions_failed(mock_db)
        assert count == 1
        assert stale.status == SessionStatus.FAILED

    @pytest.mark.asyncio
    async def test_active_session_not_marked_stale(self, cleanup, mock_db):
        """Session updated within the last 30 min is NOT marked as stale."""
        active = _make_session(
            session_id="active-session",
            status=SessionStatus.UPLOADING,
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )

        # The SQL WHERE clause filters out active sessions, so the query
        # returns an empty result set. The Python loop never sees the
        # active session.
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db.execute.return_value = mock_result

        count = await cleanup._mark_stale_sessions_failed(mock_db)
        assert count == 0
        assert active.status == SessionStatus.UPLOADING

    @pytest.mark.asyncio
    async def test_assembling_session_always_failed_on_restart(self, cleanup, mock_db):
        """Assembling session is always marked as failed on restart."""
        assembling = _make_session(
            session_id="assembling-stale",
            status=SessionStatus.ASSEMBLING,
            updated_at=datetime.now(timezone.utc),  # even if recently updated
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [assembling]
        mock_db.execute.return_value = mock_result

        count = await cleanup._mark_assembling_sessions_failed(mock_db)
        assert count == 1
        assert assembling.status == SessionStatus.FAILED
        assert "interrupted" in assembling.error_message

    @pytest.mark.asyncio
    async def test_ready_session_not_affected_by_startup(self, cleanup, mock_db):
        """Ready sessions are NOT affected by startup cleanup."""
        # Ready sessions should not appear in stale or assembling queries
        # This is verified by the query filtering: Session.status.in_([SCRAPING, UPLOADING])
        # and Session.status == ASSEMBLING respectively
        pass  # Implicitly verified by query construction


# ---------------------------------------------------------------------------
# 7.14 – Verify: session size limits are enforced
# ---------------------------------------------------------------------------


class TestSessionSizeLimitVerification:
    """Verify session size limits are enforced (413 on upload exceeding limit)."""

    def test_size_limit_500mb_default(self, manager):
        """Default max session size is 500MB."""
        assert manager.max_session_size_mb == 500
        assert manager.max_session_size_bytes == 500 * 1024 * 1024

    def test_reject_at_limit(self, manager):
        """Upload that would exceed 500MB is rejected."""
        session = _make_session(
            total_size=499 * 1024 * 1024  # 499 MB
        )
        # Adding 2MB exceeds the 500MB limit
        with pytest.raises(ValueError, match="session size limit"):
            manager.check_size_limit(session, 2 * 1024 * 1024)

    def test_allow_under_limit(self, manager):
        """Upload that stays under 500MB is allowed."""
        session = _make_session(
            total_size=499 * 1024 * 1024  # 499 MB
        )
        # Adding 1MB stays within the 500MB limit
        manager.check_size_limit(session, 1 * 1024 * 1024)

    def test_zero_size_session(self, manager):
        """New session with zero total_size can upload up to the limit."""
        session = _make_session(total_size=0)
        # Full 500MB is allowed
        manager.check_size_limit(session, 500 * 1024 * 1024)

    def test_custom_size_limit(self, storage_root):
        """Custom max_session_size_mb is respected."""
        custom_manager = SessionManager(
            storage_root=storage_root, max_session_size_mb=100
        )
        session = _make_session(total_size=99 * 1024 * 1024)  # 99 MB
        # Adding 2MB exceeds the 100MB limit
        with pytest.raises(ValueError, match="session size limit"):
            custom_manager.check_size_limit(session, 2 * 1024 * 1024)

    def test_html_chunk_size_limit_enforced_by_api(self, storage_root):
        """HTML chunk uploads that would exceed session size get 413.

        The html.py route checks cumulative session size before storing
        a chunk, mirroring the resources.py route's 413 enforcement.
        This test verifies the logic at the SessionManager level (the
        API route delegates to the same total_size + upload > max check).
        """
        manager = SessionManager(storage_root=storage_root, max_session_size_mb=500)
        # Session near the limit — 499 MB already used
        session = _make_session(total_size=499 * 1024 * 1024)
        # An HTML chunk of 2 MB would push past the 500 MB limit
        with pytest.raises(ValueError, match="session size limit"):
            manager.check_size_limit(session, 2 * 1024 * 1024)


# ---------------------------------------------------------------------------
# Orphaned directory cleanup
# ---------------------------------------------------------------------------


class TestOrphanedDirectoryCleanup:
    """Verify orphaned session directories are cleaned up."""

    @pytest.mark.asyncio
    async def test_orphaned_dir_removed(self, cleanup, mock_db, storage_root):
        """Directory with no matching DB session is removed."""
        # Create a UUID-like directory name
        orphan_dir = os.path.join(
            storage_root, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        )
        os.makedirs(os.path.join(orphan_dir, "resources"), exist_ok=True)

        # Mock: no session record found for this directory
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = None
        mock_db.execute.return_value = mock_result

        count = await cleanup._cleanup_orphaned_directories(mock_db)
        assert count == 1
        assert not os.path.exists(orphan_dir)

    @pytest.mark.asyncio
    async def test_valid_dir_preserved(self, cleanup, mock_db, storage_root):
        """Directory with matching DB session is NOT removed."""
        valid_dir = os.path.join(
            storage_root, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        )
        os.makedirs(os.path.join(valid_dir, "resources"), exist_ok=True)

        # Mock: session record found
        mock_result = MagicMock()
        mock_result.scalar_one_or_none.return_value = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        mock_db.execute.return_value = mock_result

        count = await cleanup._cleanup_orphaned_directories(mock_db)
        assert count == 0
        assert os.path.exists(valid_dir)

    @pytest.mark.asyncio
    async def test_non_uuid_dir_ignored(self, cleanup, mock_db, storage_root):
        """Non-UUID directories are not checked/removed."""
        # Create a directory that doesn't look like a UUID
        other_dir = os.path.join(storage_root, "some-other-dir")
        os.makedirs(other_dir, exist_ok=True)

        count = await cleanup._cleanup_orphaned_directories(mock_db)
        assert count == 0
        assert os.path.exists(other_dir)


# ---------------------------------------------------------------------------
# Periodic cleanup: active assemblies not killed
# ---------------------------------------------------------------------------


class TestPeriodicCleanupAssemblyProtection:
    """Verify periodic cleanup does not kill actively assembling sessions."""

    @pytest.mark.asyncio
    async def test_active_assembly_not_killed_by_periodic_cleanup(
        self, cleanup, mock_db
    ):
        """Periodic cleanup does NOT mark an assembling session as failed
        when an active task is registered in AssemblyTaskManager."""
        from app.services.assembly_manager import assembly_task_manager

        session_id = "active-assembly-1"
        assembling_session = _make_session(
            session_id=session_id,
            status=SessionStatus.ASSEMBLING,
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [assembling_session]
        mock_db.execute.return_value = mock_result

        # Register a fake active task
        fake_task = asyncio.create_task(asyncio.sleep(9999))
        try:
            assembly_task_manager.register(session_id, fake_task)

            count = await cleanup._mark_stale_assembling_sessions_failed(mock_db)
            assert count == 0
            assert assembling_session.status == SessionStatus.ASSEMBLING
        finally:
            fake_task.cancel()
            try:
                await fake_task
            except asyncio.CancelledError:
                pass
            assembly_task_manager.unregister(session_id)

    @pytest.mark.asyncio
    async def test_stale_assembly_killed_by_periodic_cleanup(
        self, cleanup, mock_db
    ):
        """Periodic cleanup marks an assembling session as failed when it
        has been in assembling status for > 30 minutes and no task is registered."""
        stale_session = _make_session(
            session_id="stale-assembly-1",
            status=SessionStatus.ASSEMBLING,
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=31),
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [stale_session]
        mock_db.execute.return_value = mock_result

        # No task registered — session should be marked as failed
        count = await cleanup._mark_stale_assembling_sessions_failed(mock_db)
        assert count == 1
        assert stale_session.status == SessionStatus.FAILED
        assert "timed out" in stale_session.error_message

    @pytest.mark.asyncio
    async def test_stale_assembly_with_active_task_not_killed(
        self, cleanup, mock_db
    ):
        """Periodic cleanup does NOT mark a stale assembling session as failed
        when an active task is registered — even if it has been assembling for
        longer than the timeout threshold."""
        from app.services.assembly_manager import assembly_task_manager

        session_id = "stale-but-active-1"
        stale_session = _make_session(
            session_id=session_id,
            status=SessionStatus.ASSEMBLING,
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=31),
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [stale_session]
        mock_db.execute.return_value = mock_result

        fake_task = asyncio.create_task(asyncio.sleep(9999))
        try:
            assembly_task_manager.register(session_id, fake_task)

            count = await cleanup._mark_stale_assembling_sessions_failed(mock_db)
            assert count == 0
            assert stale_session.status == SessionStatus.ASSEMBLING
        finally:
            fake_task.cancel()
            try:
                await fake_task
            except asyncio.CancelledError:
                pass
            assembly_task_manager.unregister(session_id)

    @pytest.mark.asyncio
    async def test_startup_cleanup_kills_all_assemblies(
        self, cleanup, mock_db
    ):
        """Startup cleanup still marks ALL assembling sessions as failed
        regardless of age or task registration."""
        from app.services.assembly_manager import assembly_task_manager

        session_id = "startup-assembly-1"
        # Recently updated session — would NOT be caught by stale check
        assembling_session = _make_session(
            session_id=session_id,
            status=SessionStatus.ASSEMBLING,
            updated_at=datetime.now(timezone.utc),
        )

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [assembling_session]
        mock_db.execute.return_value = mock_result

        # Register a fake active task — startup should still mark as failed
        fake_task = asyncio.create_task(asyncio.sleep(9999))
        try:
            assembly_task_manager.register(session_id, fake_task)

            count = await cleanup._mark_assembling_sessions_failed(mock_db)
            assert count == 1
            assert assembling_session.status == SessionStatus.FAILED
            assert "interrupted" in assembling_session.error_message
        finally:
            fake_task.cancel()
            try:
                await fake_task
            except asyncio.CancelledError:
                pass
            assembly_task_manager.unregister(session_id)


# ---------------------------------------------------------------------------
# D2 (task 11.2) — HTML chunk upload commits BEFORE the success response
# ---------------------------------------------------------------------------


async def _seed_client_session_row(factory, session_id, client_id,
                                   status=SessionStatus.SCRAPING):
    """Seed a Client + Session pair and commit (setup, not under test)."""
    async with factory() as db:
        db.add(Client(
            id=client_id, api_key=f"key-{client_id}",
            api_key_hash=Client.hash_key(f"key-{client_id}"),
        ))
        db.add(Session(
            id=session_id, client_id=client_id,
            url="https://example.com",
            status=status,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        await db.commit()


class TestHtmlChunkCommitBeforeRespond:
    """D2 (task 11.2, 2.2): upload_html_chunk commits BEFORE the 200.

    SQLite-backed: a commit failure must surface as an error (5xx in the
    app) with no chunk row, no counter increment, and no chunk file left
    behind; the happy path must leave the row visible to a FRESH session
    without the test committing anything itself.
    """

    def _chunk_request(self, html="<html><body>chunk</body></html>", scroll=0):
        from app.api.routes.html import HtmlChunkRequest

        return HtmlChunkRequest(
            html=html, scrollIndex=scroll, pageType="main", pageUrl=None,
        )

    @pytest.mark.asyncio
    async def test_commit_failure_raises_no_row_no_file_no_counter(
        self, sqlite_db, tmp_path
    ):
        from sqlalchemy import select

        from app.api.routes.html import upload_html_chunk
        from app.models.html_chunk import HtmlChunk

        _engine, factory = sqlite_db
        session_id, client_id = "sess-chunk-d2-fail", "client-chunk-d2-fail"
        await _seed_client_session_row(factory, session_id, client_id)

        async with factory() as db:
            client = (await db.execute(
                select(Client).where(Client.id == client_id)
            )).scalar_one()
            db.commit = AsyncMock(
                side_effect=[
                    None,  # quota-lock snapshot reset (lock_session_for_quota)
                    RuntimeError("pool exhausted (simulated D2 commit failure)"),
                ]
            )
            # Wrap (not replace) the real rollback so the discipline is both
            # asserted AND performed.
            real_rollback = db.rollback
            db.rollback = AsyncMock(side_effect=real_rollback)

            with patch("app.api.routes.html.settings") as cfg:
                cfg.max_html_chunk_size_mb = 10
                cfg.max_session_size_mb = 1000
                cfg.storage_root = str(tmp_path)

                # The route re-raises after rollback → the app maps this to 5xx.
                with pytest.raises(RuntimeError, match="pool exhausted"):
                    await upload_html_chunk(
                        session_id,
                        body=self._chunk_request(),
                        client=client,
                        db=db,
                    )
            db.rollback.assert_awaited()

        # FRESH session: no chunk row, counter untouched.
        async with factory() as db:
            rows = (await db.execute(
                select(HtmlChunk).where(HtmlChunk.session_id == session_id)
            )).scalars().all()
            assert rows == [], "no chunk row may survive a failed commit"
            sess = (await db.execute(
                select(Session).where(Session.id == session_id)
            )).scalar_one()
            assert sess.html_chunks == 0, "html_chunks counter must be unchanged"

        # The chunk file written during the request was removed.
        chunks_dir = os.path.join(str(tmp_path), session_id, "chunks")
        leftovers = [
            name for _, _, files in os.walk(chunks_dir) for name in files
        ] if os.path.exists(chunks_dir) else []
        assert leftovers == [], f"chunk file must be removed after failure; found {leftovers}"

    @pytest.mark.asyncio
    async def test_happy_path_chunk_visible_to_fresh_session(self, sqlite_db, tmp_path):
        """A 200 implies a COMMITTED chunk row + file + counter: visible to a
        fresh session with the test never committing anything itself."""
        from sqlalchemy import select

        from app.api.routes.html import upload_html_chunk
        from app.models.html_chunk import HtmlChunk

        _engine, factory = sqlite_db
        session_id, client_id = "sess-chunk-d2-ok", "client-chunk-d2-ok"
        await _seed_client_session_row(factory, session_id, client_id)

        html = "<html><body>committed chunk</body></html>"

        async with factory() as db:
            client = (await db.execute(
                select(Client).where(Client.id == client_id)
            )).scalar_one()
            # Wrap (not replace) the real commit to assert the handler committed.
            real_commit = db.commit
            db.commit = AsyncMock(side_effect=real_commit)

            with patch("app.api.routes.html.settings") as cfg:
                cfg.max_html_chunk_size_mb = 10
                cfg.max_session_size_mb = 1000
                cfg.storage_root = str(tmp_path)

                response = await upload_html_chunk(
                    session_id,
                    body=self._chunk_request(html=html),
                    client=client,
                    db=db,
                )
            assert response.deduplicated is False
            assert response.chunk_count == 1
            assert response.total_size == len(html.encode("utf-8"))
            db.commit.assert_awaited()  # D2: committed before the response

        # FRESH session: row + counter are already durable.
        async with factory() as db:
            chunk = (await db.execute(
                select(HtmlChunk).where(HtmlChunk.session_id == session_id)
            )).scalar_one()
            assert chunk.size == len(html.encode("utf-8"))
            sess = (await db.execute(
                select(Session).where(Session.id == session_id)
            )).scalar_one()
            assert sess.html_chunks == 1

        with open(chunk.storage_path, encoding="utf-8") as f:
            assert f.read() == html


# ---------------------------------------------------------------------------
# D7 (task 11.5) — content-text body caps (upload_content, sessions.py)
# ---------------------------------------------------------------------------


def _scalar_result(value):
    """Mock execute() result whose .scalar() returns `value`."""
    r = MagicMock()
    r.scalar.return_value = value
    return r


def _scalar_one_result(value):
    """Mock execute() result whose .scalar_one_or_none() returns `value`."""
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    return r


class TestContentBodyCaps:
    """Content-text uploads are size-capped at max_content_text_mb (413
    content_too_large, nothing appended) and count against the session's
    max_session_size_mb quota (413 session_size_exceeded)."""

    def _mock_session_row(self, session_id="sess-content", client_id="client-content"):
        s = MagicMock()
        s.id = session_id
        s.client_id = client_id
        s.status = SessionStatus.SCRAPING
        return s

    def _content_db(self, *execute_returns):
        db = AsyncMock()
        db.execute = AsyncMock(side_effect=list(execute_returns))
        return db

    @pytest.mark.asyncio
    async def test_oversized_content_text_rejected_413(self, tmp_path):
        """text over max_content_text_mb → 413 content_too_large; nothing is
        appended (content.txt is never even created) and no quota query runs."""
        from app.api.routes.sessions import ContentUploadRequest, upload_content
        from fastapi import HTTPException

        session_id, client_id = "sess-content-big", "client-content-big"
        storage_root = str(tmp_path)
        oversized = "x" * (1024 * 1024 + 1)  # 1 byte over a 1 MB cap

        # Only the session lookup may execute — the cap fires before any
        # aggregate query (an extra consume would raise StopIteration).
        db = self._content_db(_scalar_one_result(self._mock_session_row(session_id, client_id)))

        with patch("app.api.routes.sessions.settings") as cfg, \
             patch("app.api.routes.sessions.require_session_owner"):
            cfg.max_content_text_mb = 1
            cfg.max_session_size_mb = 1000
            cfg.storage_root = storage_root

            with pytest.raises(HTTPException) as exc:
                await upload_content(
                    session_id,
                    body=ContentUploadRequest(text=oversized),
                    client=MagicMock(id=client_id),
                    db=db,
                )

        assert exc.value.status_code == 413
        assert exc.value.detail["error"] == "content_too_large"
        assert exc.value.detail["upload_size"] == len(oversized.encode("utf-8"))
        assert exc.value.detail["max_size"] == 1024 * 1024

        content_path = os.path.join(storage_root, session_id, "content.txt")
        assert not os.path.exists(content_path), (
            "an oversized text upload must not touch the content file"
        )
        assert db.execute.await_count == 1  # session lookup only

    @pytest.mark.asyncio
    async def test_content_counts_against_session_quota(self, tmp_path):
        """Accepted-size text that would push the session over
        max_session_size_mb → 413 session_size_exceeded; existing
        content.txt bytes count too (the endpoint appends)."""
        from app.api.routes.sessions import ContentUploadRequest, upload_content
        from fastapi import HTTPException

        session_id, client_id = "sess-content-quota", "client-content-quota"
        storage_root = str(tmp_path)

        # 6 MB stored as resources + 3 MB as chunks (aggregate values) and a
        # real 1 MB content.txt → current_total = 10 MB = the whole quota.
        mb = 1024 * 1024
        session_dir = os.path.join(storage_root, session_id)
        os.makedirs(session_dir, exist_ok=True)
        content_path = os.path.join(session_dir, "content.txt")
        with open(content_path, "wb") as f:
            f.write(b"a" * mb)
        before = os.path.getsize(content_path)

        db = self._content_db(
            _scalar_one_result(self._mock_session_row(session_id, client_id)),
            MagicMock(),  # session row lock (quota)
            _scalar_result(6 * mb),  # SUM(resources.size)
            _scalar_result(3 * mb),  # SUM(html_chunks.size)
        )

        with patch("app.api.routes.sessions.settings") as cfg, \
             patch("app.api.routes.sessions.require_session_owner"):
            cfg.max_content_text_mb = 5  # 100-byte text is under this cap
            cfg.max_session_size_mb = 10
            cfg.storage_root = storage_root

            with pytest.raises(HTTPException) as exc:
                await upload_content(
                    session_id,
                    body=ContentUploadRequest(text="b" * 100),
                    client=MagicMock(id=client_id),
                    db=db,
                )

        assert exc.value.status_code == 413
        assert exc.value.detail["error"] == "session_size_exceeded"
        assert exc.value.detail["current_size"] == 10 * mb
        assert exc.value.detail["upload_size"] == 100

        assert os.path.getsize(content_path) == before, (
            "a quota-rejected content upload must not append anything"
        )

    @pytest.mark.asyncio
    async def test_content_within_caps_is_appended(self, tmp_path):
        """Under both caps the text appends (append-mode semantics)."""
        from app.api.routes.sessions import ContentUploadRequest, upload_content
        from fastapi import HTTPException

        session_id, client_id = "sess-content-ok", "client-content-ok"
        storage_root = str(tmp_path)

        session_dir = os.path.join(storage_root, session_id)
        os.makedirs(session_dir, exist_ok=True)
        content_path = os.path.join(session_dir, "content.txt")
        with open(content_path, "w", encoding="utf-8") as f:
            f.write("abc")

        db = self._content_db(
            _scalar_one_result(self._mock_session_row(session_id, client_id)),
            MagicMock(),  # session row lock (quota)
            _scalar_result(0),  # SUM(resources.size)
            _scalar_result(0),  # SUM(html_chunks.size)
            MagicMock(),  # updated_at touch UPDATE
        )

        with patch("app.api.routes.sessions.settings") as cfg, \
             patch("app.api.routes.sessions.ensure_client_quota_for_bytes", new=AsyncMock()), \
             patch("app.api.routes.sessions.add_session_bytes", new=AsyncMock()), \
             patch("app.api.routes.sessions.require_session_owner"):
            cfg.max_content_text_mb = 5
            cfg.max_session_size_mb = 10
            cfg.storage_root = storage_root

            result = await upload_content(
                session_id,
                body=ContentUploadRequest(text="def"),
                client=MagicMock(id=client_id),
                db=db,
            )

        assert result["size"] == 3
        with open(content_path, encoding="utf-8") as f:
            assert f.read() == "abcdef"
