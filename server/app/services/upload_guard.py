"""Heavy-upload concurrency gate (server-public-launch-hardening 4.2, D7).

One process-wide limit on how many memory- or disk-heavy uploads may be
in flight at the same time: gzip resource uploads, HTML chunk uploads and
multipart resource parts larger than Starlette's multipart spool threshold
(``MultiPartParser.spool_max_size``, 1 MB default — parts above it are
spilled to disk). With ``max_concurrent_heavy_uploads`` slots and the D8
body ceilings, worst-case concurrent memory stays well under the 2 GB
container limit.

A request that cannot get a slot within ``heavy_upload_wait_seconds``
receives 503 ``server_busy`` + ``Retry-After`` BEFORE any handler work —
nothing has been read, parsed or persisted at that point, and the
extension already backs off on Retry-After.

Note on the underlying semaphore: it is created lazily on first use and
bound to the running event loop. Production runs a single process-lifetime
loop, so exactly one semaphore serves the whole process. The suite runs
each test in a fresh event loop; asyncio primitives raise "bound to a
different event loop" when reused across loops, so the gate transparently
recreates the semaphore when the loop (or the configured limit) changes.
"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import HTTPException, status

from app.config import settings

# D7: on shedding load the server tells the client when to come back. The
# extension caps its Retry-After backoff client-side, so a small fixed
# hint is enough.
HEAVY_UPLOAD_RETRY_AFTER_SECONDS = 5

# Starlette's historical multipart spool threshold, used when the constant
# cannot be located (older/newer Starlette renamed or moved it).
_SPOOL_MAX_SIZE_FALLBACK = 1024 * 1024


def multipart_spool_threshold_bytes() -> int:
    """Multipart part size above which Starlette spills the part to disk.

    Parts at or below the threshold stay in memory inside the parser and
    are not treated as heavy; larger parts occupy the disk spool and must
    hold a gate slot while the handler streams them onward.
    """
    try:
        from starlette.formparsers import MultiPartParser

        value = getattr(MultiPartParser, "spool_max_size", None)
        if isinstance(value, int) and value > 0:
            return value
    except Exception:  # noqa: BLE001 - constant lookup must never fail a request
        pass
    return _SPOOL_MAX_SIZE_FALLBACK


class HeavyUploadGate:
    """Process-wide counting semaphore for heavy uploads (D7)."""

    def __init__(self) -> None:
        self._semaphore: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._limit: int = 0

    def _semaphore_for(self, limit: int) -> asyncio.Semaphore:
        """Return the semaphore for ``limit`` on the CURRENT running loop.

        See the module docstring for why the instance is (re)created here.
        """
        loop = asyncio.get_running_loop()
        if (
            self._semaphore is None
            or self._loop is not loop
            or self._limit != limit
        ):
            self._semaphore = asyncio.Semaphore(max(1, int(limit)))
            self._loop = loop
            self._limit = int(limit)
        return self._semaphore

    async def acquire(self) -> bool:
        """Wait up to ``heavy_upload_wait_seconds`` for a slot.

        Returns True when a slot is held (release() MUST follow), False on
        timeout — the caller maps that to 503 server_busy. The configured
        values are read from this module's own settings import (NOT a
        route's), so scripted route tests that patch a route module's
        settings keep working.
        """
        try:
            limit = max(1, int(settings.max_concurrent_heavy_uploads))
        except (TypeError, ValueError):
            limit = 1
        try:
            wait_seconds = max(0.0, float(settings.heavy_upload_wait_seconds))
        except (TypeError, ValueError):
            wait_seconds = 0.0
        try:
            await asyncio.wait_for(
                self._semaphore_for(limit).acquire(), timeout=wait_seconds
            )
        except TimeoutError:
            return False
        return True

    def release(self) -> None:
        """Free the slot taken by a successful acquire()."""
        if self._semaphore is not None:
            self._semaphore.release()


heavy_upload_gate = HeavyUploadGate()


@asynccontextmanager
async def heavy_upload_slot(required: bool = True):
    """Hold a heavy-upload slot for the duration of the wrapped block.

    ``required=False`` passes straight through: tiny requests (small
    in-memory multipart parts) are never gated. When a slot cannot be
    acquired within the wait window, raises 503 ``server_busy`` with a
    ``Retry-After`` header — before anything was read or persisted.
    """
    if not required:
        yield
        return
    if not await heavy_upload_gate.acquire():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error": "server_busy",
                "message": "Too many concurrent heavy uploads; retry shortly.",
                "retry_after_seconds": HEAVY_UPLOAD_RETRY_AFTER_SECONDS,
                "api_version": "v1",
            },
            headers={"Retry-After": str(HEAVY_UPLOAD_RETRY_AFTER_SECONDS)},
        )
    try:
        yield
    finally:
        heavy_upload_gate.release()
