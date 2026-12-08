"""Task 6.2 additions for the per-client stored-byte quota
(server-public-launch-hardening › server-storage-quotas › "Per-client
stored-byte quota").

Complements tests/test_storage_quota_gates.py — which already covers the
creation gate AT exact quota, the chunk/resource crossing refusals' error
code, the within-quota happy path, expired exclusion at CREATION and the
disabled-gate behaviour — with the residual spec-scenario gaps:

  * creation refusal ABOVE the quota reports the true (uncapped) usage
  * the resource-upload crossing refusal carries ``used_bytes`` and
    ``quota_bytes`` in its 507 body and persists no file and no row
    (spec scenario "Upload crossing the quota is refused")
  * the exact-fill boundary: an upload landing exactly AT the quota is
    allowed ("reaching it exactly is allowed"), one byte over is refused
  * expired sessions are excluded from the UPLOAD-path usage measurement
    too, not only at creation

Runs against the shared real-SQLite ``sqlite_db`` fixture (conftest.py).
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.config import settings
from app.models.client import Client
from app.models.resource import Resource
from app.models.session import Session, SessionStatus

# ---------------------------------------------------------------------------
# Seeds and helpers (same shapes as test_storage_quota_gates.py)
# ---------------------------------------------------------------------------

NOW = datetime.now(timezone.utc)

KB = 1024
MB = 1024 * 1024


async def _seed_client(factory, client_id="quota-client") -> Client:
    client = Client(id=client_id, api_key="key-quota")
    async with factory() as db:
        db.add(client)
        await db.commit()
    return client


async def _seed_session(
    factory,
    session_id,
    client_id="quota-client",
    *,
    status=SessionStatus.SCRAPING,
    total_size=0,
) -> Session:
    session = Session(
        id=session_id,
        client_id=client_id,
        url="https://example.com/page",
        status=status,
        total_size=total_size,
        expires_at=NOW + timedelta(days=3),
    )
    async with factory() as db:
        db.add(session)
        await db.commit()
    return session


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


def _quota_mb(monkeypatch, mb: int | float, session_mb: int = 100) -> None:
    """Enable the per-client quota on the REAL settings object (the one
    app.services.quota reads)."""
    monkeypatch.setattr(settings, "max_storage_per_client_mb", mb)
    monkeypatch.setattr(settings, "max_session_size_mb", session_mb)


def _create_body(url="https://example.com/page"):
    from app.api.routes.sessions import CreateSessionRequest

    return CreateSessionRequest(url=url)


async def _count(factory, model) -> int:
    async with factory() as db:
        return (await db.execute(
            select(func.count()).select_from(model)
        )).scalar() or 0


@pytest.fixture
def _limiter_ok():
    with patch(
        "app.api.routes.resources.resource_upload_limiter"
    ) as limiter:
        limiter.is_allowed.return_value = (True, 0)
        yield limiter


# ---------------------------------------------------------------------------
# Creation refusal strictly ABOVE the quota
# ---------------------------------------------------------------------------


class TestCreationAboveQuota:
    @pytest.fixture
    def _storage(self, tmp_path, monkeypatch):
        """Dedicated storage root (subdir of tmp_path — the sqlite fixture
        keeps test.db in tmp_path itself)."""
        storage = tmp_path / "storage"
        monkeypatch.setattr(settings, "storage_root", str(storage))
        return storage

    @pytest.mark.asyncio
    async def test_above_quota_refused_reports_true_usage(
        self, sqlite_db, tmp_path, monkeypatch, _storage
    ):
        """The at-quota boundary is covered by test_storage_quota_gates;
        this pins the strictly-above branch: usage over the quota still
        refuses with the TRUE usage in ``used_bytes`` (not clamped to the
        quota), and creates no row and no directory."""
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _quota_mb(monkeypatch, 1)
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-over", total_size=2 * MB)

        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await create_session(_create_body(), client=client, db=db)

        detail = exc.value.detail
        assert exc.value.status_code == 507
        assert detail["error"] == "storage_quota_exceeded"
        assert detail["used_bytes"] == 2 * MB
        assert detail["quota_bytes"] == 1 * MB
        assert await _count(factory, Session) == 1
        assert not _storage.exists()


# ---------------------------------------------------------------------------
# Upload crossing refusal carries used_bytes / quota_bytes, persists nothing
# ---------------------------------------------------------------------------


class TestUploadCrossingRefusalBody:
    @pytest.mark.asyncio
    async def test_gzip_crossing_refusal_carries_quota_fields(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok
    ):
        """Spec scenario "Upload crossing the quota is refused" (scaled to
        KB): a client 1 KB under its quota uploads 2 KB — the pre-write
        gate refuses with ``used_bytes`` AND ``quota_bytes`` and neither a
        file nor a resource row is persisted."""
        import gzip as gzip_mod

        from app.api.routes.resources import upload_resource

        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        _quota_mb(monkeypatch, 1)
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-full", total_size=1023 * KB)
        await _seed_session(factory, "sess-res", total_size=0)

        payload = b"\x00" * (2 * KB)  # inflates to 2 KB
        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await upload_resource(
                    session_id="sess-res",
                    request=MagicMock(),
                    file=_AsyncUploadFile(gzip_mod.compress(payload)),
                    path="a.bin",
                    originalUrl="https://example.com/a.bin",
                    contentType="application/octet-stream",
                    x_content_gzipped=True,
                    client=client,
                    db=db,
                )

        detail = exc.value.detail
        assert exc.value.status_code == 507
        assert detail["error"] == "storage_quota_exceeded"
        assert detail["used_bytes"] == 1023 * KB
        assert detail["quota_bytes"] == 1 * MB
        assert await _count(factory, Resource) == 0
        res_dir = tmp_path / "sess-res" / "resources"
        assert not res_dir.exists() or list(res_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# Exact-fill boundary: reaching the quota exactly is allowed
# ---------------------------------------------------------------------------


class TestUploadExactFillBoundary:
    @pytest.fixture
    def _env(self, sqlite_db, tmp_path, monkeypatch):
        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        _quota_mb(monkeypatch, 1)
        return factory

    @pytest.mark.asyncio
    async def test_upload_landing_exactly_at_quota_is_allowed(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok, _env
    ):
        """used + incoming == quota is NOT a crossing (the gate refuses
        only what pushes the client OVER its quota): 1022 KB stored + a
        2 KB upload lands exactly on the 1 MB quota → stored."""
        from app.api.routes.resources import upload_resource

        factory = _env
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-full", total_size=1022 * KB)
        await _seed_session(factory, "sess-res", total_size=0)

        payload = b"z" * (2 * KB)
        async with factory() as db:
            resp = await upload_resource(
                session_id="sess-res",
                request=MagicMock(),
                file=_AsyncUploadFile(payload),
                path="a.bin",
                originalUrl="https://example.com/a.bin",
                contentType="application/octet-stream",
                x_content_gzipped=False,
                client=client,
                db=db,
            )
            await db.commit()

        assert resp.size == 2 * KB
        assert await _count(factory, Resource) == 1

    @pytest.mark.asyncio
    async def test_upload_one_byte_over_quota_is_refused(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok, _env
    ):
        """The mirror image: one byte more crosses the quota → 507 with the
        gate-time usage, and nothing is persisted."""
        from app.api.routes.resources import upload_resource

        factory = _env
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-full", total_size=1022 * KB)
        await _seed_session(factory, "sess-res", total_size=0)

        payload = b"z" * (2 * KB + 1)
        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await upload_resource(
                    session_id="sess-res",
                    request=MagicMock(),
                    file=_AsyncUploadFile(payload),
                    path="a.bin",
                    originalUrl="https://example.com/a.bin",
                    contentType="application/octet-stream",
                    x_content_gzipped=False,
                    client=client,
                    db=db,
                )

        detail = exc.value.detail
        assert exc.value.status_code == 507
        assert detail["error"] == "storage_quota_exceeded"
        assert detail["used_bytes"] == 1022 * KB
        assert detail["quota_bytes"] == 1 * MB
        assert await _count(factory, Resource) == 0
        res_dir = tmp_path / "sess-res" / "resources"
        assert not res_dir.exists() or list(res_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# Expired sessions excluded from the UPLOAD-path usage measurement
# ---------------------------------------------------------------------------


class TestExpiredExcludedFromUploadMeasurement:
    @pytest.fixture
    def _env(self, sqlite_db, tmp_path, monkeypatch):
        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        _quota_mb(monkeypatch, 1)
        return factory

    @pytest.mark.asyncio
    async def test_expired_session_bytes_do_not_block_upload(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok, _env
    ):
        """An EXPIRED sibling session holding 900 KB does not count: with a
        100 KB live session, a 24 KB + 1 B upload stays under the 1 MB
        quota and is stored (had the expired bytes counted, 1000 KB +
        24 KB + 1 B would refuse)."""
        from app.api.routes.resources import upload_resource

        factory = _env
        client = await _seed_client(factory)
        await _seed_session(
            factory, "sess-expired",
            status=SessionStatus.EXPIRED, total_size=900 * KB,
        )
        await _seed_session(factory, "sess-live", total_size=100 * KB)
        await _seed_session(factory, "sess-res", total_size=0)

        payload = b"z" * (24 * KB + 1)
        async with factory() as db:
            resp = await upload_resource(
                session_id="sess-res",
                request=MagicMock(),
                file=_AsyncUploadFile(payload),
                path="a.bin",
                originalUrl="https://example.com/a.bin",
                contentType="application/octet-stream",
                x_content_gzipped=False,
                client=client,
                db=db,
            )
            await db.commit()

        assert resp.size == len(payload)
        assert await _count(factory, Resource) == 1

    @pytest.mark.asyncio
    async def test_same_bytes_when_live_do_block_upload(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok, _env
    ):
        """The discriminating mirror: the identical 900 KB sibling in a
        LIVE status IS counted — the same 24 KB + 1 B upload now crosses
        the quota (1000 KB stored + 24 KB + 1 B > 1 MB) and is refused
        with the combined 1000 KB usage."""
        from app.api.routes.resources import upload_resource

        factory = _env
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-live2", total_size=900 * KB)
        await _seed_session(factory, "sess-live", total_size=100 * KB)
        await _seed_session(factory, "sess-res", total_size=0)

        payload = b"z" * (24 * KB + 1)
        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await upload_resource(
                    session_id="sess-res",
                    request=MagicMock(),
                    file=_AsyncUploadFile(payload),
                    path="a.bin",
                    originalUrl="https://example.com/a.bin",
                    contentType="application/octet-stream",
                    x_content_gzipped=False,
                    client=client,
                    db=db,
                )

        detail = exc.value.detail
        assert exc.value.status_code == 507
        assert detail["error"] == "storage_quota_exceeded"
        assert detail["used_bytes"] == 1000 * KB
        assert detail["quota_bytes"] == 1 * MB
        assert await _count(factory, Resource) == 0
