"""ASGI gate bounding concurrent LARGE request bodies on upload paths.

FastAPI parses a request body (JSON model / multipart form) BEFORE the route
handler runs, so a handler-level semaphore (``heavy_upload_slot``) cannot
bound the memory used by body parsing itself: N concurrent 48 MB JSON bodies
are all parsed (and held) before any of them reaches its slot. This
middleware sits in front of the framework and admits at most
``max_concurrent_large_bodies`` large bodies at a time:

* a request is *large* when it is a POST/PUT/PATCH under
  ``/api/v1/sessions/`` whose declared ``Content-Length`` exceeds
  ``large_body_threshold_mb``, or whose body length is unknown
  (``Transfer-Encoding: chunked`` / no Content-Length);
* a large request waits up to ``large_body_wait_seconds`` for a slot and
  otherwise gets ``503 server_busy`` + ``Retry-After`` without its body
  ever being read;
* the slot is held until the response has been sent (the parsed body is
  alive for the whole handler).

Small requests (status polls, tiny resource parts, small JSON) pass
through ungated.
"""

from __future__ import annotations

import asyncio
import json
import logging

from app.config import settings

logger = logging.getLogger(__name__)

_MB = 1024 * 1024
_GATED_PREFIX = "/api/v1/sessions/"
_GATED_METHODS = {"POST", "PUT", "PATCH"}
LARGE_BODY_RETRY_AFTER_SECONDS = 5


class LargeBodyGate:
    """Process-wide semaphore, recreated when the event loop/limit changes
    (the test-suite runs each test on a fresh loop)."""

    def __init__(self) -> None:
        self._semaphore: asyncio.Semaphore | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._limit = 0

    def _semaphore_for(self, limit: int) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._loop is not loop or self._limit != limit:
            self._semaphore = asyncio.Semaphore(limit)
            self._loop = loop
            self._limit = limit
        return self._semaphore

    async def acquire(self) -> asyncio.Semaphore | None:
        try:
            limit = max(1, int(settings.max_concurrent_large_bodies))
        except (TypeError, ValueError):
            limit = 4
        try:
            wait = max(0.0, float(settings.large_body_wait_seconds))
        except (TypeError, ValueError):
            wait = 0.0
        sem = self._semaphore_for(limit)
        try:
            await asyncio.wait_for(sem.acquire(), timeout=wait)
        except TimeoutError:
            return None
        return sem


large_body_gate = LargeBodyGate()


def _is_large(scope) -> bool:
    if scope.get("method") not in _GATED_METHODS:
        return False
    if not scope.get("path", "").startswith(_GATED_PREFIX):
        return False
    try:
        threshold = int(settings.large_body_threshold_mb) * _MB
    except (TypeError, ValueError):
        threshold = _MB
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value) > threshold
            except ValueError:
                return True
    # No Content-Length: length unknown (chunked) -> treat as large.
    return True


async def _send_503(send) -> None:
    body = json.dumps(
        {
            "detail": {
                "error": "server_busy",
                "message": "Too many concurrent large uploads; retry shortly.",
                "retry_after_seconds": LARGE_BODY_RETRY_AFTER_SECONDS,
                "api_version": "v1",
            }
        }
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 503,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"retry-after", str(LARGE_BODY_RETRY_AFTER_SECONDS).encode("ascii")),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class LargeBodyGateMiddleware:
    """Admit at most ``max_concurrent_large_bodies`` large bodies at once."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _is_large(scope):
            await self.app(scope, receive, send)
            return
        sem = await large_body_gate.acquire()
        if sem is None:
            logger.warning(
                "Shedding large upload body (gate full): path=%s", scope.get("path")
            )
            await _send_503(send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            sem.release()
