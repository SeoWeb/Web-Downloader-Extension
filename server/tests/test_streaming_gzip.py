"""Task 6.4 coverage — streaming bounded gzip decompression (D6).

Extends (does not duplicate) the task-4.1 smoke tests in
``test_upload_memory_bounds.py``:

  * Multi-member streams with member boundaries aligned to / straddling
    the 64 KB spool read (spec: "Multi-member gzip streams MUST remain
    supported"), plus many-member streams.
  * Inflate-cap boundary: exactly at the cap is stored, one byte over is
    413 — at the streaming core AND through the handler, with no
    temporary or partial leftovers on disk (spec: "Gzip bomb aborted
    mid-stream").
  * tracemalloc peak bound (spec: "Large gzip resource uses bounded
    memory"): a ~45 MB inflated resource under a 50 MB cap adds less
    than 8 MB of peak traced memory, measured around the decompression
    core running in a worker thread (the production call path) and
    around the whole upload handler.
  * Event loop responsiveness (spec: "Event loop stays responsive during
    decompression"): a concurrent real ``GET /api/v1/health`` handler
    call completes while a large decompression is provably still pending
    in the worker thread — proven with asyncio/threading events, not
    timing.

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
import hashlib  # noqa: E402
import os  # noqa: E402
import threading  # noqa: E402
import tracemalloc  # noqa: E402
from contextlib import contextmanager  # noqa: E402
from unittest.mock import AsyncMock, patch  # noqa: E402

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app.api.routes.health import health_check  # noqa: E402
from app.api.routes.resources import (  # noqa: E402
    _decompress_file_bounded,
    _GzipBombError,
    upload_resource,
)
from app.config import settings as app_settings  # noqa: E402
from app.models.session import SessionStatus  # noqa: E402

# Spec bound for the tracemalloc scenario ("Large gzip resource uses
# bounded memory"): peak ADDITIONAL traced memory < 8 MB.
_PEAK_BOUND_BYTES = 8 * 1024 * 1024
_INFLATE_CAP_BYTES = 50 * 1024 * 1024  # the scenario's 50 MB cap
_PAYLOAD_TARGET_BYTES = 45 * 1024 * 1024  # the scenario's ~45 MB inflate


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


def _sha256_of_file(path: str) -> str:
    """Chunked SHA-256 — never loads the (45 MB) file into memory."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(1024 * 1024)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


@contextmanager
def _patched_handler(storage_root: str, inflate_mb: int = 50):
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


def _success_db(session_id: str, client_id: str) -> AsyncMock:
    """Scripted execute sequence for a full successful gzip upload:
    session lookup, budget round-trip, dedup miss, session row lock,
    locked budget re-measure, total_size counter UPDATE."""
    return _mock_db(
        _scalar_one(_mock_session(session_id, client_id)),
        _scalar(0),
        _scalar_one(None),
        MagicMock(),  # SELECT ... FOR UPDATE row lock
        _scalar(0),
        MagicMock(),  # counter UPDATE
    )


# ---------------------------------------------------------------------------
# ~45 MB realistic payload, built once and shared by the tracemalloc /
# event-loop tests (construction is untraced: it happens before
# tracemalloc.start() and before any measurement).
# ---------------------------------------------------------------------------

_CACHE: dict[str, tuple[bytes, bytes]] = {}


def _large_resource() -> tuple[bytes, bytes]:
    """(payload, gzipped blob) — a deterministic ~45 MB captured-resource
    body (JSON-records style, ~10:1 compression — the same shape as real
    text resources; NOT the pathological all-one-byte pattern)."""
    if "large" not in _CACHE:
        words = ("alpha beta gamma delta epsilon zeta eta theta iota kappa "
                 "mu nu xi omicron rho sigma tau").split()
        buf = []
        blen = 0
        i = 0
        while blen < _PAYLOAD_TARGET_BYTES:
            i += 1
            record = (
                '{"id": %d, "name": "user%d", "email": "user%d@example.com", '
                '"bio": "%s %s", "score": %d.5, "active": true}\n'
                % (i, i % 9973, i, words[i % 17], words[(i * 7) % 17], i % 100)
            )
            buf.append(record)
            blen += len(record)
        payload = "".join(buf).encode("utf-8")
        _CACHE["large"] = (payload, _gz(payload))
    return _CACHE["large"]


# ---------------------------------------------------------------------------
# Multi-member streams: member boundaries vs. the 64 KB spool read
# ---------------------------------------------------------------------------


class TestMultiMemberBoundaries:
    """Members that end exactly on / straddle the 64 KB read boundary.

    Spec: "Multi-member gzip streams MUST remain supported" — the
    decompressor seeds the next member from ``unused_data`` whenever a
    member ends, whatever the read-buffer alignment.
    """

    def _run(self, tmp_path, blob: bytes) -> tuple[int, bytes]:
        src = os.path.join(str(tmp_path), "in.gz")
        dst = os.path.join(str(tmp_path), "out")
        with open(src, "wb") as f:
            f.write(blob)
        written = _decompress_file_bounded(src, dst, 64 * 1024 * 1024)
        with open(dst, "rb") as f:
            return written, f.read()

    def test_members_at_exact_64kb_output_boundaries(self, tmp_path):
        """Members inflating to 65535 / 65536 / 65537 bytes: their
        compressed boundaries land around the spool's 64 KB reads; the
        concatenation must be exact."""
        sizes = (65_535, 65_536, 65_537)
        parts = [os.urandom(n) for n in sizes]
        blob = b"".join(_gz(p) for p in parts)
        written, got = self._run(tmp_path, blob)
        assert got == b"".join(parts)
        assert written == sum(sizes)

    def test_many_members_in_one_read_and_across_reads(self, tmp_path):
        """Several small members all inside ONE 64 KB read, followed by
        larger members spanning multiple reads, followed by a 1-byte
        member — every transition handled."""
        parts = [os.urandom(n) for n in (200, 300, 1, 4096, 200_000, 70_000)]
        parts.append(b"x")  # 1-byte member at the end
        blob = b"".join(_gz(p) for p in parts)
        expected = b"".join(parts)
        written, got = self._run(tmp_path, blob)
        assert got == expected
        assert written == len(expected)

    def test_fifty_members_random_sizes(self, tmp_path):
        """50 members with deterministic pseudo-random sizes 1..70 000:
        full byte-for-byte equality of the concatenation."""
        parts = []
        expected = bytearray()
        seed = 1234
        for _ in range(50):
            seed = (seed * 1103515245 + 12345) % (2**31)
            n = 1 + (seed % 70_000)
            p = os.urandom(n)
            parts.append(_gz(p))
            expected += p
        written, got = self._run(tmp_path, b"".join(parts))
        assert got == bytes(expected)
        assert written == len(expected)


# ---------------------------------------------------------------------------
# Inflate-cap boundary: exactly at the cap vs. one byte over
# ---------------------------------------------------------------------------


class TestCapBoundaries:
    """Crossing the cap MUST abort with 413; reaching it exactly MUST store."""

    def test_exact_cap_stored(self, tmp_path):
        cap = 1024 * 1024
        payload = b"A" * cap  # ~1 KB compressed
        written, got = self._run(tmp_path, _gz(payload), cap)
        assert written == cap
        assert got == payload

    def test_one_byte_over_cap_aborts(self, tmp_path):
        cap = 1024 * 1024
        bomb = _gz(b"A" * (cap + 1))  # ~1 KB compressed — spool completes
        with pytest.raises(_GzipBombError):
            self._run(tmp_path, bomb, cap)

    def _run(self, tmp_path, blob: bytes, cap: int) -> tuple[int, bytes]:
        src = os.path.join(str(tmp_path), "in.gz")
        dst = os.path.join(str(tmp_path), "out")
        with open(src, "wb") as f:
            f.write(blob)
        written = _decompress_file_bounded(src, dst, cap)
        with open(dst, "rb") as f:
            return written, f.read()


class TestHandlerCapBoundaries:
    """The same boundary through upload_resource: with an empty session
    budget the inflate cap is the 1 MB per-resource hard ceiling, so an
    inflate of exactly 1 MB is stored and one byte more is 413 with no
    leftovers on disk (spec: "Gzip bomb aborted mid-stream")."""

    _CAP = 1024 * 1024  # max_session_size_mb = 1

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
    async def test_inflate_exactly_at_session_budget_stored(self, tmp_path):
        session_id, client_id = "sess-gz-cap-eq", "client-gz-cap-eq"
        storage_root = str(tmp_path)
        payload = b"A" * self._CAP  # ~1 KB compressed — pure inflate fit
        blob = _gz(payload)

        db = _mock_db(
            _scalar_one(_mock_session(session_id, client_id)),
            _scalar(0),            # budget: empty session → remaining = 1 MB
            _scalar_one(None),     # dedup → no match
            MagicMock(),           # session row lock
            _scalar(0),            # locked budget re-measure
            MagicMock(),           # counter UPDATE
        )

        with _patched_handler(storage_root, inflate_mb=1):
            response = await self._upload(db, storage_root, blob, session_id, client_id)

        assert response.deduplicated is False
        assert response.size == self._CAP
        resources_dir = os.path.join(storage_root, session_id, "resources")
        written = os.listdir(resources_dir)
        assert len(written) == 1
        with open(os.path.join(resources_dir, written[0]), "rb") as f:
            assert f.read() == payload
        _assert_no_temp_leftovers(storage_root, session_id)

    @pytest.mark.asyncio
    async def test_inflate_one_byte_over_budget_413_no_leftovers(self, tmp_path):
        session_id, client_id = "sess-gz-cap-plus", "client-gz-cap-plus"
        storage_root = str(tmp_path)
        bomb = _gz(b"A" * (self._CAP + 1))  # tiny compressed, +1 inflated

        db = _mock_db(
            _scalar_one(_mock_session(session_id, client_id)),
            _scalar(0),  # budget round-trip — abort happens mid-decompression
        )

        with _patched_handler(storage_root, inflate_mb=1):
            with pytest.raises(HTTPException) as exc:
                await self._upload(db, storage_root, bomb, session_id, client_id)

        assert exc.value.status_code == 413
        assert exc.value.detail["error"] == "inflated_size_exceeded"
        assert exc.value.detail["api_version"] == "v1"
        # Neither the partial inflated destination nor the spooled .gz
        # (nor the .incoming directory) survives the abort.
        resources_dir = os.path.join(storage_root, session_id, "resources")
        assert not os.path.exists(resources_dir) or os.listdir(resources_dir) == []
        _assert_no_temp_leftovers(storage_root, session_id)
        db.flush.assert_not_called()


# ---------------------------------------------------------------------------
# tracemalloc peak bound (spec: "Large gzip resource uses bounded memory")
# ---------------------------------------------------------------------------


class TestTracemallocPeakBound:
    """A ~45 MB inflated resource under a 50 MB cap adds < 8 MB of peak
    traced memory — measured with tracemalloc around (a) the streaming
    decompression core running via asyncio.to_thread (the production
    call path) and (b) the whole upload handler.

    The payload is REALISTIC captured-resource content (JSON records,
    ~10:1 gzip ratio), so the 64 KB compressed reads inflate to ~0.6 MB
    pieces. See the pathological test below for the all-one-byte pattern,
    where a single read would inflate the entire stream in one piece
    without the per-call output bound.
    """

    async def _measure_core(self, tmp_path, blob: bytes) -> tuple[int, int, str]:
        """Run the core in a worker thread like production; return
        (written, peak additional traced bytes, sha256 of stored file)."""
        src = os.path.join(str(tmp_path), "in.gz")
        dst = os.path.join(str(tmp_path), "out")
        with open(src, "wb") as f:
            f.write(blob)
        tracemalloc.start()
        baseline, _ = tracemalloc.get_traced_memory()
        try:
            written = await asyncio.to_thread(
                _decompress_file_bounded, src, dst, _INFLATE_CAP_BYTES
            )
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        return written, peak - baseline, _sha256_of_file(dst)

    @pytest.mark.asyncio
    async def test_decompression_core_peak_under_8mb(self, tmp_path):
        payload, blob = _large_resource()
        assert len(payload) >= _PAYLOAD_TARGET_BYTES
        assert len(blob) < _INFLATE_CAP_BYTES  # spool completes

        written, peak_delta, stored_hash = await self._measure_core(tmp_path, blob)

        assert written == len(payload)
        assert stored_hash == hashlib.sha256(payload).hexdigest()
        assert peak_delta < _PEAK_BOUND_BYTES, (
            f"decompression of a {len(payload)} byte stream under a "
            f"{_INFLATE_CAP_BYTES} byte cap added {peak_delta} bytes of peak "
            f"memory (bound: {_PEAK_BOUND_BYTES})"
        )

    @pytest.mark.asyncio
    async def test_full_request_peak_under_8mb(self, tmp_path):
        """The same measurement around the WHOLE handler (spool chunks,
        decompression, response construction — everything attributable to
        the request)."""
        session_id, client_id = "sess-gz-peak-req", "client-gz-peak-req"
        storage_root = str(tmp_path)
        payload, blob = _large_resource()

        db = _success_db(session_id, client_id)

        tracemalloc.start()
        baseline, _ = tracemalloc.get_traced_memory()
        try:
            with _patched_handler(storage_root, inflate_mb=50), \
                 patch("app.services.upload_guard.settings") as gcfg:
                gcfg.max_concurrent_heavy_uploads = 4
                gcfg.heavy_upload_wait_seconds = 10

                response = await upload_resource(
                    session_id=session_id,
                    request=MagicMock(),
                    file=_AsyncUploadFile(blob, "page.json"),
                    path="data/page.json",
                    originalUrl="https://example.com/page.json",
                    contentType="application/json",
                    x_content_gzipped=True,
                    client=MagicMock(id=client_id),
                    db=db,
                )
                _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert response.size == len(payload)
        resources_dir = os.path.join(storage_root, session_id, "resources")
        stored = os.listdir(resources_dir)
        assert len(stored) == 1
        assert (
            _sha256_of_file(os.path.join(resources_dir, stored[0]))
            == hashlib.sha256(payload).hexdigest()
        )
        peak_delta = peak - baseline
        assert peak_delta < _PEAK_BOUND_BYTES, (
            f"the full upload request added {peak_delta} bytes of peak "
            f"memory (bound: {_PEAK_BOUND_BYTES})"
        )
        _assert_no_temp_leftovers(storage_root, session_id)

    @pytest.mark.asyncio
    async def test_pathological_single_read_inflation_stays_bounded(
        self, tmp_path
    ):
        """The pathological single-read case must stay under the bound.

        A maximally compressible legitimate stream (one repeated byte)
        fits WHOLLY into the first 64 KB spool read (45 MB inflates from
        ~44 KB of compressed input). Because ``_decompress_file_bounded``
        caps each ``decompress()`` call's output at ``_GZIP_PIECE_SIZE``
        (1 MB) and drains ``unconsumed_tail`` piece by piece — instead of
        capping a single call at the whole remaining inflate cap — the
        stream inflates in ~45 bounded pieces and the measured peak stays
        well under the spec's 8 MB bound (D6: "peak memory is
        O(64 KB × window)"). (Historically the core capped the call at
        the remaining cap, inflating the whole stream in ONE piece:
        ~90 MB peak, measured on CPython 3.12.)
        """
        bomb_like = _gz(b"A" * _PAYLOAD_TARGET_BYTES)  # ~44 KB compressed
        assert len(bomb_like) < 64 * 1024  # the whole stream in read #1

        written, peak_delta, stored_hash = await self._measure_core(
            tmp_path, bomb_like
        )
        payload = b"A" * _PAYLOAD_TARGET_BYTES
        assert written == len(payload)
        assert stored_hash == hashlib.sha256(payload).hexdigest()
        assert peak_delta < _PEAK_BOUND_BYTES, (
            f"single-read inflation added {peak_delta} bytes of peak memory"
        )


# ---------------------------------------------------------------------------
# Event loop stays responsive during decompression
# ---------------------------------------------------------------------------


class TestEventLoopResponsive:
    """Spec: "Event loop stays responsive during decompression" — while a
    large decompression is in flight, a concurrent ``GET /api/v1/health``
    request completes without waiting for the decompression to finish.

    Deterministic by construction: the (real) decompressor is wrapped so
    it signals the loop once it is RUNNING in the worker thread and then
    blocks until the test releases it. The health call must complete in
    that window, and the decompression task must still be pending.
    """

    @pytest.mark.asyncio
    async def test_health_completes_while_large_decompression_pending(
        self, tmp_path, monkeypatch
    ):
        session_id, client_id = "sess-gz-loop", "client-gz-loop"
        storage_root = str(tmp_path)
        payload, blob = _large_resource()
        db = _success_db(session_id, client_id)

        loop = asyncio.get_running_loop()
        entered_thread = asyncio.Event()
        release = threading.Event()
        real_fn = _decompress_file_bounded

        def held_decompress(src_path: str, dest_path: str, cap: int) -> int:
            # Runs in the to_thread worker: signal the loop, then hold
            # the worker thread until the test lets go.
            loop.call_soon_threadsafe(entered_thread.set)
            if not release.wait(timeout=30):
                raise AssertionError("test never released the decompressor")
            return real_fn(src_path, dest_path, cap)

        # The concurrent endpoint: the REAL /api/v1/health handler.
        monkeypatch.setattr(app_settings, "storage_root", str(tmp_path))

        with patch(
            "app.api.routes.resources._decompress_file_bounded",
            held_decompress,
        ), _patched_handler(storage_root, inflate_mb=50), \
             patch("app.services.upload_guard.settings") as gcfg:
            gcfg.max_concurrent_heavy_uploads = 4
            gcfg.heavy_upload_wait_seconds = 10

            upload_task = asyncio.create_task(
                upload_resource(
                    session_id=session_id,
                    request=MagicMock(),
                    file=_AsyncUploadFile(blob, "page.json"),
                    path="data/page.json",
                    originalUrl="https://example.com/page.json",
                    contentType="application/json",
                    x_content_gzipped=True,
                    client=MagicMock(id=client_id),
                    db=db,
                )
            )

            # The decompression is now in flight in the worker thread.
            await asyncio.wait_for(entered_thread.wait(), timeout=15)

            # A concurrent cheap request — the spec's GET /api/v1/health —
            # must complete WITHOUT waiting for the decompression. If the
            # loop were blocked by the decompression, this would hang and
            # the wait_for below would fail.
            health = await asyncio.wait_for(
                health_check(db=AsyncMock()), timeout=5
            )
            assert health.status == "ok"
            assert health.model_dump() == {"status": "ok"}

            # The decompression is STILL pending (held in the thread).
            assert not upload_task.done()

            release.set()
            response = await asyncio.wait_for(upload_task, timeout=60)

        assert response.size == len(payload)
        assert response.deduplicated is False
        resources_dir = os.path.join(storage_root, session_id, "resources")
        stored = os.listdir(resources_dir)
        assert len(stored) == 1
        assert (
            _sha256_of_file(os.path.join(resources_dir, stored[0]))
            == hashlib.sha256(payload).hexdigest()
        )
        _assert_no_temp_leftovers(storage_root, session_id)
