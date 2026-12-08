"""Task 6.4 coverage — heavy-upload concurrency limit (D7).

Extends (does not duplicate) the task-4.2 smoke tests in
``test_upload_memory_bounds.py`` (which prove: acquire/timeout semantics,
slot release on error in the context manager, 503 shedding for a gzip
resource and an HTML chunk with a SINGLE slot held, tiny multipart parts
never gated, slot released after a successful gzip upload):

  * "Burst beyond the limit waits then proceeds": a burst of SIX gate
    acquisitions with limit 4 — four granted at once, the other two wait,
    and all six complete as the first ones finish. Proven at the gate
    level and at the handler level (six concurrent gzip uploads, all
    succeed, never more than 4 decompressions in flight).
  * "Sustained overload sheds load": FOUR slots held longer than the
    wait window and a fifth upload arrives → 503 ``server_busy`` +
    ``Retry-After``, nothing read or persisted, slots recover after
    release.
  * Slots are released after the handler's ERROR paths (400 malformed,
    413 bomb) — instantly re-acquirable.
  * A disk-SPILLED multipart part (``_in_memory = False``) takes the
    gate — the complement of the smoke test proving tiny in-memory parts
    do not.

Implementation note: the module-level ``engine`` in app/db/database.py
requires aiomysql (not installed in the test environment), so the module
is stubbed via sys.modules before importing the routes — same convention
as test_resource_upload.py / test_upload_memory_bounds.py.
"""

import sys
from unittest.mock import MagicMock

# Stub the database module before any route import triggers engine creation
sys.modules.setdefault("app.db.database", MagicMock())

import asyncio  # noqa: E402  (must come after sys.modules patch)
import gzip as _gzip  # noqa: E402
import os  # noqa: E402
import threading  # noqa: E402
from unittest.mock import AsyncMock, patch  # noqa: E402

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app.api.routes.resources import (  # noqa: E402
    _decompress_file_bounded,
    upload_resource,
)
from app.models.session import SessionStatus  # noqa: E402
from app.services.upload_guard import (  # noqa: E402
    HEAVY_UPLOAD_RETRY_AFTER_SECONDS,
    heavy_upload_gate,
)


# ---------------------------------------------------------------------------
# Mock helpers (same convention as test_resource_upload.py /
# test_upload_memory_bounds.py)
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


class _SpilledUploadFile(_AsyncUploadFile):
    """A part that Starlette spilled to disk: heavy by definition
    regardless of its byte size (``_in_memory = False`` is exactly what
    upload_resource checks)."""

    _in_memory = False


class _MockSession:
    """MagicMock builder kept explicit for readability."""

    @staticmethod
    def session(session_id: str, client_id: str) -> MagicMock:
        s = MagicMock()
        s.id = session_id
        s.client_id = client_id
        s.status = SessionStatus.SCRAPING
        return s


def _scalar_one(value) -> MagicMock:
    r = MagicMock()
    r.scalar_one_or_none.return_value = value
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
    return _gzip.compress(payload, compresslevel=6)


# ---------------------------------------------------------------------------
# Spec: "Burst beyond the limit waits then proceeds"
# ---------------------------------------------------------------------------


class TestBurstBeyondLimit:
    """6 concurrent heavy uploads with limit 4 → all 6 complete."""

    @pytest.mark.asyncio
    async def test_gate_burst_of_6_waits_then_all_proceed(self):
        """Gate level: four acquisitions granted immediately, the other
        two wait (cannot complete without a release), and each released
        slot lets exactly one waiter proceed — all six succeed within
        the wait window."""
        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 4
            gcfg.heavy_upload_wait_seconds = 5.0

            tasks = [
                asyncio.create_task(heavy_upload_gate.acquire())
                for _ in range(6)
            ]
            try:
                # Exactly the first four slots are granted at once.
                done, _pending = await asyncio.wait(tasks, timeout=2)
                assert len(done) == 4
                assert all(t.result() is True for t in done)

                # Slots 5 and 6 wait — they CANNOT complete while all four
                # slots are held (a non-completion assertion is deterministic:
                # nothing can wake them except a release).
                done_waiters, _ = await asyncio.wait(tasks[4:], timeout=0.1)
                assert done_waiters == set()

                # First upload finishes → one waiter proceeds.
                heavy_upload_gate.release()
                done_waiters, _ = await asyncio.wait(tasks[4:], timeout=2)
                assert len(done_waiters) == 1

                # Second upload finishes → the last waiter proceeds too.
                heavy_upload_gate.release()
                done_waiters, _ = await asyncio.wait(tasks[4:], timeout=2)
                assert all(t.done() and t.result() is True for t in tasks[4:])

                # All six succeeded within the wait window.
                assert all(t.result() is True for t in tasks)
            finally:
                # Six slots are now held (4 immediate + 2 waited); balance
                # the count. asyncio.Semaphore tolerates over-release, but
                # keep it exact.
                for _ in range(4):
                    heavy_upload_gate.release()

    @pytest.mark.asyncio
    async def test_handler_burst_of_6_all_succeed_max_4_decompressing(self, tmp_path):
        """Handler level: six concurrent gzip resource uploads against a
        limit of 4 — every one succeeds, and the instrumented
        decompressor proves at most 4 were in flight at once (the burst
        genuinely shared the gate instead of serializing to 1)."""
        storage_root = str(tmp_path)
        payload = os.urandom(8 * 1024 * 1024)  # ~8 MB inflate per upload
        blob = _gz(payload)

        real_fn = _decompress_file_bounded
        state = {"current": 0, "max": 0}
        lock = threading.Lock()

        def counting_decompress(src: str, dst: str, cap: int) -> int:
            with lock:
                state["current"] += 1
                state["max"] = max(state["max"], state["current"])
            try:
                return real_fn(src, dst, cap)
            finally:
                with lock:
                    state["current"] -= 1

        async def one_upload(i: int):
            session_id = f"sess-burst-{i}"
            db = _mock_db(
                _scalar_one(_MockSession.session(session_id, f"client-burst-{i}")),
                _scalar(0),        # budget round-trip
                _scalar_one(None),  # dedup → no match
                MagicMock(),       # session row lock
                _scalar(0),        # locked budget re-measure
                MagicMock(),       # counter UPDATE
            )
            return await upload_resource(
                session_id=session_id,
                request=MagicMock(),
                file=_AsyncUploadFile(blob, f"burst-{i}.bin"),
                path=f"files/burst-{i}.bin",
                originalUrl=f"https://example.com/burst-{i}",
                contentType="application/octet-stream",
                x_content_gzipped=True,
                client=MagicMock(id=f"client-burst-{i}"),
                db=db,
            )

        # Patch route dependencies ONCE around the whole burst: overlapping
        # per-task patch() calls on the same module attributes are not
        # safe (one task's exit would restore real settings under a
        # still-running sibling).
        with patch("app.api.routes.resources.settings") as cfg, \
             patch("app.api.routes.resources.resource_upload_limiter") as limiter, \
             patch("app.api.routes.resources.require_session_owner"), \
             patch("app.services.upload_guard.settings") as gcfg, \
             patch(
                 "app.api.routes.resources._decompress_file_bounded",
                 counting_decompress,
             ):
            cfg.max_session_size_mb = 100
            cfg.max_resource_inflate_mb = 16
            cfg.max_resources_per_session = 10000
            cfg.storage_root = storage_root
            limiter.is_allowed.return_value = (True, 0)
            gcfg.max_concurrent_heavy_uploads = 4
            gcfg.heavy_upload_wait_seconds = 5.0

            tasks = [asyncio.create_task(one_upload(i)) for i in range(6)]
            responses = await asyncio.wait_for(
                asyncio.gather(*tasks), timeout=60
            )

        # "THEN all 6 complete successfully"
        assert [r.size for r in responses] == [len(payload)] * 6
        assert all(r.deduplicated is False for r in responses)

        # The limit was respected: never more than 4 decompressions in
        # flight at once...
        assert state["max"] <= 4
        # ...and the burst genuinely overlapped (not serialized to one).
        assert state["max"] >= 2, (
            "uploads never overlapped — the burst did not exercise "
            "concurrent slot sharing"
        )

        for i in range(6):
            resources_dir = os.path.join(storage_root, f"sess-burst-{i}", "resources")
            assert len(os.listdir(resources_dir)) == 1


# ---------------------------------------------------------------------------
# Spec: "Sustained overload sheds load"
# ---------------------------------------------------------------------------


class TestSustainedOverloadShedsLoad:
    """4 slots held longer than the wait window + a 5th upload →
    503 server_busy + Retry-After, nothing persisted."""

    @pytest.mark.asyncio
    async def test_fifth_upload_gets_503_nothing_persisted(self, tmp_path):
        storage_root = str(tmp_path)
        db = AsyncMock()  # must never be executed

        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 4
            gcfg.heavy_upload_wait_seconds = 0.2

            # Four heavy uploads hold their slots for the whole window.
            acquired = [await heavy_upload_gate.acquire() for _ in range(4)]
            assert acquired == [True, True, True, True]
            try:
                with pytest.raises(HTTPException) as exc:
                    await upload_resource(
                        session_id="sess-overload",
                        request=MagicMock(),
                        file=_AsyncUploadFile(_gz(b"tiny"), "x.css"),
                        path="styles/x.css",
                        originalUrl="https://example.com/x.css",
                        contentType="text/css",
                        x_content_gzipped=True,
                        client=MagicMock(id="c"),
                        db=db,
                    )
            finally:
                for _ in range(4):
                    heavy_upload_gate.release()

        assert exc.value.status_code == 503
        assert exc.value.detail["error"] == "server_busy"
        assert exc.value.detail["api_version"] == "v1"
        assert exc.value.headers["Retry-After"] == str(
            HEAVY_UPLOAD_RETRY_AFTER_SECONDS
        )
        # MUST NOT have persisted anything: the handler never ran — no DB
        # access at all and not even a session directory on disk.
        db.execute.assert_not_awaited()
        assert os.listdir(storage_root) == []

        # After the holders finish, capacity recovers.
        assert await heavy_upload_gate.acquire() is True
        heavy_upload_gate.release()

    @pytest.mark.asyncio
    async def test_gate_fifth_acquire_times_out_then_recovers(self):
        """Gate level: with all four slots held, the fifth acquisition
        returns False after the wait window; releasing restores normal
        service."""
        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 4
            gcfg.heavy_upload_wait_seconds = 0.15

            for _ in range(4):
                assert await heavy_upload_gate.acquire() is True
            assert await heavy_upload_gate.acquire() is False  # shed
            # Two holders finish → their slots are free again.
            heavy_upload_gate.release()
            heavy_upload_gate.release()
            # Recovery: the freed slots are usable again.
            assert await heavy_upload_gate.acquire() is True
            assert await heavy_upload_gate.acquire() is True
            for _ in range(4):
                heavy_upload_gate.release()


# ---------------------------------------------------------------------------
# Slots released after the handler's ERROR paths
# ---------------------------------------------------------------------------


class TestSlotReleasedOnErrorPaths:
    """A gzip upload that fails mid-handler (400 malformed / 413 bomb)
    must free its slot: the next request is admitted instantly."""

    async def _upload(self, storage_root, blob, session_id):
        db = _mock_db(
            _scalar_one(_MockSession.session(session_id, "client-err")),
            _scalar(0),  # budget round-trip — failure happens at decompress
        )
        with patch("app.api.routes.resources.settings") as cfg, \
             patch("app.api.routes.resources.resource_upload_limiter") as limiter, \
             patch("app.api.routes.resources.require_session_owner"):
            cfg.max_session_size_mb = 100
            cfg.max_resource_inflate_mb = 1
            cfg.max_resources_per_session = 10000
            cfg.storage_root = storage_root
            limiter.is_allowed.return_value = (True, 0)
            return await upload_resource(
                session_id=session_id,
                request=MagicMock(),
                file=_AsyncUploadFile(blob, "page.css"),
                path="styles/page.css",
                originalUrl="https://example.com/page.css",
                contentType="text/css",
                x_content_gzipped=True,
                client=MagicMock(id="client-err"),
                db=db,
            )

    @pytest.mark.asyncio
    async def test_slot_released_after_malformed_400(self, tmp_path):
        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.5

            with pytest.raises(HTTPException) as exc:
                await self._upload(str(tmp_path), b"not-gzip-at-all", "sess-err-400")
            assert exc.value.status_code == 400
            assert exc.value.detail["error"] == "decompression_failed"

            # The gate slot survived the error path released.
            assert await heavy_upload_gate.acquire() is True
            heavy_upload_gate.release()

    @pytest.mark.asyncio
    async def test_slot_released_after_bomb_413(self, tmp_path):
        bomb = _gz(b"A" * (10 * 1024 * 1024))
        assert len(bomb) < 100_000

        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.5

            with pytest.raises(HTTPException) as exc:
                await self._upload(str(tmp_path), bomb, "sess-err-413")
            assert exc.value.status_code == 413
            assert exc.value.detail["error"] == "inflated_size_exceeded"

            assert await heavy_upload_gate.acquire() is True
            heavy_upload_gate.release()


# ---------------------------------------------------------------------------
# Spilled multipart parts take the gate
# ---------------------------------------------------------------------------


class TestSpilledPartGated:
    """The complement of the smoke test "small multipart NOT gated": a
    part Starlette spilled to disk (``_in_memory = False``) is heavy even
    when tiny, and is shed with 503 when no slot is available."""

    @pytest.mark.asyncio
    async def test_disk_spilled_part_sheds_503_when_saturated(self, tmp_path):
        storage_root = str(tmp_path)

        with patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.1

            assert await heavy_upload_gate.acquire() is True  # saturate
            try:
                with pytest.raises(HTTPException) as exc:
                    await upload_resource(
                        session_id="sess-spilled",
                        request=MagicMock(),
                        file=_SpilledUploadFile(b"tiny", "spilled.bin"),
                        path="files/spilled.bin",
                        originalUrl="https://example.com/spilled.bin",
                        contentType="application/octet-stream",
                        x_content_gzipped=False,
                        client=MagicMock(id="c"),
                        db=MagicMock(),
                    )
            finally:
                heavy_upload_gate.release()

        assert exc.value.status_code == 503
        assert exc.value.detail["error"] == "server_busy"
        assert os.listdir(storage_root) == []

    @pytest.mark.asyncio
    async def test_disk_spilled_part_proceeds_when_slot_free(self, tmp_path):
        """With a slot free, a spilled part uploads normally (the gate
        never blocks admissible heavy work)."""
        session_id, client_id = "sess-spilled-ok", "client-spilled-ok"

        existing = MagicMock()
        existing.id = "dup-id"
        existing.local_path = "files/dup.bin"
        existing.size = 4

        db = _mock_db(
            _scalar_one(_MockSession.session(session_id, client_id)),
            _scalar(0),          # budget round-trip
            _scalar_one(existing),  # dedup → hit (early return)
        )

        with patch("app.api.routes.resources.settings") as cfg, \
             patch("app.api.routes.resources.resource_upload_limiter") as limiter, \
             patch("app.api.routes.resources.require_session_owner"), \
             patch("app.services.upload_guard.settings") as gcfg:
            cfg.max_session_size_mb = 100
            cfg.max_resources_per_session = 10000
            cfg.storage_root = str(tmp_path)
            limiter.is_allowed.return_value = (True, 0)
            gcfg.max_concurrent_heavy_uploads = 1
            gcfg.heavy_upload_wait_seconds = 0.5

            response = await upload_resource(
                session_id=session_id,
                request=MagicMock(),
                file=_SpilledUploadFile(b"tiny", "spilled.bin"),
                path="files/spilled.bin",
                originalUrl="https://example.com/spilled.bin",
                contentType="application/octet-stream",
                x_content_gzipped=False,
                client=MagicMock(id=client_id),
                db=db,
            )

        assert response.deduplicated is True
        assert await heavy_upload_gate.acquire() is True  # slot released
        heavy_upload_gate.release()
