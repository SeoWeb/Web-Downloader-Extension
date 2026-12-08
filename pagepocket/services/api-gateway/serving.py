"""Shared response headers for routes serving archived content.

Implements the `archived-html-serving` header requirements so every serving
route (gateway file routes now; share/archive routers as they adopt it) emits
an identical, sandboxing header set:

- ``Content-Security-Policy: sandbox allow-popups allow-forms`` — deliberately
  WITHOUT ``allow-same-origin``, so archived documents get no origin privilege
  on pagepocket.app.
- ``X-Content-Type-Options: nosniff`` — prevents MIME confusion.
- A pinned ``Content-Type`` (the stored type; textual types pinned to utf-8).
- ``Referrer-Policy: no-referrer`` on HTML responses.
"""

SANDBOX_CSP = "sandbox allow-popups allow-forms"

# Extension → content-type map, shared by every file-serving route. The map
# itself (and the image-extension set used by archive-service's gallery
# listing) lives in shared/content_types.py — the canonical cross-service
# source (gallery-lightbox added .avif → image/avif there). Re-exported here
# so the gateway's `from serving import ...` imports stay unchanged.
from content_types import (  # shared/ is on the import path
    CONTENT_TYPE_MAP,  # noqa: F401  -- re-export for gateway file routes
    DEFAULT_CONTENT_TYPE,
    content_type_for_path,  # noqa: F401  -- re-export for gateway file routes
)


def pin_content_type(content_type: str) -> str:
    """Normalize a stored/served content type; textual types pin utf-8."""
    pinned = (content_type or "").strip() or DEFAULT_CONTENT_TYPE
    media_type = pinned.split(";", 1)[0].strip().lower()
    if media_type in ("text/html", "text/markdown", "text/plain") and (
        "charset=" not in pinned.lower()
    ):
        pinned = f"{media_type}; charset=utf-8"
    return pinned


def sandbox_headers(content_type: str) -> dict[str, str]:
    """Mandatory headers for any response serving archived HTML or assets.

    The returned dict includes the pinned Content-Type; when passed to a
    Starlette ``Response`` alongside ``media_type``, the explicit header wins,
    guaranteeing the client never sees a sniffed type.
    """
    headers = {
        "Content-Security-Policy": SANDBOX_CSP,
        "X-Content-Type-Options": "nosniff",
        "Content-Type": pin_content_type(content_type),
    }
    if headers["Content-Type"].split(";", 1)[0].strip().lower() == "text/html":
        headers["Referrer-Policy"] = "no-referrer"
    return headers


# ---------------------------------------------------------------------------
# Missing-file responses
# ---------------------------------------------------------------------------

_NAVIGATION_DESTS = {"document", "iframe", "frame", "embed", "object"}

NOT_CAPTURED_HTML = (
    "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
    "<title>Page not saved</title>"
    "<style>body{font-family:system-ui,sans-serif;margin:0;min-height:100vh;"
    "display:flex;align-items:center;justify-content:center;background:#f6f7f9;"
    "color:#1f2933}main{max-width:28rem;padding:2rem;text-align:center}"
    "h1{font-size:1.25rem;margin:0 0 .75rem}p{margin:0;color:#52606d;"
    "line-height:1.5}</style></head><body><main>"
    "<h1>This page was not saved in the archive</h1>"
    "<p>The link points to a page that was not captured when this site was "
    "downloaded. Go back to continue browsing the archived pages.</p>"
    "</main></body></html>"
)


def is_navigation_request(headers) -> bool:
    """True when the request is a browser document/frame navigation.

    ``Sec-Fetch-Dest`` is authoritative when present (every modern browser
    sends it); older clients fall back to an ``Accept`` that prefers HTML.
    Subresource loads (img/script/style/font/fetch) never match.
    """
    dest = (headers.get("sec-fetch-dest") or "").strip().lower()
    if dest:
        return dest in _NAVIGATION_DESTS
    return "text/html" in (headers.get("accept") or "").lower()


def file_not_found_response(request=None):
    """404 for a missing archived file, shaped for who is asking.

    Navigations (a clicked link inside the viewer iframe) get a small static
    HTML page so users never see raw JSON; every other caller gets a FLAT
    ``{"detail": "File not found", "api_version": "v1"}`` body (no nested
    ``detail.detail``). Both carry the sandbox headers (no allow-same-origin)
    and are never cached, so a later re-upload is not masked.
    """
    from fastapi.responses import JSONResponse, Response

    headers = getattr(request, "headers", None) or {}
    if is_navigation_request(headers):
        return Response(
            content=NOT_CAPTURED_HTML,
            status_code=404,
            headers={
                **sandbox_headers("text/html"),
                "Cache-Control": "no-store",
            },
        )
    return JSONResponse(
        status_code=404,
        content={"detail": "File not found", "api_version": "v1"},
        headers={
            "Content-Security-Policy": SANDBOX_CSP,
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )
