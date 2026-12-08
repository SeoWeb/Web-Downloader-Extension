"""Login-specific throttling (harden-login-security D1-D5).

Kept in its own middleware (not rate_limit.py) so the generic limiter stays
untouched. Applies ONLY to exactly ``POST /api/v1/auth/login``:

- per-IP class ``login_ip``: 10/min, a Redis namespace separate from the
  generic 20/min ``ip_auth`` bucket (both counters still increment);
- per-account failure backoff: 5 failed logins (HTTP 401) for the same
  normalized email within 15 minutes block further attempts with 429 +
  ``Retry-After`` (capped at 300 s) WITHOUT forwarding. Blocked attempts do
  not increment; a 200 clears the counter. The Redis key holds only a hash
  of the email.

Everything fails OPEN when Redis is unavailable (same rule as the limiter).
"""

import hashlib
import json
import logging

from config import trusted_proxies as parse_trusted_proxies
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from middleware.rate_limit import (
    _KEY_PREFIX,
    RedisRateLimiter,
    client_ip_for_request,
    rate_limit_ip_key,
)

logger = logging.getLogger(__name__)

LOGIN_PATH = "/api/v1/auth/login"
LOGIN_LIMIT_PER_WINDOW = 10
LOGIN_FAIL_THRESHOLD = 5
LOGIN_FAIL_WINDOW_SECONDS = 900
LOGIN_RETRY_AFTER_CAP_SECONDS = 300
LOGIN_BODY_MAX_BYTES = 4096


def login_account_key(email: str) -> str:
    """Redis key for an email's failure counter (hash only, never the address)."""
    normalized = email.strip().lower()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    return f"{_KEY_PREFIX}:loginacct:{digest}"


async def _login_email(request: Request) -> str | None:
    """The submitted email, or None when absent/unparseable/oversized (the
    per-account check is then skipped; per-IP still applies)."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > LOGIN_BODY_MAX_BYTES:
        return None
    body = await request.body()  # cached by Starlette: the handler still gets it
    if len(body) > LOGIN_BODY_MAX_BYTES:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    email = data.get("email") if isinstance(data, dict) else None
    return email if isinstance(email, str) and email.strip() else None


class LoginThrottleMiddleware(BaseHTTPMiddleware):
    def __init__(
        self,
        app,
        limiter: RedisRateLimiter | None = None,
        login_limit: int = LOGIN_LIMIT_PER_WINDOW,
        fail_threshold: int = LOGIN_FAIL_THRESHOLD,
        fail_window: int = LOGIN_FAIL_WINDOW_SECONDS,
        trusted_proxies: tuple[str, ...] = (),
    ):
        super().__init__(app)
        self.limiter = limiter if limiter is not None else RedisRateLimiter()
        self.login_limit = login_limit
        self.fail_threshold = fail_threshold
        self.fail_window = fail_window
        self.trusted_proxies = trusted_proxies if trusted_proxies else parse_trusted_proxies()

    @staticmethod
    def _limited(retry_after: int):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded", "api_version": "v1"},
            headers={"Retry-After": str(retry_after)},
        )

    # -- Redis helpers: every one fails open --------------------------------

    def _redis(self):
        try:
            return self.limiter._get_client()
        except Exception as exc:  # noqa: BLE001
            self.limiter._mark_down(self.limiter._clock(), exc)
            return None

    def _blocked_for(self, key: str) -> int | None:
        """Seconds to retry after when the account is locked, else None."""
        client = self._redis()
        if client is None:
            return None
        try:
            count = client.get(key)
            if count is None or int(count) < self.fail_threshold:
                return None
            ttl = int(client.ttl(key))
            return min(max(ttl, 1), LOGIN_RETRY_AFTER_CAP_SECONDS)
        except Exception as exc:  # noqa: BLE001
            self.limiter._mark_down(self.limiter._clock(), exc)
            return None

    def _record_failure(self, key: str) -> None:
        client = self._redis()
        if client is None:
            return
        try:
            pipe = client.pipeline(transaction=True)
            pipe.incr(key)
            pipe.ttl(key)
            _count, ttl = pipe.execute()
            if int(ttl) < 0:  # fresh (or TTL-less) key: arm the bounded window
                client.expire(key, self.fail_window)
        except Exception as exc:  # noqa: BLE001
            self.limiter._mark_down(self.limiter._clock(), exc)

    def _clear(self, key: str) -> None:
        client = self._redis()
        if client is None:
            return
        try:
            client.delete(key)
        except Exception as exc:  # noqa: BLE001
            self.limiter._mark_down(self.limiter._clock(), exc)

    async def dispatch(self, request: Request, call_next):
        if request.method != "POST" or request.url.path != LOGIN_PATH:
            return await call_next(request)

        ip = rate_limit_ip_key(client_ip_for_request(request, self.trusted_proxies))
        if not self.limiter.check("login_ip", ip, self.login_limit):
            return self._limited(self.limiter.window)

        email = await _login_email(request)
        key = login_account_key(email) if email else None
        if key is not None:
            retry_after = self._blocked_for(key)
            if retry_after is not None:
                return self._limited(retry_after)

        response = await call_next(request)

        if key is not None:
            if response.status_code == 401:
                self._record_failure(key)
            elif response.status_code == 200:
                self._clear(key)
        return response
