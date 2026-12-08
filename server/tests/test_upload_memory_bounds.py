"""Tests for server-public-launch-hardening tasks 4.1–4.3 (upload memory bounds).

  4.1 Streaming bounded gzip decompression (D6): the compressed body is
      spooled to ``<session>/.incoming/<uuid>.gz`` in 64 KB chunks and
      decompressed in a worker thread straight into the destination file
      with a running cap counter. Correct output, 413 on cap crossing,
      400 on malformed/truncated streams, temp files removed on EVERY path.

  4.2 Heavy-upload concurrency semaphore (D7): one process-wide gate
      covers gzip resource uploads, HTML chunk uploads and multipart parts
      above Starlette's spool threshold; a request that cannot get a slot
      within heavy_upload_wait_seconds receives 503 ``server_busy`` +
      ``Retry-After`` before anything is read or persisted. Tiny requests
      are never gated.

  4.3 Encode-once (D8): the HTML chunk handler encodes the chunk to bytes
      once and reuses the result for ``chunk_size`` and ``content_hash``.

Implementation note: the module-level ``engine`` in app/db/database.py
requires aiomysql (not installed in the test environment), so the module is
stubbed via sys.modules before importing the routes — same convention as
test_resource_upload.py, whose mock helpers are replicated here.
"""

import sys
from unittest.mock import MagicMock

# Stub the database module before any route import triggers engine creation
sys.modules.setdefault("app.db.database", MagicMock())

import gzip as _gzip  # noqa: E402  (must come after sys.modules patch)
import hashlib  # noqa: E402
import os  # noqa: E402
import time  # noqa: E402
from contextlib import contextmanager  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from unittest.mock import AsyncMock, patch  # noqa: E402

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app.api.routes.html import HtmlChunkRequest, upload_html_chunk  # noqa: E402
from app.api.routes.resources import (  # noqa: E402
    _decompress_bounded,
    _decompress_file_bounded,
    _GzipBombError,
    upload_resource,
)
from app.models.session import SessionStatus  # noqa: E402
from app.services.upload_guard import (  # noqa: E402
    HEAVY_UPLOAD_RETRY_AFTER_SECONDS,
    heavy_upload_gate,
)


# ---------------------------------------------------------------------------
# Mock helpers (same convention as test_resource_upload.py)
# ---------------------------------------------------------------------------


class _AsyncUploadFile:
    """Minimal async-compatible upload file stub for testing."""

    def __init__(self, content: bytes, filename: str = "test.bin"):
        self._buf = content
        self._pos = 0
        self.filename = filename

    async def read(self, size: int = -1) -> bytes:
        if size == -1:
            chunk = self._buf[self._pos :]
            self._pos = len(self._buf)
        else:
            chunk = self._buf[self._pos : self._pos + size]
            self._pos += len(chunk)
        return chunk


def _mock_session(
    session_id: str = "test-session",
    client_id: str = "test-client",
    status: SessionStatus = SessionStatus.SCRAPING,
) -> MagicMock:
    s = MagicMock()
    s.id = session_id
    s.client_id = client_id
    s.status = status
    return s


def _scalar_one(value) -> MagicMock:
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
    return r


def _scalars_first(value) -> MagicMock:
    r = MagicMock()
    r.scalars.return_value.first.return_value = value
    return r


def _scalars_all(value) -> MagicMock:
    r = MagicMock()
    r.scalars.return_value.all.return_value = value
    return r


def _scalar(value) -> MagicMock:
    r = MagicMock()
    r.scalar.return_value = value
    return r


def _mock_db(*execute_returns) -> AsyncMock:
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=list(execute_returns))
    db.flush = AsyncMock()
    db.rollback = AsyncMock()
    db.add = MagicMock()
    return db


def _gz(payload: bytes) -> bytes:
    return _gzip.compress(payload)


def _assert_no_temp_leftovers(storage_root: str, session_id: str) -> None:
    """No ``.incoming`` dir and no ``*.gz`` file anywhere under the session."""
    session_dir = os.path.join(storage_root, session_id)
    assert not os.path.exists(os.path.join(session_dir, ".incoming"))
    leftovers = [
        os.path.join(root, name)
        for root, _dirs, files in os.walk(session_dir)
        for name in files
        if name.endswith(".gz")
    ]
    assert leftovers == [], f"temporary gzip files leaked: {leftovers}"


# ---------------------------------------------------------------------------
# 4.1 — streaming file decompressor unit checks
# ---------------------------------------------------------------------------


class TestDecompressFileBounded:
    """The streaming core: exact output, cap abort, malformed/truncated."""

    def _run(self, tmp_path, blob: bytes, cap: int) -> tuple[int, bytes]:
        src = os.path.join(str(tmp_path), "in.gz")
        dst = os.path.join(str(tmp_path), "out")
        with open(src, "wb") as f:
            f.write(blob)
        written = _decompress_file_bounded(src, dst, cap)
        with open(dst, "rb") as f:
            return written, f.read()

    def test_exact_roundtrip_across_64kb_boundaries(self, tmp_path):
        # Sizes straddling the 64 KB read: output must match byte-for-byte.
        for size in (0, 1, 65_535, 65_536, 65_537, 200_000):
            payload = os.urandom(size)
            written, got = self._run(tmp_path, _gz(payload), 64 * 1024 * 1024)
            assert got == payload
            assert written == size

    def test_multi_member_unaligned_boundaries(self, tmp_path):
        p1, p2 = os.urandom(150_000), os.urandom(70_000)
        blob = _gz(p1) + _gz(p2)  # member boundary NOT aligned to 64 KB
        written, got = self._run(tmp_path, blob, 64 * 1024 * 1024)
        assert got == p1 + p2
        assert written == len(p1) + len(p2)

    def test_cap_aborts_with_bomb_error(self, tmp_path):
        bomb = _gz(b"A" * 5_000_000)
        with pytest.raises(_GzipBombError):
            self._run(tmp_path, bomb, 1024 * 1024)

    def test_multimember_bomb_still_rejected(self, tmp_path):
        blob = _gz(b"a" * 2048) + _gz(b"b" * 5_000_000)
        with pytest.raises(_GzipBombError):
            self._run(tmp_path, blob, 1024 * 1024)

    def test_truncated_stream_raises_eof(self, tmp_path):
        blob = _gz(b"z" * 100_000)
        with pytest.raises(EOFError):
            self._run(tmp_path, blob[: len(blob) // 2], 1 << 20)

    def test_malformed_stream_raises_zlib_error(self, tmp_path):
        import zlib

        with pytest.raises(zlib.error):
            self._run(tmp_path, b"not-gzip-at-all", 1 << 20)

    def test_in_memory_wrapper_roundtrip(self):
        """_decompress_bounded stays usable over the streaming engine."""
        payload = b"y" * 4096
        assert _decompress_bounded(_gz(payload), 1 << 20) == payload


# ---------------------------------------------------------------------------
# 4.1 — handler: spool-to-session-temp + streaming decompress
# ---------------------------------------------------------------------------


class TestStreamingGzipHandler:
    """upload_resource's gzip path streams via <session>/.incoming/<uuid>.gz."""

    @contextmanager
    def _patched_handler(self, storage_root: str, inflate_mb: int = 1):
        """Patch resources.py's settings/limiter/owner the established way."""
        with patch("app.api.routes.resources.settings") as cfg, \
             patch("app.api.routes.resources.resource_upload_limiter") as limiter, \
             patch("app.api.routes.resources.require_session_owner"):
            cfg.max_session_size_mb = 100
            cfg.max_resource_inflate_mb = inflate_mb
            cfg.max_resources_per_session = 10000
            cfg.storage_root = storage_root
            limiter.is_allowed.return_value = (True, 0)
            yield cfg, limiter

    async def _upload(self, db, storage_root, blob, session_id, client_id):
        return await upload_resource(
            session_id=session_id,
            request=MagicMock(),
            file=_AsyncUploadFile(blob, "page.css"),
            path="styles/page.css",
            originalUrl="https://example.com/page.css",
            contentType="text/css",
            x_content_gzipped=True,
            client=MagicMock(id=client_id),
            db=db,
        )

    @pytest.mark.asyncio
    async def test_multi_member_gzip_stored_exactly(self, tmp_path):
        """Correct inflated content (> 64 KB per member, unaligned member
        boundary), exact size accounting, no temp leftovers."""
        session_id, client_id = "sess-gz-stream", "client-gz-stream"
        storage_root = str(tmp_path)
        p1, p2 = os.urandom(150_000), os.urandom(70_000)
        blob = _gz(p1) + _gz(p2)

        db = _mock_db(
            _scalar_one(_mock_session(session_id, client_id)),  # session lookup
            _scalar(0),                                         # budget round-trip
            _scalar_one(None),                                  # dedup → no match
            MagicMock(),                                        # session row lock
            _scalar(0),                                         # locked budget
            MagicMock(),                                        # counter UPDATE
        )

        with self._patched_handler(storage_root, 1):
            response = await self._upload(db, storage_root, blob, session_id, client_id)

        assert response.deduplicated is False
        assert response.size == len(p1) + len(p2)

        resources_dir = os.path.join(storage_root, session_id, "resources")
        written = os.listdir(resources_dir)
        assert len(written) == 1
        with open(os.path.join(resources_dir, written[0]), "rb") as f:
            assert f.read() == p1 + p2

        _assert_no_temp_leftovers(storage_root, session_id)

    @pytest.mark.asyncio
    async def test_gzip_bomb_aborts_413_no_temp_leftovers(self, tmp_path):
        """~10 KB compressed inflating past the 1 MB cap → 413 mid-stream;
        no partial resource file and no temp file remains."""
        session_id, client_id = "sess-gz-bomb", "client-gz-bomb"
        storage_root = str(tmp_path)
        bomb = _gz(b"A" * (10 * 1024 * 1024))
        assert len(bomb) < 100_000

        db = _mock_db(
            _scalar_one(_mock_session(session_id, client_id)),  # session lookup
            _scalar(0),                                         # budget round-trip
        )

        with self._patched_handler(storage_root, 1):
            with pytest.raises(HTTPException) as exc:
                await self._upload(db, storage_root, bomb, session_id, client_id)

        assert exc.value.status_code == 413
        assert exc.value.detail["error"] == "inflated_size_exceeded"
        assert exc.value.detail["api_version"] == "v1"

        resources_dir = os.path.join(storage_root, session_id, "resources")
        assert not os.path.exists(resources_dir) or os.listdir(resources_dir) == []
        _assert_no_temp_leftovers(storage_root, session_id)
        db.flush.assert_not_called()

    @pytest.mark.asyncio
    async def test_compressed_payload_over_cap_aborts_413(self, tmp_path):
        """Incompressible payload larger than the cap never even finishes
        spooling: 413 with the compressed-payload detail, no leftovers."""
        session_id, client_id = "sess-gz-comp", "client-gz-comp"
        storage_root = str(tmp_path)
        blob = _gz(os.urandom(1_500_000))  # ~1.5 MB compressed > 1 MB cap
        assert len(blob) > 1024 * 1024

        db = _mock_db(
            _scalar_one(_mock_session(session_id, client_id)),  # session lookup
            _scalar(0),                                         # budget round-trip
        )

        with self._patched_handler(storage_root, 1):
            with pytest.raises(HTTPException) as exc:
                await self._upload(db, storage_root, blob, session_id, client_id)

        assert exc.value.status_code == 413
        assert exc.value.detail["error"] == "inflated_size_exceeded"
        assert "Compressed" in exc.value.detail["message"]
        resources_dir = os.path.join(storage_root, session_id, "resources")
        assert not os.path.exists(resources_dir) or os.listdir(resources_dir) == []
        _assert_no_temp_leftovers(storage_root, session_id)

    @pytest.mark.asyncio
    async def test_malformed_gzip_400_no_temp_leftovers(self, tmp_path):
        session_id, client_id = "sess-gz-bad", "client-gz-bad"
        storage_root = str(tmp_path)

        db = _mock_db(
            _scalar_one(_mock_session(session_id, client_id)),
            _scalar(0),
        )

        with self._patched_handler(storage_root, 1):
            with pytest.raises(HTTPException) as exc:
                await self._upload(
                    db, storage_root, b"not-gzip-at-all", session_id, client_id
                )

        assert exc.value.status_code == 400
        assert exc.value.detail["error"] == "decompression_failed"
        resources_dir = os.path.join(storage_root, session_id, "resources")
        assert not os.path.exists(resources_dir) or os.listdir(resources_dir) == []
        _assert_no_temp_leftovers(storage_root, session_id)

    @pytest.mark.asyncio
    async def test_truncated_gzip_400_no_temp_leftovers(self, tmp_path):
        session_id, client_id = "sess-gz-trunc", "client-gz-trunc"
        storage_root = str(tmp_path)
        blob = _gz(b"z" * 200_000)

        db = _mock_db(
            _scalar_one(_mock_session(session_id, client_id)),
            _scalar(0),
        )

        with self._patched_handler(storage_root, 1):
            with pytest.raises(HTTPException) as exc:
                await self._upload(
                    db, storage_root, blob[: len(blob) // 2], session_id, client_id
                )

        assert exc.value.status_code == 400
        assert exc.value.detail["error"] == "decompression_failed"
        _assert_no_temp_leftovers(storage_root, session_id)


# ---------------------------------------------------------------------------
# 4.2 — heavy-upload gate: unit + handler shedding
# ---------------------------------------------------------------------------


class TestHeavyUploadGate:
    """Process-wide gate semantics (acquire waits, timeout → False)."""

    @pytest.mark.asyncio
    async def test_acquire_release_cycle_and_timeout(self):
        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.3

            assert await heavy_upload_gate.acquire() is True  # slot taken
            started = time.monotonic()
            assert await heavy_upload_gate.acquire() is False  # shed
            elapsed = time.monotonic() - started
            # Waited (roughly) the configured window, then shed promptly.
            assert elapsed < 3, "timeout acquisition must not hang"

            heavy_upload_gate.release()
            assert await heavy_upload_gate.acquire() is True  # slot free again
            heavy_upload_gate.release()

    @pytest.mark.asyncio
    async def test_slot_context_manager_releases_on_error(self):
        from app.services.upload_guard import heavy_upload_slot

        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.3

            with pytest.raises(RuntimeError):
                async with heavy_upload_slot(True):
                    assert await heavy_upload_gate.acquire() is False  # held
                    raise RuntimeError("boom")
            # The slot survived the exception path released.
            assert await heavy_upload_gate.acquire() is True
            heavy_upload_gate.release()

            # required=False never gates, even when saturated.
            assert await heavy_upload_gate.acquire() is True
            async with heavy_upload_slot(False):
                pass  # no 503, no blocking
            heavy_upload_gate.release()


class TestHeavyUploadShedding503:
    """A request without a slot gets 503 server_busy + Retry-After and
    nothing was read or persisted (4.2 / D7)."""

    @pytest.mark.asyncio
    async def test_resource_upload_sheds_503_nothing_persisted(self, tmp_path):
        storage_root = str(tmp_path)
        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.05

            assert await heavy_upload_gate.acquire() is True  # saturate
            try:
                with pytest.raises(HTTPException) as exc:
                    await upload_resource(
                        session_id="sess-503",
                        request=MagicMock(),
                        file=_AsyncUploadFile(_gz(b"tiny"), "x.css"),
                        path="styles/x.css",
                        originalUrl="https://example.com/x.css",
                        contentType="text/css",
                        x_content_gzipped=True,
                        client=MagicMock(id="c"),
                        db=MagicMock(),
                    )
            finally:
                heavy_upload_gate.release()

        assert exc.value.status_code == 503
        assert exc.value.detail["error"] == "server_busy"
        assert exc.value.detail["api_version"] == "v1"
        assert (
            exc.value.headers["Retry-After"]
            == str(HEAVY_UPLOAD_RETRY_AFTER_SECONDS)
            == "5"
        )
        # Nothing persisted: not even a session directory was created.
        assert os.listdir(storage_root) == []

    @pytest.mark.asyncio
    async def test_html_chunk_upload_sheds_503_nothing_persisted(self, tmp_path):
        storage_root = str(tmp_path)
        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.05

            assert await heavy_upload_gate.acquire() is True  # saturate
            try:
                with pytest.raises(HTTPException) as exc:
                    await upload_html_chunk(
                        "sess-503-html",
                        body=HtmlChunkRequest(html="<html>x</html>", scrollIndex=0),
                        client=MagicMock(id="c"),
                        db=MagicMock(),
                    )
            finally:
                heavy_upload_gate.release()

        assert exc.value.status_code == 503
        assert exc.value.detail["error"] == "server_busy"
        assert exc.value.headers["Retry-After"] == "5"
        assert os.listdir(storage_root) == []

    @pytest.mark.asyncio
    async def test_small_multipart_not_gated_even_when_saturated(self, tmp_path):
        """Tiny (non-gzip, in-memory) parts must NOT take the gate: the
        upload proceeds normally while every slot is held."""
        session_id, client_id = "sess-small", "client-small"
        storage_root = str(tmp_path)

        existing = MagicMock()
        existing.id = "dup-id"
        existing.local_path = "images/dup.jpg"
        existing.size = 10

        db = _mock_db(
            _scalar_one(_mock_session(session_id, client_id)),  # session lookup
            _scalar(0),                                         # budget round-trip
            _scalar_one(existing),                              # dedup → hit
        )

        with patch("app.api.routes.resources.settings") as cfg, \
             patch("app.api.routes.resources.resource_upload_limiter") as limiter, \
             patch("app.api.routes.resources.require_session_owner"), \
             patch("app.services.upload_guard.settings") as gcfg:
            cfg.max_session_size_mb = 100
            cfg.max_resources_per_session = 10000
            cfg.storage_root = storage_root
            limiter.is_allowed.return_value = (True, 0)
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.05

            assert await heavy_upload_gate.acquire() is True  # saturate
            try:
                response = await upload_resource(
                    session_id=session_id,
                    request=MagicMock(),
                    file=_AsyncUploadFile(b"tiny", "tiny.bin"),
                    path="files/tiny.bin",
                    originalUrl="https://example.com/tiny.bin",
                    contentType="application/octet-stream",
                    x_content_gzipped=False,
                    client=MagicMock(id=client_id),
                    db=db,
                )
            finally:
                heavy_upload_gate.release()

        assert response.deduplicated is True

    @pytest.mark.asyncio
    async def test_slot_released_after_successful_gzip_upload(self, tmp_path):
        """The slot wrapped around the whole handler is free again after a
        successful upload (no leak through success paths)."""
        session_id, client_id = "sess-gz-free", "client-gz-free"
        storage_root = str(tmp_path)
        payload = os.urandom(150_000)

        db = _mock_db(
            _scalar_one(_mock_session(session_id, client_id)),
            _scalar(0),
            _scalar_one(None),
            MagicMock(),
            _scalar(0),
            MagicMock(),
        )

        with patch("app.api.routes.resources.settings") as cfg, \
             patch("app.api.routes.resources.resource_upload_limiter") as limiter, \
             patch("app.api.routes.resources.require_session_owner"), \
             patch("app.services.upload_guard.settings") as gcfg:
            cfg.max_session_size_mb = 100
            cfg.max_resource_inflate_mb = 50
            cfg.max_resources_per_session = 10000
            cfg.storage_root = storage_root
            limiter.is_allowed.return_value = (True, 0)
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.05

            response = await upload_resource(
                session_id=session_id,
                request=MagicMock(),
                file=_AsyncUploadFile(_gz(payload), "page.css"),
                path="styles/page.css",
                originalUrl="https://example.com/page.css",
                contentType="text/css",
                x_content_gzipped=True,
                client=MagicMock(id=client_id),
                db=db,
            )
            assert response.size == len(payload)
            # The gate was released by the handler: instantly acquirable.
            assert await heavy_upload_gate.acquire() is True
            heavy_upload_gate.release()


# ---------------------------------------------------------------------------
# 4.3 — encode-once: one bytes object feeds size + hash (SQLite-backed)
# ---------------------------------------------------------------------------


async def _seed_client_and_session(factory, session_id, client_id):
    from app.models.client import Client
    from app.models.session import Session

    async with factory() as db:
        db.add(Client(
            id=client_id,
            api_key=f"key-{client_id}",
            api_key_hash=Client.hash_key(f"key-{client_id}"),
        ))
        db.add(Session(
            id=session_id,
            client_id=client_id,
            url="https://example.com",
            status=SessionStatus.SCRAPING,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        await db.commit()


class TestEncodeOnce:
    @pytest.mark.asyncio
    async def test_chunk_size_and_hash_from_single_encode(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        """The stored chunk size, content_hash and response total_size all
        agree with ONE utf-8 encoding of the chunk (4.3 / D8)."""
        from sqlalchemy import select

        from app.config import settings
        from app.models.client import Client
        from app.models.html_chunk import HtmlChunk
        from app.models.session import Session
        from app.services.html_merger import html_merger_service

        _engine, factory = sqlite_db
        session_id, client_id = "sess-encode-once", "client-encode-once"
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))
        await _seed_client_and_session(factory, session_id, client_id)

        html = "<html><body>" + "x" * 100_000 + "</body></html>"
        html_bytes = html.encode("utf-8")
        expected_hash = hashlib.sha256(html_bytes).hexdigest()

        async with factory() as db:
            client = (await db.execute(
                select(Client).where(Client.id == client_id)
            )).scalar_one()
            try:
                resp = await upload_html_chunk(
                    session_id,
                    body=HtmlChunkRequest(html=html, scrollIndex=0),
                    client=client,
                    db=db,
                )
            finally:
                html_merger_service.remove_session_jobs(session_id)

        assert resp.chunk_count == 1
        assert resp.total_size == len(html_bytes)

        async with factory() as db:
            row = (await db.execute(
                select(HtmlChunk).where(HtmlChunk.session_id == session_id)
            )).scalar_one()
            assert row.size == len(html_bytes)
            assert row.content_hash == expected_hash
            sess = (await db.execute(
                select(Session).where(Session.id == session_id)
            )).scalar_one()
            assert sess.html_chunks == 1

        stored = os.path.join(
            str(tmp_path), session_id, "chunks", "main", "main", "0.html"
        )
        with open(stored, encoding="utf-8") as f:
            assert f.read() == html
