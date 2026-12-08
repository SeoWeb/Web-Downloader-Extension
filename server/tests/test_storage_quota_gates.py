"""Quick verification for server-public-launch-hardening tasks 2.1/2.2/2.3/2.6.

Covers:
  * 2.1 — per-client stored-byte quota at session creation (507
    ``storage_quota_exceeded`` with ``used_bytes`` / ``quota_bytes``; no
    session row or directory created; expired sessions excluded).
  * 2.2 — the same quota in the resource-upload (pre-write, gzip known-size
    and non-gzip mid-stream, plus the under-lock re-measure) and HTML-chunk
    pre-write gates, refused before any file or row is persisted.
  * 2.3 — the global soft limit for new sessions only (507
    ``storage_soft_limit`` + ``Retry-After``; fail-open probe; uploads to
    existing sessions unaffected).
  * 2.6 — the client-row admission lock: FOR UPDATE for MySQL, no-op on
    SQLite (dialect-gated via the session bind).

Runs against the shared real-SQLite ``sqlite_db`` fixture (conftest.py).
"""

import gzip
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects import mysql as sa_mysql

from app.config import settings
from app.models.client import Client
from app.models.html_chunk import HtmlChunk
from app.models.resource import Resource
from app.models.session import Session, SessionStatus
from app.services import quota

# ---------------------------------------------------------------------------
# Seeds and helpers
# ---------------------------------------------------------------------------

NOW = datetime.now(timezone.utc)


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


def _body(url="https://example.com/page"):
    from app.api.routes.sessions import CreateSessionRequest

    return CreateSessionRequest(url=url)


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


async def _count(factory, model) -> int:
    async with factory() as db:
        return (await db.execute(
            select(func.count()).select_from(model)
        )).scalar() or 0


# ---------------------------------------------------------------------------
# 2.1 — session creation refuses at/above the per-client quota
# ---------------------------------------------------------------------------


class TestSessionCreationQuota:
    @pytest.fixture
    def _storage(self, tmp_path, monkeypatch):
        """Dedicated storage root (subdir of tmp_path — the sqlite fixture
        keeps test.db in tmp_path itself)."""
        storage = tmp_path / "storage"
        monkeypatch.setattr(settings, "storage_root", str(storage))
        return storage

    @pytest.mark.asyncio
    async def test_creation_at_quota_refused_507_no_row_no_dir(
        self, sqlite_db, tmp_path, monkeypatch, _storage
    ):
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _quota_mb(monkeypatch, 1)  # 1 MB quota
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-full", total_size=1024 * 1024)

        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await create_session(_body(), client=client, db=db)

        detail = exc.value.detail
        assert exc.value.status_code == 507
        assert detail["error"] == "storage_quota_exceeded"
        assert detail["used_bytes"] == 1024 * 1024
        assert detail["quota_bytes"] == 1024 * 1024
        assert detail["api_version"] == "v1"
        # No session row beyond the seeded one, no directory.
        assert await _count(factory, Session) == 1
        assert not _storage.exists()

    @pytest.mark.asyncio
    async def test_creation_below_quota_succeeds(
        self, sqlite_db, tmp_path, monkeypatch, _storage
    ):
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _quota_mb(monkeypatch, 1)
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-half", total_size=512 * 1024)

        async with factory() as db:
            resp = await create_session(_body(), client=client, db=db)
            await db.commit()

        assert resp.id
        assert await _count(factory, Session) == 2
        assert os.path.isdir(str(_storage / resp.id / "resources"))

    @pytest.mark.asyncio
    async def test_expired_sessions_do_not_count(
        self, sqlite_db, tmp_path, monkeypatch, _storage
    ):
        """Expired 5 GB + non-expired 1 MB against a 1 MB quota: measured
        usage is 1 MB (expired excluded) → refused, with used_bytes = 1 MB;
        with only an expired session the creation succeeds."""
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _quota_mb(monkeypatch, 1)
        client = await _seed_client(factory)
        await _seed_session(
            factory, "sess-old-expired",
            status=SessionStatus.EXPIRED, total_size=5 * 1024 * 1024,
        )
        await _seed_session(factory, "sess-live", total_size=1024 * 1024)

        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await create_session(_body(), client=client, db=db)
        assert exc.value.detail["used_bytes"] == 1024 * 1024, (
            "expired sessions must not count toward the measured usage"
        )

        # Same client, only the expired 5 MB session: usage 0 → allowed.
        async with factory() as db:
            live = await db.get(Session, "sess-live")
            await db.delete(live)
            await db.commit()
        async with factory() as db:
            resp = await create_session(_body(), client=client, db=db)
            await db.commit()
        assert resp.id

    @pytest.mark.asyncio
    async def test_quota_disabled_never_refuses(
        self, sqlite_db, tmp_path, monkeypatch, _storage
    ):
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _quota_mb(monkeypatch, 0)  # disabled
        client = await _seed_client(factory)
        await _seed_session(
            factory, "sess-huge", total_size=100 * 1024 * 1024 * 1024
        )

        async with factory() as db:
            resp = await create_session(_body(), client=client, db=db)
            await db.commit()
        assert resp.id


# ---------------------------------------------------------------------------
# 2.2 — HTML chunk pre-write gate (under the session lock)
# ---------------------------------------------------------------------------


def _chunk_body(html="<html><body>p</body></html>", scroll_index=1):
    from app.api.routes.html import HtmlChunkRequest

    return HtmlChunkRequest(
        html=html, scrollIndex=scroll_index, pageType="main", pageUrl=None,
    )


class TestHtmlChunkQuotaGate:
    @pytest.mark.asyncio
    async def test_chunk_crossing_quota_refused_no_row_no_file(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        from app.api.routes.html import upload_html_chunk

        _engine, factory = sqlite_db
        _quota_mb(monkeypatch, 1)
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        client = await _seed_client(factory)
        # Another session of the same client holds 1023 KB → 1 KB headroom.
        await _seed_session(
            factory, "sess-other", total_size=1023 * 1024
        )
        await _seed_session(factory, "sess-chunk", total_size=0)

        html = "<html><body>" + "x" * (2 * 1024) + "</body></html>"
        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await upload_html_chunk(
                    "sess-chunk", body=_chunk_body(html),
                    client=client, db=db,
                )

        assert exc.value.status_code == 507
        detail = exc.value.detail
        assert detail["error"] == "storage_quota_exceeded"
        assert detail["used_bytes"] == 1023 * 1024  # other sessions only
        assert detail["quota_bytes"] == 1024 * 1024
        # Persisted nothing: no chunk row, no file.
        assert await _count(factory, HtmlChunk) == 0
        assert not (tmp_path / "sess-chunk" / "chunks").exists()

    @pytest.mark.asyncio
    async def test_chunk_within_quota_succeeds(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        from app.api.routes.html import upload_html_chunk

        _engine, factory = sqlite_db
        _quota_mb(monkeypatch, 1)
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        client = await _seed_client(factory)
        await _seed_session(
            factory, "sess-other", total_size=512 * 1024
        )
        await _seed_session(factory, "sess-chunk", total_size=0)

        async with factory() as db:
            resp = await upload_html_chunk(
                "sess-chunk", body=_chunk_body(),
                client=client, db=db,
            )
            await db.commit()

        assert resp.deduplicated is False
        assert await _count(factory, HtmlChunk) == 1

    @pytest.mark.asyncio
    async def test_chunk_replacement_charged_net_growth(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        """A replacement is charged its NET growth: filling the session to
        500 KB of a ~614 KB client budget, then replacing the 100 KB chunk
        with a 200 KB one (+100 KB net) is allowed — charging the raw 200 KB
        would wrongly refuse it."""
        from app.api.routes.html import upload_html_chunk

        _engine, factory = sqlite_db
        _quota_mb(monkeypatch, 0.6)  # 629 145 bytes
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-chunk", total_size=0)

        def _html(n: int) -> str:
            return "<html><body>" + "x" * n + "</body></html>"

        async with factory() as db:
            await upload_html_chunk(
                "sess-chunk", body=_chunk_body(_html(100 * 1024 - 26), 1),
                client=client, db=db,
            )
            await upload_html_chunk(
                "sess-chunk", body=_chunk_body(_html(400 * 1024 - 26), 2),
                client=client, db=db,
            )
            await db.commit()

        async with factory() as db:
            resp = await upload_html_chunk(
                "sess-chunk", body=_chunk_body(_html(200 * 1024 - 26), 1),
                client=client, db=db,
            )
            await db.commit()
        assert resp.replaced is True


# ---------------------------------------------------------------------------
# 2.2 — resource upload gates (pre-write / gzip / mid-stream / under lock)
# ---------------------------------------------------------------------------


@pytest.fixture
def _limiter_ok():
    with patch(
        "app.api.routes.resources.resource_upload_limiter"
    ) as limiter:
        limiter.is_allowed.return_value = (True, 0)
        yield limiter


def _resource_env(sqlite_db, tmp_path, monkeypatch, quota_mb=1, session_mb=100):
    _engine, factory = sqlite_db
    _quota_mb(monkeypatch, quota_mb, session_mb=session_mb)
    monkeypatch.setattr(settings, "storage_root", str(tmp_path))
    return factory


class TestResourceUploadQuotaGate:
    @pytest.mark.asyncio
    async def test_at_quota_refused_before_any_file_or_row(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok
    ):
        from app.api.routes.resources import upload_resource

        factory = _resource_env(sqlite_db, tmp_path, monkeypatch, quota_mb=1)
        client = await _seed_client(factory)
        # Another session of the same client is AT the quota already.
        await _seed_session(
            factory, "sess-full", total_size=1024 * 1024
        )
        await _seed_session(factory, "sess-res", total_size=0)

        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await upload_resource(
                    session_id="sess-res",
                    request=MagicMock(),
                    file=_AsyncUploadFile(b"z" * 2048),
                    path="a.bin",
                    originalUrl="https://example.com/a.bin",
                    contentType="application/octet-stream",
                    x_content_gzipped=False,
                    client=client,
                    db=db,
                )

        assert exc.value.status_code == 507
        assert exc.value.detail["error"] == "storage_quota_exceeded"
        assert exc.value.detail["used_bytes"] == 1024 * 1024
        assert exc.value.detail["quota_bytes"] == 1024 * 1024
        assert await _count(factory, Resource) == 0
        # Nothing was created on disk at all.
        assert not (tmp_path / "sess-res").exists()

    @pytest.mark.asyncio
    async def test_non_gzip_mid_stream_crossing_refused_507(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok
    ):
        """Below quota at gate time, payload crosses it → mid-stream abort,
        partial file removed (persist nothing)."""
        from app.api.routes.resources import upload_resource

        factory = _resource_env(sqlite_db, tmp_path, monkeypatch, quota_mb=1)
        client = await _seed_client(factory)
        await _seed_session(
            factory, "sess-full", total_size=1023 * 1024  # 1 KB headroom
        )
        await _seed_session(factory, "sess-res", total_size=0)

        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await upload_resource(
                    session_id="sess-res",
                    request=MagicMock(),
                    file=_AsyncUploadFile(b"z" * (32 * 1024)),
                    path="a.bin",
                    originalUrl="https://example.com/a.bin",
                    contentType="application/octet-stream",
                    x_content_gzipped=False,
                    client=client,
                    db=db,
                )

        assert exc.value.status_code == 507
        assert exc.value.detail["error"] == "storage_quota_exceeded"
        assert await _count(factory, Resource) == 0
        res_dir = tmp_path / "sess-res" / "resources"
        assert not res_dir.exists() or os.listdir(res_dir) == []

    @pytest.mark.asyncio
    async def test_gzip_crossing_refused_before_write(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok
    ):
        from app.api.routes.resources import upload_resource

        factory = _resource_env(sqlite_db, tmp_path, monkeypatch, quota_mb=1)
        client = await _seed_client(factory)
        await _seed_session(
            factory, "sess-full", total_size=1023 * 1024  # 1 KB headroom
        )
        await _seed_session(factory, "sess-res", total_size=0)

        payload = bytes(range(256)) * 128  # 32 KB inflates over headroom
        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await upload_resource(
                    session_id="sess-res",
                    request=MagicMock(),
                    file=_AsyncUploadFile(gzip.compress(payload)),
                    path="a.bin",
                    originalUrl="https://example.com/a.bin",
                    contentType="application/octet-stream",
                    x_content_gzipped=True,
                    client=client,
                    db=db,
                )

        assert exc.value.status_code == 507
        assert exc.value.detail["error"] == "storage_quota_exceeded"
        assert await _count(factory, Resource) == 0
        res_dir = tmp_path / "sess-res" / "resources"
        assert not res_dir.exists() or os.listdir(res_dir) == []

    @pytest.mark.asyncio
    async def test_within_quota_upload_stored_no_double_counting(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok
    ):
        """Spec scenario 'Upload within quota succeeds', and the gate must
        NOT double-count the in-flight session's own bytes: the session's
        stored bytes appear both in its total_size column and in the live
        measured total, but only the measured total is added to the other
        sessions' usage."""
        from app.api.routes.resources import upload_resource

        factory = _resource_env(
            sqlite_db, tmp_path, monkeypatch, quota_mb=1500, session_mb=1500,
        )
        client = await _seed_client(factory)
        # The in-flight session itself already holds 1 GB (row accounting
        # AND the live resources table agree).
        await _seed_session(
            factory, "sess-res", total_size=1024 * 1024 * 1024
        )
        async with factory() as db:
            db.add(Resource(
                session_id="sess-res",
                original_url="https://example.com/big.bin",
                url_hash="h-big", local_path="big.bin",
                storage_path=str(tmp_path / "big"),
                content_type="application/octet-stream",
                size=1024 * 1024 * 1024,
            ))
            await db.commit()

        async with factory() as db:
            resp = await upload_resource(
                session_id="sess-res",
                request=MagicMock(),
                file=_AsyncUploadFile(b"z" * (10 * 1024)),
                path="more.bin",
                originalUrl="https://example.com/more.bin",
                contentType="application/octet-stream",
                x_content_gzipped=False,
                client=client,
                db=db,
            )
            await db.commit()

        assert resp.deduplicated is False
        assert resp.size == 10 * 1024
        assert await _count(factory, Resource) == 2

    @pytest.mark.asyncio
    async def test_quota_disabled_mocked_settings_keep_handler_working(
        self, sqlite_db, tmp_path, monkeypatch, _limiter_ok
    ):
        """With a MagicMock settings object (scripted unit-test style) the
        gate is disabled and the upload path behaves exactly as before."""
        from app.api.routes.resources import upload_resource

        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        monkeypatch.setattr(settings, "max_session_size_mb", 100)
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-res", total_size=0)

        with patch("app.api.routes.resources.settings") as cfg:
            cfg.max_session_size_mb = 100
            cfg.storage_root = str(tmp_path)
            async with factory() as db:
                resp = await upload_resource(
                    session_id="sess-res",
                    request=MagicMock(),
                    file=_AsyncUploadFile(b"payload"),
                    path="a.bin",
                    originalUrl="https://example.com/a.bin",
                    contentType="application/octet-stream",
                    x_content_gzipped=False,
                    client=client,
                    db=db,
                )
        assert resp.size == len(b"payload")


# ---------------------------------------------------------------------------
# 2.3 — global soft limit for NEW sessions only
# ---------------------------------------------------------------------------


class TestDiskSoftLimit:
    @pytest.fixture
    def _soft_limit_on(self, monkeypatch):
        monkeypatch.setattr(settings, "disk_soft_limit_new_sessions_pct", 85)
        monkeypatch.setattr(settings, "disk_reject_uploads_threshold_pct", 95)
        quota.reset_disk_cache()
        yield
        quota.reset_disk_cache()

    def _disk_pct(self, monkeypatch, value):
        monkeypatch.setattr(quota, "_disk_usage_pct", lambda: value)

    @pytest.mark.asyncio
    async def test_creation_refused_with_retry_after(
        self, sqlite_db, tmp_path, monkeypatch, _soft_limit_on
    ):
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        _quota_mb(monkeypatch, 0)
        self._disk_pct(monkeypatch, 87.0)
        client = await _seed_client(factory)

        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await create_session(_body(), client=client, db=db)

        assert exc.value.status_code == 507
        assert exc.value.detail["error"] == "storage_soft_limit"
        assert exc.value.headers["Retry-After"] == "600"
        assert await _count(factory, Session) == 0

    @pytest.mark.asyncio
    async def test_below_soft_limit_creation_succeeds(
        self, sqlite_db, tmp_path, monkeypatch, _soft_limit_on
    ):
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        _quota_mb(monkeypatch, 0)
        self._disk_pct(monkeypatch, 84.9)
        client = await _seed_client(factory)

        async with factory() as db:
            resp = await create_session(_body(), client=client, db=db)
            await db.commit()
        assert resp.id

    @pytest.mark.asyncio
    async def test_failed_probe_is_fail_open(
        self, sqlite_db, tmp_path, monkeypatch, _soft_limit_on
    ):
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        _quota_mb(monkeypatch, 0)

        def _boom():
            raise OSError("statvfs failed")

        monkeypatch.setattr(quota, "_disk_usage_pct", _boom)
        client = await _seed_client(factory)

        async with factory() as db:
            resp = await create_session(_body(), client=client, db=db)
            await db.commit()
        assert resp.id

    @pytest.mark.asyncio
    async def test_upload_to_existing_session_not_soft_limited(
        self, sqlite_db, tmp_path, monkeypatch, _soft_limit_on, _limiter_ok
    ):
        """Spec scenario 'In-flight session continues under soft limit'."""
        from app.api.routes.resources import upload_resource

        _engine, factory = sqlite_db
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        _quota_mb(monkeypatch, 0)
        self._disk_pct(monkeypatch, 87.0)
        client = await _seed_client(factory)
        await _seed_session(factory, "sess-live", total_size=0)

        async with factory() as db:
            resp = await upload_resource(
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
            await db.commit()
        assert resp.size == len(b"in-flight-bytes")


# ---------------------------------------------------------------------------
# 2.6 — dialect-gated client-row admission lock
# ---------------------------------------------------------------------------


class _BindSpy:
    """Wraps a real AsyncSession, overriding get_bind() and recording
    execute() calls so the FOR UPDATE dialect gate can be asserted."""

    def __init__(self, db, dialect_name: str):
        self._db = db
        self._dialect_name = dialect_name
        self.executed = []

    def get_bind(self):
        class _Dialect:
            name = self._dialect_name

        class _Bind:
            dialect = _Dialect()

        return _Bind()

    def __getattr__(self, item):
        return getattr(self._db, item)


class TestClientRowAdmissionLock:
    @pytest.mark.asyncio
    async def test_sqlite_bind_is_a_no_op(self, sqlite_db):
        _engine, factory = sqlite_db
        client = await _seed_client(factory)
        async with factory() as db:
            spy = _BindSpy(db, "sqlite")
            await quota.lock_client_for_session_admission(spy, client.id)
            assert spy.executed == [], "SQLite must not run the lock"

    @pytest.mark.asyncio
    async def test_mysql_bind_runs_for_update(self, sqlite_db):
        _engine, factory = sqlite_db
        client = await _seed_client(factory)
        async with factory() as db:
            spy = _BindSpy(db, "mysql")

            async def _record(stmt, *a, **kw):
                spy.executed.append(stmt)
                return MagicMock()

            spy.execute = _record
            await quota.lock_client_for_session_admission(spy, client.id)

        assert len(spy.executed) == 1
        compiled = str(spy.executed[0].compile(
            dialect=sa_mysql.dialect(),
            compile_kwargs={"literal_binds": True},
        ))
        assert "FOR UPDATE" in compiled
        assert client.id in compiled

    @pytest.mark.asyncio
    async def test_counts_insert_commit_share_one_transaction(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        """Behavioral check: after the admission lock the counts, insert and
        commit succeed in the same transaction (SQLite no-op lock path)."""
        from app.api.routes.sessions import create_session

        _engine, factory = sqlite_db
        _quota_mb(monkeypatch, 1)
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        client = await _seed_client(factory)

        async with factory() as db:
            resp = await create_session(_body(), client=client, db=db)
            await db.commit()
        assert await _count(factory, Session) == 1
        assert resp.id
