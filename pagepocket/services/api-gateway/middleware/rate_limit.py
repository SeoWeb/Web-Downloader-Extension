"""Redis-backed rate limiting middleware.

Fixed-window counters (INCR + bounded EXPIRE) in Redis replace the previous
per-worker in-memory dicts, so limits are shared across workers and key memory
is bounded by the window expiry.

Identity (D4: one Redis key namespace per class, so one class exhausting
its budget never consumes another class's):
- authenticated routes  → ``user:{user_id}``          (600/min)
- /api/v1/auth/* routes → ``ip_auth:{client}``        (20/min)
- /api/v1/archive/pages/{id}/f/** (archived file/asset reads; one page
  load fans out to hundreds of sub-resources)
                        → ``user_archive_asset:{user_id}`` (6000/min default,
                          env ARCHIVE_ASSET_LIMIT_PER_WINDOW) — its own bucket,
                          so asset serving never eats the 600/min API budget
- /api/v1/share/public/{token}/f/** and /{token}/images
                        → ``ip_share_asset:{client}``  (3000/min default,
                          env SHARE_ASSET_LIMIT_PER_WINDOW)
- other /api/v1/share/public/* routes (viewer resolve/validate)
                        → ``ip_share_view:{client}``   (20/min, the same
                          strictness as the auth routes)

The client IP is derived spoof-proof (D3, mirroring the monolith's
implementation): walk ``X-Forwarded-For`` right-to-left and take the first
entry NOT matching TRUSTED_PROXIES (a trusted proxy appends what it observed,
so attacker-supplied leftmost entries cannot rotate the bucket);
``CF-Connecting-IP`` is honored only when the immediate peer is trusted AND no
untrusted XFF entry remains. Without a trusted peer the connection peer address
is used. The Next.js frontend forwards a single derived client address as
``X-Forwarded-For`` (see frontend ``src/lib/api/client-ip.ts``).

Failure semantics: if Redis is unreachable the limiter fails OPEN (availability
over strictness), logs an error, reports ``degraded`` via the ``healthy`` flag
(surfaced by /api/v1/health), and retries Redis after a short cooldown instead
of stalling every request.
"""

import ipaddress
import logging
import os
import time

from config import trusted_proxies as parse_trusted_proxies
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from serving import is_navigation_request, sandbox_headers
from starlette.responses import JSONResponse, Response

logger = logging.getLogger(__name__)

AUTH_LIMIT_PER_WINDOW = 20
SHARE_PUBLIC_LIMIT_PER_WINDOW = AUTH_LIMIT_PER_WINDOW  # viewer class, 20/min
# D4: share asset reads (public file/image routes) get their own, higher
# per-IP budget so an asset-heavy archived page neither 429s itself nor
# consumes the strict viewer/auth budgets. Overridable via
# SHARE_ASSET_LIMIT_PER_WINDOW. 3000/min: browsing several pages of an
# archived site pulls hundreds of sub-resources per page.
SHARE_ASSET_LIMIT_PER_WINDOW = 3000
SHARE_ASSET_LIMIT_ENV = "SHARE_ASSET_LIMIT_PER_WINDOW"
# Authenticated archive file/asset reads (viewer iframe sub-resources) get a
# separate per-user bucket; the general 600/min API bucket was exhausted by a
# few page loads of an archived site.
ARCHIVE_ASSET_LIMIT_PER_WINDOW = 6000
ARCHIVE_ASSET_LIMIT_ENV = "ARCHIVE_ASSET_LIMIT_PER_WINDOW"
AUTHENTICATED_LIMIT_PER_WINDOW = 600
WINDOW_SECONDS = 60

# While the limiter is marked down it stops contacting Redis for this long
# (requests fail open in the interim), so a dead Redis cannot add latency to
# every request or flood the logs.
FAILURE_COOLDOWN_SECONDS = 5.0

_KEY_PREFIX = "ratelimit"

_SHARE_PUBLIC_PREFIX = "/api/v1/share/public/"
_ARCHIVE_PAGES_PREFIX = "/api/v1/archive/pages/"

RATE_LIMITED_HTML = (
    "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
    "<title>Too many requests</title><style>body{margin:0;font:16px/1.5 "
    "system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;"
    "color:#1f2933;background:#f5f7fa}main{max-width:28rem;padding:2rem;"
    "text-align:center}h1{font-size:1.25rem;margin:0 0 .75rem}p{margin:0;"
    "color:#52606d}</style></head><body><main><h1>Too many requests</h1>"
    "<p>You are browsing faster than we allow right now. Please wait a "
    "moment and reload this page.</p></main></body></html>"
)


def _limit_from_env(env_name: str, default: int, raw: str | None = None) -> int:
    """Non-integer or <1 values fall back to the default, so a mistyped env
    can never turn a class into a deny-all (0) or an unbounded budget."""
    source = os.environ.get(env_name) if raw is None else raw
    if not source or not source.strip():
        return default
    try:
        value = int(source)
    except ValueError:
        return default
    return value if value >= 1 else default


def share_asset_limit_from_env(raw: str | None = None) -> int:
    """Parse SHARE_ASSET_LIMIT_PER_WINDOW (D4). Default 3000."""
    return _limit_from_env(SHARE_ASSET_LIMIT_ENV, SHARE_ASSET_LIMIT_PER_WINDOW, raw)


def archive_asset_limit_from_env(raw: str | None = None) -> int:
    """Parse ARCHIVE_ASSET_LIMIT_PER_WINDOW. Default 6000."""
    return _limit_from_env(ARCHIVE_ASSET_LIMIT_ENV, ARCHIVE_ASSET_LIMIT_PER_WINDOW, raw)


def is_archive_asset_route(path: str) -> bool:
    """Whether a path is an archived file/asset read:
    ``/api/v1/archive/pages/{page_id}/f/{path}`` (routers/archive.py)."""
    if not path.startswith(_ARCHIVE_PAGES_PREFIX):
        return False
    parts = path[len(_ARCHIVE_PAGES_PREFIX):].split("/", 2)
    return len(parts) == 3 and bool(parts[0]) and parts[1] == "f"


def is_share_asset_route(path: str) -> bool:
    """Whether a public share path is an asset-class read (D4).

    Matches the real routes in routers/share.py: ``/public/{token}/f/{path}``
    (archived file proxy) and ``/public/{token}/images`` (image listing).
    Everything else under /public — notably ``/public/{token}`` itself, the
    viewer resolve/validate route — is viewer class. Undefined sub-paths
    fall to the stricter viewer class.
    """
    parts = path[len(_SHARE_PUBLIC_PREFIX):].split("/")
    if len(parts) == 2 and parts[0] and parts[1] == "images":
        return True
    return len(parts) >= 3 and bool(parts[0]) and parts[1] == "f"


def rate_limit_ip_key(ip: str) -> str:
    """Bucket key for an address: IPv4-mapped IPv6 collapses to plain IPv4,
    and IPv6 is keyed on its /64 (one subscriber can rotate within a /64
    freely, so per-address keys would be a free limit bypass)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        net = ipaddress.ip_network(f"{addr}/64", strict=False)
        return f"{net.network_address}/64"
    return str(addr)


def client_ip_for_request(request: Request, trusted_proxies: tuple[str, ...] = ()) -> str:
    """Spoof-proof real client IP (D3, mirrors the monolith's derivation).

    Forwarding headers are trusted ONLY when the immediate peer matches a
    TRUSTED_PROXIES entry; otherwise the connection peer address is the
    identity and every forwarding header is ignored.

    Behind a trusted peer:

    - ``X-Forwarded-For`` is walked RIGHT to LEFT and the first entry not
      itself matching TRUSTED_PROXIES is the client. A trusted proxy appends
      the address it observed, so attacker-supplied leftmost entries cannot
      rotate the limit key. The Next.js frontend (the normal trusted peer)
      forwards exactly ONE already-derived address (CF-Connecting-IP →
      X-Real-IP → nginx's appended hop), so in practice this is that value.
      An unparseable entry is never trusted and never becomes a key: the
      walk stops there and the peer address is used instead.
    - ``CF-Connecting-IP`` (must be a valid IP) is honored only when no
      untrusted XFF entry remains.
    - Failing both, the rightmost XFF entry (what the nearest trusted hop
      appended) is used, else the peer.

    Every returned address is normalized (``ipaddress`` canonical form) so
    textual variants of the same IP share one bucket.
    """
    peer = request.client.host if request.client else "unknown"
    if not _peer_is_trusted(request, trusted_proxies):
        return peer

    cf_ip = _normalize_ip(request.headers.get("cf-connecting-ip"))

    xff = request.headers.get("x-forwarded-for") or ""
    entries = [entry.strip() for entry in xff.split(",") if entry.strip()]

    if entries:
        for entry in reversed(entries):
            normalized = _normalize_ip(entry)
            if normalized is None:
                # Garbage cannot vouch for itself as a proxy, and must not
                # become a (rotatable) bucket key either.
                return peer
            if not _addr_is_trusted(normalized, trusted_proxies):
                return normalized

        # Only trusted proxies appear in XFF: no untrusted entry remains, so
        # the trusted edge's CF-Connecting-IP wins; without it, the rightmost
        # entry (what the nearest trusted hop appended) is the best remaining
        # candidate — never the peer address, which is just the last proxy.
        if cf_ip:
            return cf_ip
        return _normalize_ip(entries[-1]) or peer

    if cf_ip:
        return cf_ip

    return peer


def _normalize_ip(value: str | None) -> str | None:
    """Canonical text form of a valid IP address, else None."""
    candidate = (value or "").strip()
    if not candidate:
        return None
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _addr_is_trusted(addr: str, trusted_proxies: tuple[str, ...]) -> bool:
    """Whether an XFF entry (or peer address) matches the trust list.

    Unparseable entries are never trusted — garbage cannot vouch for itself.
    """
    try:
        addr_ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    for entry in trusted_proxies:
        try:
            if "/" in entry:
                if addr_ip in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr_ip == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def _peer_is_trusted(request: Request, trusted_proxies: tuple[str, ...]) -> bool:
    peer = request.client.host if request.client else ""
    if not peer:
        return False
    return _addr_is_trusted(peer, trusted_proxies)


class RedisRateLimiter:
    """Fixed-window counter in Redis; fails open when Redis is unavailable."""

    def __init__(
        self,
        redis_url: str | None = None,
        client=None,
        *,
        window: int = WINDOW_SECONDS,
        failure_cooldown: float = FAILURE_COOLDOWN_SECONDS,
        clock=time.monotonic,
    ):
        self._redis_url = os.environ.get("REDIS_URL") if redis_url is None else redis_url
        self._client = client  # injection point for tests (fakeredis)
        self.window = window
        self._failure_cooldown = failure_cooldown
        self._clock = clock
        self.healthy = True
        self._down_until = 0.0
        self._down_reason: str | None = None

    # -- health -----------------------------------------------------------

    @property
    def health(self) -> str:
        return "ok" if self.healthy else "degraded"

    # -- core -------------------------------------------------------------

    def _get_client(self):
        if self._client is not None:
            return self._client
        if not self._redis_url:
            return None
        import redis

        # Short socket timeouts: a hung Redis must not stall requests.
        self._client = redis.Redis.from_url(
            self._redis_url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        return self._client

    def check(self, kind: str, identity: str, limit: int) -> bool:
        """Record a hit and return whether the caller is within the limit."""
        now = self._clock()
        if now < self._down_until:
            return True  # fail open while marked down

        try:
            client = self._get_client()
            if client is None:
                self._mark_down(now, "REDIS_URL not set — rate limiting disabled")
                return True

            key = f"{_KEY_PREFIX}:{kind}:{identity}"
            pipe = client.pipeline(transaction=True)
            pipe.incr(key)
            pipe.ttl(key)
            count, ttl = pipe.execute()

            if int(ttl) < 0:
                # Fresh key (or a key that lost its TTL): (re-)arm the bounded
                # expiry so no counter can outlive the window.
                client.expire(key, self.window)

            self._mark_up()
            return int(count) <= limit
        except Exception as exc:  # noqa: BLE001 — any Redis failure fails open
            self._mark_down(now, exc)
            return True

    def _mark_down(self, now: float, reason) -> None:
        was_healthy = self.healthy
        self.healthy = False
        self._down_until = now + self._failure_cooldown
        self._down_reason = str(reason)
        # One loud error per outage episode, not one per request.
        if was_healthy:
            logger.error("Rate limiter unavailable (%s) — failing OPEN until Redis recovers", reason)

    def _mark_up(self) -> None:
        self.healthy = True
        self._down_until = 0.0
        self._down_reason = None


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(
        self,
        app,
        limiter: RedisRateLimiter | None = None,
        auth_limit: int = AUTH_LIMIT_PER_WINDOW,
        authenticated_limit: int = AUTHENTICATED_LIMIT_PER_WINDOW,
        share_public_limit: int = SHARE_PUBLIC_LIMIT_PER_WINDOW,
        share_asset_limit: int | None = None,
        archive_asset_limit: int | None = None,
        window: int = WINDOW_SECONDS,
        trusted_proxies: tuple[str, ...] = (),
    ):
        super().__init__(app)
        self.limiter = limiter if limiter is not None else RedisRateLimiter(window=window)
        self.auth_limit = auth_limit
        self.authenticated_limit = authenticated_limit
        self.share_public_limit = share_public_limit
        self.share_asset_limit = (
            share_asset_limit if share_asset_limit is not None else share_asset_limit_from_env()
        )
        self.archive_asset_limit = (
            archive_asset_limit if archive_asset_limit is not None else archive_asset_limit_from_env()
        )
        self.window = window
        self.trusted_proxies = trusted_proxies if trusted_proxies else parse_trusted_proxies()

    def _rate_limited(self, request: Request):
        """429 shaped for who is asking: a small friendly HTML page for
        browser navigations (an archived link click must never show raw JSON),
        flat JSON for API/subresource callers. Both carry Retry-After."""
        retry = {"Retry-After": str(self.window)}
        if is_navigation_request(request.headers):
            return Response(
                content=RATE_LIMITED_HTML,
                status_code=429,
                media_type="text/html; charset=utf-8",
                headers={**sandbox_headers("text/html"), **retry, "Cache-Control": "no-store"},
            )
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded", "api_version": "v1"},
            headers=retry,
        )

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # Health check exempt
        if path == "/api/v1/health":
            return await call_next(request)

        # Auth routes: per-client-IP limit (real client IP, not the proxy's)
        if path.startswith("/api/v1/auth/"):
            ip = rate_limit_ip_key(client_ip_for_request(request, self.trusted_proxies))
            if not self.limiter.check("ip_auth", ip, self.auth_limit):
                return self._rate_limited(request)

        # Public share routes (D4): two per-IP classes with disjoint Redis
        # namespaces. Asset reads (archived file/image routes) get the higher
        # SHARE_ASSET_LIMIT_PER_WINDOW budget so an asset-heavy archived page
        # neither exhausts itself nor consumes the strict viewer class
        # (resolve/validate, 20/min) or the auth class budget.
        elif path.startswith("/api/v1/share/public/"):
            ip = rate_limit_ip_key(client_ip_for_request(request, self.trusted_proxies))
            if is_share_asset_route(path):
                if not self.limiter.check("ip_share_asset", ip, self.share_asset_limit):
                    return self._rate_limited(request)
            elif not self.limiter.check("ip_share_view", ip, self.share_public_limit):
                return self._rate_limited(request)

        # Archived file/asset reads: separate, much higher per-user bucket so a
        # browsed archived site's sub-resources never exhaust the API budget.
        elif is_archive_asset_route(path) and hasattr(request.state, "user_id"):
            if not self.limiter.check(
                "user_archive_asset", request.state.user_id, self.archive_asset_limit
            ):
                return self._rate_limited(request)

        # Authenticated routes: per-user limit
        elif hasattr(request.state, "user_id") and not self.limiter.check(
            "user", request.state.user_id, self.authenticated_limit
        ):
            return self._rate_limited(request)

        return await call_next(request)
