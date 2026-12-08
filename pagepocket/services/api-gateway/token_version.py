"""Per-user token-version lookup with a short in-process cache.

server-side-session-revocation D2: access tokens carry a `ver` claim; logout,
password change and account takeover bump `users.token_version` in auth_db.
The gateway never reads auth_db — it asks `AuthService.GetTokenVersion` and
caches the answer for TTL seconds (LRU-capped), so revocation reaches every
worker within that bound without a per-request round-trip.

Failure semantics: when the lookup fails and nothing is cached the check
FAILS OPEN (signature + expiry are still enforced) with a structured
security-signal log line, matching the rate limiter's precedent.
"""

import logging
import threading
import time
from collections import OrderedDict

import grpc

logger = logging.getLogger(__name__)

VERSION_CACHE_TTL_SECONDS = 30.0
VERSION_CACHE_MAX_ENTRIES = 10_000
VERSION_LOOKUP_TIMEOUT_SECONDS = 2.0

# Version reported for a user the auth-service no longer knows: no issued
# token can carry it (versions start at 1), so every token is rejected.
UNKNOWN_USER_VERSION = 0


def _default_fetcher(user_id: str) -> int:
    import auth_pb2
    from grpc_clients import auth_stub

    resp = auth_stub().GetTokenVersion(
        auth_pb2.GetTokenVersionRequest(user_id=user_id),
        timeout=VERSION_LOOKUP_TIMEOUT_SECONDS,
    )
    return int(resp.version)


class TokenVersionCache:
    def __init__(
        self,
        fetcher=None,
        *,
        ttl: float = VERSION_CACHE_TTL_SECONDS,
        max_entries: int = VERSION_CACHE_MAX_ENTRIES,
        clock=time.monotonic,
    ):
        self._fetcher = fetcher or _default_fetcher
        self._ttl = ttl
        self._max = max_entries
        self._clock = clock
        self._entries: OrderedDict[str, tuple[int, float]] = OrderedDict()
        self._lock = threading.Lock()

    def invalidate(self, user_id: str) -> None:
        with self._lock:
            self._entries.pop(user_id, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def _store(self, user_id: str, version: int) -> None:
        with self._lock:
            self._entries[user_id] = (version, self._clock())
            self._entries.move_to_end(user_id)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)

    def current_version(self, user_id: str) -> int | None:
        """The user's current token_version, or None when unknown (lookup
        failed with nothing cached — the caller fails open). Blocking: run in
        a threadpool from async code."""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(user_id)
            if entry is not None and now - entry[1] < self._ttl:
                self._entries.move_to_end(user_id)
                return entry[0]
        try:
            version = self._fetcher(user_id)
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.NOT_FOUND:
                self._store(user_id, UNKNOWN_USER_VERSION)
                return UNKNOWN_USER_VERSION
            return self._failed(user_id, entry, exc.code().name)
        except Exception as exc:  # noqa: BLE001 — any lookup failure fails open
            return self._failed(user_id, entry, exc.__class__.__name__)
        self._store(user_id, version)
        return version

    def _failed(self, user_id: str, stale: tuple[int, float] | None, reason: str) -> int | None:
        if stale is not None:
            # Keep enforcing the last known version rather than failing open.
            logger.warning("security-signal event=token_version_lookup_failed reason=%s using=stale_cache", reason)
            return stale[0]
        logger.error(
            "security-signal event=token_version_lookup_failed reason=%s using=fail_open "
            "(signature and expiry still enforced)",
            reason,
        )
        return None


version_cache = TokenVersionCache()
