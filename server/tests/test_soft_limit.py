"""Task 6.2 additions for the global soft limit for new sessions
(server-public-launch-hardening › server-storage-quotas › "Global soft
limit for new sessions", design D3).

Complements TestDiskSoftLimit in tests/test_storage_quota_gates.py — which
already covers the 87% refusal with ``Retry-After``, the below-limit
success, the fail-open probe and the in-flight RESOURCE upload — with the
residual spec-scenario gaps:

  * the decoupled kill-switch contract (2.3 refinement): the soft limit is
    disabled ONLY by ``disk_soft_limit_new_sessions_pct <= 0``. (soft=85,
    hard=0) is a legal config — the startup validator enforces
    soft < hard only when BOTH are non-zero — and the soft limit still
    applies there
  * the exact at-threshold boundary (usage pct == soft → refused)
  * the HTML-chunk upload path continuing above the soft limit
  * uploads refused again at the hard threshold ("accepted until the hard
    threshold")
  * the startup validator for misconfigured threshold pairs

Runs against the shared real-SQLite ``sqlite_db`` fixture (conftest.py);
the autouse ``_disable_disk_guard`` fixture zeros both thresholds, so every
test here re-enables exactly the tier under test.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select

from app.config import Settings, settings
from app.models.client import Client
from app.models.html_chunk import HtmlChunk
from app.models.resource import Resource
from app.models.session import Session
from app.services import quota

# ---------------------------------------------------------------------------
# Seeds and helpers (same shapes as test_storage_quota_gates.py)
# ---------------------------------------------------------------------------

KB = 1024


def _create_body(url="https://example.com/page"):
    from app.api.routes.sessions import CreateSessionRequest

    return CreateSessionRequest(url=url)


async def _seed_client(factory, client_id="soft-client") -> Client:
    client = Client(id=client_id, api_key="key-soft")
    async with factory() as db:
        db.add(client)
        await db.commit()
    return client


async def _seed_session(
    factory, session_id, client_id="soft-client", total_size=0
):
    from app.models.session import SessionStatus

    session = Session(
        id=session_id,
        client_id=client_id,
        url="https://example.com/page",
        status=SessionStatus.SCRAPING,
        total_size=total_size,
        expires_at=datetime.now(timezone.utc) + timedelta(days=3),
    )
    async with factory() as db:
        db.add(session)
        await db.commit()
    return session


def _quota_mb(monkeypatch, mb: int | float) -> None:
    """Disable the per-client quota unless a test opts in (isolate the
    soft-limit behaviour under test)."""
    monkeypatch.setattr(settings, "max_storage_per_client_mb", mb)
    monkeypatch.setattr(settings, "max_session_size_mb", 100)


async def _count(factory, model) -> int:
    async with factory() as db:
        return (await db.execute(
            select(func.count()).select_from(model)
        )).scalar() or 0


def _disk_pct(monkeypatch, value: float) -> None:
    monkeypatch.setattr(quota, "_disk_usage_pct", lambda: value)


def _thresholds(monkeypatch, soft, hard) -> None:
    monkeypatch.setattr(settings, "disk_soft_limit_new_sessions_pct", soft)
    monkeypatch.setattr(settings, "disk_reject_uploads_threshold_pct", hard)


@pytest.fixture
def _storage(tmp_path, monkeypatch):
    """Dedicated storage root (subdir of tmp_path — the sqlite fixture
    keeps test.db in tmp_path itself)."""
    storage = tmp_path / "storage"
    monkeypatch.setattr(settings, "storage_root", str(storage))
    return storage


@pytest.fixture
def _limiter_ok():
    with patch(
        "app.api.routes.resources.resource_upload_limiter"
    ) as limiter:
        limiter.is_allowed.return_value = (True, 0)
        yield limiter


class _AsyncUploadFile:
    """Minimal async upload-file stub (same shape as test_resource_upload)."""

    def __init__(self, content: bytes):
        self._buf = content
        self._pos = 0

    async def read(self, size: int = -1) -> bytes:
        if size == -1:
            chunk, self._pos = self._buf[self._pos:], len(self._buf)
        else:
            chunk = self._buf[self._pos: self._pos + size]
            self._pos += len(chunk)
        return chunk


# ---------------------------------------------------------------------------
# Decoupled kill-switch contract (2.3 refinement)
# ---------------------------------------------------------------------------


class TestSoftLimitIndependentOfHardGuard:
    @pytest.mark.asyncio
    async def test_soft_still_applies_when_hard_guard_disabled(
        self, sqlite_db, _storage, monkeypatch
    ):
        """(soft=85, hard=0) is a legal config: the startup validator only
        enforces soft < hard when BOTH are non-zero, and the soft limit
        must still refuse new sessions at/above its threshold."""
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _thresholds(monkeypatch, soft=85, hard=0)
        _quota_mb(monkeypatch, 0)
        _disk_pct(monkeypatch, 99.0)
        client = await _seed_client(factory)

        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await create_session(_create_body(), client=client, db=db)

        assert exc.value.status_code == 507
        assert exc.value.detail["error"] == "storage_soft_limit"
        assert exc.value.headers["Retry-After"] == "600"
        assert await _count(factory, Session) == 0
        assert not _storage.exists()

    @pytest.mark.asyncio
    async def test_below_soft_limit_succeeds_without_hard_guard(
        self, sqlite_db, _storage, monkeypatch
    ):
        """The decoupling must not over-refuse: with the hard guard off and
        usage below the soft threshold, creation works normally."""
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _thresholds(monkeypatch, soft=85, hard=0)
        _quota_mb(monkeypatch, 0)
        _disk_pct(monkeypatch, 84.9)
        client = await _seed_client(factory)

        async with factory() as db:
            resp = await create_session(_create_body(), client=client, db=db)
            await db.commit()

        assert resp.id
        assert await _count(factory, Session) == 1

    @pytest.mark.asyncio
    async def test_soft_zero_disables_only_the_soft_tier(
        self, sqlite_db, _storage, monkeypatch
    ):
        """The inverse wiring: soft=0 disables the soft tier alone — the
        hard guard keeps protecting uploads (its own kill-switch is hard=0
        itself)."""
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _thresholds(monkeypatch, soft=0, hard=95)
        _quota_mb(monkeypatch, 0)
        _disk_pct(monkeypatch, 87.0)  # above soft, below hard
        client = await _seed_client(factory)

        async with factory() as db:
            resp = await create_session(_create_body(), client=client, db=db)
            await db.commit()
        assert resp.id  # soft tier off → no new-session refusal


# ---------------------------------------------------------------------------
# At-threshold boundary
# ---------------------------------------------------------------------------


class TestSoftLimitBoundary:
    @pytest.mark.asyncio
    async def test_creation_refused_at_exact_threshold(
        self, sqlite_db, _storage, monkeypatch
    ):
        """Spec wording "at or above": usage pct == soft refuses. The hard
        guard (95) passes at 85% — the SOFT tier is what fires, proving the
        refusal happens before the hard threshold is reached."""
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _thresholds(monkeypatch, soft=85, hard=95)
        _quota_mb(monkeypatch, 0)
        _disk_pct(monkeypatch, 85.0)
        client = await _seed_client(factory)

        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await create_session(_create_body(), client=client, db=db)

        assert exc.value.status_code == 507
        assert exc.value.detail["error"] == "storage_soft_limit"
        assert "Retry-After" in exc.value.headers
        assert await _count(factory, Session) == 0


# ---------------------------------------------------------------------------
# In-flight uploads: accepted above soft, refused at hard
# ---------------------------------------------------------------------------


class TestInFlightUploadsUntilHardThreshold:
    @pytest.mark.asyncio
    async def test_html_chunk_upload_allowed_above_soft(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        """Spec scenario "In-flight session continues under soft limit",
        HTML-chunk variant: the soft limit gates session CREATION only —
        the chunk route keeps only the hard guard, which passes at 87%."""
        from app.api.routes.html import HtmlChunkRequest, upload_html_chunk

        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        _thresholds(monkeypatch, soft=85, hard=95)
        _quota_mb(monkeypatch, 0)
        _disk_pct(monkeypatch, 87.0)
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-chunk")

        body = HtmlChunkRequest(
            html="<html><body>p</body></html>",
            scrollIndex=1, pageType="main", pageUrl=None,
        )
        async with factory() as db:
            resp = await upload_html_chunk(
                "sess-chunk", body=body, client=client, db=db
            )
            await db.commit()

        assert resp.deduplicated is False
        assert await _count(factory, HtmlChunk) == 1

    @pytest.mark.asyncio
    async def test_resource_upload_refused_at_hard_threshold(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok
    ):
        """The upper end of "uploads ... continue to be accepted UNTIL the
        hard threshold": at 96% (soft=85, hard=95) the hard guard refuses
        the upload with 507 ``insufficient_storage``."""
        from app.api.routes.resources import upload_resource

        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        _thresholds(monkeypatch, soft=85, hard=95)
        _quota_mb(monkeypatch, 0)
        _disk_pct(monkeypatch, 96.0)
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-live")

        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await upload_resource(
                    session_id="sess-live",
                    request=MagicMock(),
                    file=_AsyncUploadFile(b"in-flight-bytes"),
                    path="a.bin",
                    originalUrl="https://example.com/a.bin",
                    contentType="application/octet-stream",
                    x_content_gzipped=False,
                    client=client,
                    db=db,
                )

        assert exc.value.status_code == 507
        assert exc.value.detail["error"] == "insufficient_storage"
        assert "Retry-After" in exc.value.headers
        assert await _count(factory, Resource) == 0


# ---------------------------------------------------------------------------
# Startup validation of the threshold pair (storage-quotas spec ›
# "Misconfigured thresholds rejected at startup")
# ---------------------------------------------------------------------------


_DSN = (
    "mysql+aiomysql://test-user:test-password@localhost:3306/test"
)


class TestSoftLimitStartupValidation:
    def _settings(self, soft, hard) -> Settings:
        return Settings(
            mysql_connection_string=_DSN,
            disk_soft_limit_new_sessions_pct=soft,
            disk_reject_uploads_threshold_pct=hard,
        )

    def test_soft_above_hard_rejected_at_startup(self):
        with pytest.raises(ValidationError) as exc:
            self._settings(soft=95, hard=85)
        message = str(exc.value)
        assert "disk_soft_limit_new_sessions_pct" in message
        assert "disk_reject_uploads_threshold_pct" in message

    def test_soft_equal_hard_rejected_at_startup(self):
        """Spec wording "greater than or equal to ... (and both are
        non-zero)": equality is misconfigured too."""
        with pytest.raises(ValidationError):
            self._settings(soft=85, hard=85)

    def test_partial_configs_are_legal(self):
        """0 disables a guard, so one-sided and zero configs must all
        construct — in particular (soft=85, hard=0), the decoupled
        kill-switch contract the soft limit relies on."""
        for soft, hard in ((85, 0), (0, 85), (85, 95), (0, 0)):
            cfg = self._settings(soft=soft, hard=hard)
            assert cfg.disk_soft_limit_new_sessions_pct == soft
            assert cfg.disk_reject_uploads_threshold_pct == hard
