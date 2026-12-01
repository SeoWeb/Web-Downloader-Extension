"""ASGI middleware enforcing a maximum request body size.

Unbounded request bodies against a single-worker, memory-limited container
are a one-request OOM: FastAPI buffers a JSON body completely before the
handler's own size checks run. This middleware rejects oversized bodies
before the application reads them:

* a declared ``Content-Length`` above the limit is answered with 413
  without reading the body at all;
* bodies without a usable ``Content-Length`` (chunked transfer encoding)
  are counted while streamed, and the request is aborted with 413 as soon
  as the running total exceeds the limit.

Two tiers (config.py): multipart resource uploads (streamed to disk by the
form parser) get ``max_upload_body_mb``; everything else gets
``max_json_body_mb``.
"""

from __future__ import annotations

import json
import logging

from starlette.exceptions import HTTPException

from app.config import settings

logger = logging.getLogger(__name__)

_MB = 1024 * 1024


class _BodyTooLarge(HTTPException):
    """Raised from the wrapped ``receive`` when the streamed body overflows.

    A Starlette ``HTTPException`` on purpose: FastAPI's body parser
    re-raises HTTPExceptions (anything else becomes a generic 400), so the
    client receives a proper 413 from the app's exception handler.
    """

    def __init__(self, limit: int) -> None:
        super().__init__(
            status_code=413,
            detail={
                "error": "request_too_large",
                "message": "Request body exceeds the maximum allowed size",
                "max_bytes": limit,
                "api_version": "v1",
            },
        )


def _limit_for_path(path: str) -> int:
    # POST /api/v1/sessions/{id}/resources — the only multipart endpoint.
    if path.rstrip("/").endswith("/resources"):
        return int(settings.max_upload_body_mb) * _MB
    return int(settings.max_json_body_mb) * _MB


async def _send_413(send, limit: int) -> None:
    body = json.dumps(
        {
            "detail": {
                "error": "request_too_large",
                "message": "Request body exceeds the maximum allowed size",
                "max_bytes": limit,
                "api_version": "v1",
            }
        }
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class BodySizeLimitMiddleware:
    """Reject request bodies larger than the configured per-route limit."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = _limit_for_path(scope.get("path", ""))

        content_length = None
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    content_length = int(value)
                except ValueError:
                    content_length = None
                break

        if content_length is not None and content_length > limit:
            logger.warning(
                "Rejected request body: path=%s content-length=%d limit=%d",
                scope.get("path"), content_length, limit,
            )
            await _send_413(send, limit)
            return

        received = 0
        response_started = False

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge(limit)
            return message

        async def tracking_send(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            logger.warning(
                "Rejected streamed request body: path=%s exceeded limit=%d",
                scope.get("path"), limit,
            )
            if not response_started:
                await _send_413(send, limit)
