"""Tests for the daily per-network registration cap and the no-client_id
budget (server-public-launch-hardening D2, storage-quotas spec ›
"Per-network registration volume caps").

  - ``registration_network_limiter`` is config-bounded: burst ==
    ``registration_per_ip_daily_limit``, refill spread over 24h.
  - It is chained behind the per-minute burst under a single
    ``registration_limiter.is_allowed()`` call, so the daily cap gates
    EVERY /register outcome (fresh 201, re-unlock 200, 409, 401) — the
    sibling-gate position from design D2.
  - Route wiring: exhausting the daily network bucket → 429
    ``rate_limit_exceeded`` with a bounded Retry-After (capped via the
    existing ``retry_after_headers`` mechanism).
  - IPv6 clients rotating addresses inside one /64 share both windows'
    buckets; a different /64 is independent.
  - Registrations WITHOUT client_id charge the per-instance budget to a
    synthetic bucket keyed by the normalized network ("network:<key>"),
    so omitting the identifier grants no extra registrations.
"""

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api import rate_limiter as rl
from app.api.rate_limiter import (
    RegistrationIpLimiter,
    RateLimiter,
    ip_network_key,
)
from app.config import settings
from app.models.client import Client


# ---------------------------------------------------------------------------
# Helpers (mirroring test_auth_security.py's request/sentinel patterns)
# ---------------------------------------------------------------------------


def _make_request(headers=None, peer=("5.6.7.8", 44344)):
    """Build a minimal starlette Request for the register route."""
    from starlette.requests import Request

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/auth/register",
        "headers": [
            (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
        ],
        "query_string": b"",
        "client": peer,
        "server": ("testserver", 80),
        "scheme": "http",
    }
    return Request(scope)


def _network_sentinel(per_minute_capacity=50, daily_capacity=2):
    """A fresh RegistrationIpLimiter with the production shape (per-minute
    burst + daily per-network cap), at a small daily capacity so the 20/day
    cap is cheap to exhaust in-test. The per-minute capacity is large so
    only the daily window is under test."""
    return RegistrationIpLimiter(
        per_minute=RateLimiter(rate=5 / 60, capacity=per_minute_capacity),
        daily=RateLimiter(rate=daily_capacity / 86400, capacity=daily_capacity),
    )


def _instance_sentinel(capacity=50):
    """A fresh RateLimiter with the per-instance limiter's shape."""
    return RateLimiter(rate=capacity / 86400, capacity=capacity)


def _patch_limiters(mp, network_sentinel, instance_sentinel=None):
    """Swap the production singletons for fresh sentinels (isolates the
    tests from cross-test bucket state, same as test_auth_security.py)."""
    mp.setattr("app.api.routes.auth.registration_limiter", network_sentinel)
    mp.setattr(
        "app.api.routes.auth.registration_instance_limiter",
        instance_sentinel if instance_sentinel is not None else _instance_sentinel(),
    )


def _retry_after_cap():
    from app.config import settings

    return getattr(settings, "registration_retry_after_max_seconds", 300)


async def _seed(factory, *objects):
    async with factory() as db:
        for obj in objects:
            db.add(obj)
        await db.commit()


# ---------------------------------------------------------------------------
# Limiter shape / wiring
# ---------------------------------------------------------------------------


class TestDailyNetworkLimiterShape:
    def test_config_bounded(self):
        """Burst == configured daily limit; refill spreads over 24h
        (mirrors the per-instance limiter's construction)."""
        limiter = rl.registration_network_limiter
        limit = settings.registration_per_ip_daily_limit
        assert limiter.capacity == limit
        assert abs(limiter.rate - limit / 86400) < 1e-12

    def test_chained_behind_per_minute_in_registration_limiter(self):
        composite = rl.registration_limiter
        assert isinstance(composite, RegistrationIpLimiter)
        assert composite.daily is rl.registration_network_limiter
        # The per-minute burst keeps its production size (5/min, burst 5).
        assert abs(composite.per_minute.rate - 5 / 60) < 1e-12
        assert composite.per_minute.capacity == 5

    def test_per_minute_denial_leaves_daily_budget_intact(self, monkeypatch):
        """A request the burst window denies never consults — and never
        charges — the daily window."""
        clock = {"now": 1000.0}
        monkeypatch.setattr("app.api.rate_limiter.time.monotonic", lambda: clock["now"])
        composite = _network_sentinel(per_minute_capacity=1, daily_capacity=5)

        assert composite.is_allowed("203.0.113.9")[0] is True
        composite.charge_daily("203.0.113.9")  # a new key was minted
        allowed, retry_after = composite.is_allowed("203.0.113.9")
        assert allowed is False
        assert retry_after > 0  # per-minute-scale, not hours-scale

        daily_bucket = composite.daily._buckets["203.0.113.9"]
        assert daily_bucket.tokens == pytest.approx(4.0), (
            "the daily bucket lost a token to a request the per-minute "
            "window denied"
        )

    def test_daily_denial_reports_daily_refill_estimate(self, monkeypatch):
        """When only the daily window is exhausted the returned Retry-After
        estimate is the daily refill math (deficit / daily rate)."""
        clock = {"now": 1000.0}
        monkeypatch.setattr("app.api.rate_limiter.time.monotonic", lambda: clock["now"])
        composite = _network_sentinel(per_minute_capacity=50, daily_capacity=1)

        assert composite.is_allowed("203.0.113.9")[0] is True
        composite.charge_daily("203.0.113.9")
        allowed, retry_after = composite.is_allowed("203.0.113.9")
        assert allowed is False
        assert retry_after == pytest.approx(86400.0)  # 1 token at 1/86400 per s


# ---------------------------------------------------------------------------
# Route wiring: daily cap reached → 429 with bounded Retry-After
# ---------------------------------------------------------------------------


class TestDailyCapRoute:
    @pytest.mark.asyncio
    async def test_daily_cap_reached_returns_429_with_bounded_retry_after(
        self, sqlite_db
    ):
        """Spec scenario "Daily cap reached": after the day's budget is
        spent, another registration attempt from the same network is
        rejected 429 rate_limit_exceeded with a bounded Retry-After."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _network_sentinel(daily_capacity=1)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, sentinel)
            async with factory() as db:
                first = await register(
                    _make_request(),
                    body=RegisterRequest(client_id="daily-inst-1"),
                    db=db,
                )
                assert first.api_key  # 201, budget spent

            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await register(
                        _make_request(),
                        body=RegisterRequest(client_id="daily-inst-2"),
                        db=db,
                    )

        assert exc.value.status_code == 429
        assert exc.value.detail["error"] == "rate_limit_exceeded"
        assert exc.value.detail["api_version"] == "v1"
        retry_after = int(exc.value.headers["Retry-After"])
        assert 1 <= retry_after <= _retry_after_cap()

    @pytest.mark.asyncio
    async def test_non_fresh_outcomes_do_not_charge_daily_cap(self, sqlite_db):
        """Re-auth outcomes (409/200/401) are free on shared NAT: only a
        successful NEW key creation spends the daily network budget."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        await _seed(factory, Client(
            id="cap-client",
            api_key_hash=Client.hash_key("cap-key"),
            extension_instance_id="cap-inst",
        ))
        sentinel = _network_sentinel(daily_capacity=1)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, sentinel)
            for _ in range(3):
                async with factory() as db:
                    with pytest.raises(HTTPException) as exc:
                        await register(
                            _make_request(),
                            body=RegisterRequest(client_id="cap-inst"),
                            db=db,
                        )
                assert exc.value.status_code == 409
            # Budget untouched: a genuinely new key still succeeds ...
            async with factory() as db:
                fresh = await register(
                    _make_request(),
                    body=RegisterRequest(client_id="cap-new"),
                    db=db,
                )
            assert fresh.api_key
            # ... and now the daily budget is spent -> 429 before dedup.
            async with factory() as db:
                with pytest.raises(HTTPException) as second:
                    await register(
                        _make_request(),
                        body=RegisterRequest(client_id="cap-inst"),
                        db=db,
                    )

        assert second.value.status_code == 429
        assert second.value.detail["error"] == "rate_limit_exceeded"

    @pytest.mark.asyncio
    async def test_per_minute_exhaustion_does_not_drain_daily_budget(
        self, sqlite_db, monkeypatch
    ):
        """End-to-end version of the unit invariant: requests denied by the
        burst window leave the daily allowance untouched."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        clock = {"now": 1000.0}
        monkeypatch.setattr(
            "app.api.rate_limiter.time.monotonic", lambda: clock["now"]
        )
        sentinel = _network_sentinel(per_minute_capacity=1, daily_capacity=5)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, sentinel)
            async with factory() as db:
                await register(
                    _make_request(),
                    body=RegisterRequest(client_id="burst-1"),
                    db=db,
                )
            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await register(
                        _make_request(),
                        body=RegisterRequest(client_id="burst-2"),
                        db=db,
                    )
            assert exc.value.status_code == 429  # burst window denied

        daily_bucket = sentinel.daily._buckets["5.6.7.8"]
        assert daily_bucket.tokens == pytest.approx(4.0)


# ---------------------------------------------------------------------------
# IPv6 /64 bucketing through the route
# ---------------------------------------------------------------------------


class TestIpv6Slash64Bucketing:
    @pytest.mark.asyncio
    async def test_rotated_addresses_in_one_slash64_share_the_daily_bucket(
        self, sqlite_db
    ):
        """Spec scenario "IPv6 rotation within a /64": registrations from
        ``2001:db8:1:2::1`` and ``2001:db8:1:2::2`` share ONE bucket and the
        excess request receives 429."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _network_sentinel(daily_capacity=1)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, sentinel)
            async with factory() as db:
                first = await register(
                    _make_request(peer=("2001:db8:1:2::1", 1234)),
                    body=RegisterRequest(client_id="v6-inst-1"),
                    db=db,
                )
                assert first.api_key

            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await register(
                        _make_request(peer=("2001:db8:1:2::2", 1234)),
                        body=RegisterRequest(client_id="v6-inst-2"),
                        db=db,
                    )

        assert exc.value.status_code == 429
        assert exc.value.detail["error"] == "rate_limit_exceeded"
        # Both windows keyed by the /64 prefix, not the raw address.
        assert "2001:db8:1:2::/64" in sentinel.daily._buckets
        assert "2001:db8:1:2::1" not in sentinel.daily._buckets

    @pytest.mark.asyncio
    async def test_different_slash64_is_an_independent_bucket(self, sqlite_db):
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _network_sentinel(daily_capacity=1)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, sentinel)
            async with factory() as db:
                first = await register(
                    _make_request(peer=("2001:db8:1:2::1", 1234)),
                    body=RegisterRequest(client_id="v6-a"),
                    db=db,
                )
                assert first.api_key

            # Neighbouring /64 → own budget.
            async with factory() as db:
                second = await register(
                    _make_request(peer=("2001:db8:1:3::1", 1234)),
                    body=RegisterRequest(client_id="v6-b"),
                    db=db,
                )
                assert second.api_key

        assert set(sentinel.daily._buckets) == {
            "2001:db8:1:2::/64",
            "2001:db8:1:3::/64",
        }

    @pytest.mark.asyncio
    async def test_rotated_v6_addresses_share_the_per_minute_bucket_too(
        self, sqlite_db, monkeypatch
    ):
        """D2 applies the /64 normalization to the per-minute window as
        well: rotation inside one prefix cannot outrun the 5/min burst."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        clock = {"now": 1000.0}
        monkeypatch.setattr(
            "app.api.rate_limiter.time.monotonic", lambda: clock["now"]
        )
        sentinel = _network_sentinel(per_minute_capacity=2, daily_capacity=100)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, sentinel)
            for suffix in (1, 2):
                async with factory() as db:
                    await register(
                        _make_request(peer=(f"2001:db8:1:2::{suffix}", 1234)),
                        body=RegisterRequest(client_id=f"burst-v6-{suffix}"),
                        db=db,
                    )
            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await register(
                        _make_request(peer=("2001:db8:1:2::3", 1234)),
                        body=RegisterRequest(client_id="burst-v6-3"),
                        db=db,
                    )

        assert exc.value.status_code == 429
        assert set(sentinel.per_minute._buckets) == {"2001:db8:1:2::/64"}


# ---------------------------------------------------------------------------
# No-client_id budget (spec scenario "Omitting client_id grants no extra
# budget")
# ---------------------------------------------------------------------------


class TestNoClientIdBudget:
    @pytest.mark.asyncio
    async def test_no_client_id_charges_synthetic_network_bucket(self, sqlite_db):
        """A registration without client_id consults the per-instance
        limiter with the synthetic ``network:<key>`` bucket."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _instance_sentinel()
        seen_keys = []
        original = sentinel.is_allowed

        def _spy(key, tokens=1):
            seen_keys.append(key)
            return original(key, tokens)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(sentinel, "is_allowed", _spy)
            _patch_limiters(mp, _network_sentinel(), sentinel)
            async with factory() as db:
                await register(_make_request(peer=("203.0.113.9", 5)), db=db)

        assert seen_keys == ["network:203.0.113.9"]

    @pytest.mark.asyncio
    async def test_exhausting_synthetic_bucket_returns_429(self, sqlite_db):
        """Spec scenario: once the network's no-client_id instance budget
        is exhausted, another client_id-less registration is 429."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _instance_sentinel(capacity=2)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, _network_sentinel(), sentinel)
            for _ in range(2):
                async with factory() as db:
                    response = await register(
                        _make_request(peer=("203.0.113.9", 5)), db=db
                    )
                    assert response.api_key

            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await register(_make_request(peer=("203.0.113.9", 5)), db=db)

        assert exc.value.status_code == 429
        assert exc.value.detail["error"] == "rate_limit_exceeded"
        retry_after = int(exc.value.headers["Retry-After"])
        assert 1 <= retry_after <= _retry_after_cap()
        assert set(sentinel._buckets) == {"network:203.0.113.9"}

    @pytest.mark.asyncio
    async def test_client_id_registrations_do_not_touch_synthetic_bucket(
        self, sqlite_db
    ):
        """Registrations WITH a client_id keep the original keying (the
        instance id itself) — the synthetic bucket is no-id only."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _instance_sentinel()

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, _network_sentinel(), sentinel)
            async with factory() as db:
                await register(
                    _make_request(peer=("203.0.113.9", 5)),
                    body=RegisterRequest(client_id="with-id"),
                    db=db,
                )

        assert set(sentinel._buckets) == {"with-id"}

    @pytest.mark.asyncio
    async def test_synthetic_buckets_are_per_network(self, sqlite_db):
        """Distinct networks have independent no-client_id budgets."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _instance_sentinel(capacity=1)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, _network_sentinel(), sentinel)
            async with factory() as db:
                first = await register(
                    _make_request(peer=("203.0.113.9", 5)), db=db
                )
                assert first.api_key

            # A different network still has its full budget...
            async with factory() as db:
                second = await register(
                    _make_request(peer=("203.0.113.10", 5)), db=db
                )
                assert second.api_key

            # ...while the first network's is spent.
            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await register(_make_request(peer=("203.0.113.9", 5)), db=db)

        assert exc.value.status_code == 429
        assert set(sentinel._buckets) == {
            "network:203.0.113.9",
            "network:203.0.113.10",
        }

    @pytest.mark.asyncio
    async def test_no_client_id_ipv6_uses_slash64_key(self, sqlite_db):
        """The synthetic no-client_id bucket inherits the /64
        normalization: rotated v6 addresses share one budget."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _instance_sentinel(capacity=1)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, _network_sentinel(), sentinel)
            async with factory() as db:
                first = await register(
                    _make_request(peer=("2001:db8:1:2::1", 1234)), db=db
                )
                assert first.api_key

            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await register(
                        _make_request(peer=("2001:db8:1:2::2", 1234)), db=db
                    )

        assert exc.value.status_code == 429
        assert set(sentinel._buckets) == {"network:2001:db8:1:2::/64"}

    @pytest.mark.asyncio
    async def test_no_client_id_registrations_persist_normally(self, sqlite_db):
        """The new charge does not change the happy path: a client_id-less
        registration still creates exactly one client row."""
        from app.api.routes.auth import register

        _engine, factory = sqlite_db

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, _network_sentinel(), _instance_sentinel())
            async with factory() as db:
                response = await register(_make_request(), db=db)

        async with factory() as db:
            rows = (await db.execute(select(Client))).scalars().all()
        assert len(rows) == 1
        assert rows[0].id == response.client_id
        assert rows[0].extension_instance_id is None


# ---------------------------------------------------------------------------
# Key-normalization sanity at the limiter boundary
# ---------------------------------------------------------------------------


class TestRouteKeyNormalization:
    @pytest.mark.asyncio
    async def test_ipv4_keys_by_full_address(self, sqlite_db):
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _network_sentinel(daily_capacity=1)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, sentinel)
            async with factory() as db:
                await register(
                    _make_request(peer=("203.0.113.9", 5)),
                    body=RegisterRequest(client_id="v4-a"),
                    db=db,
                )
            # A different IPv4 address is a different bucket.
            async with factory() as db:
                response = await register(
                    _make_request(peer=("203.0.113.10", 5)),
                    body=RegisterRequest(client_id="v4-b"),
                    db=db,
                )
                assert response.api_key

        assert set(sentinel.daily._buckets) == {
            "203.0.113.9",
            "203.0.113.10",
        }

    @pytest.mark.asyncio
    async def test_proxy_resolved_ip_is_normalized_too(self, sqlite_db, monkeypatch):
        """With TRUST_PROXY enabled the XFF-derived IP — not the peer — is
        normalized into the limiter key."""
        from app.api.routes.auth import RegisterRequest, register

        _engine, factory = sqlite_db
        sentinel = _network_sentinel(daily_capacity=1)
        monkeypatch.setattr(settings, "trust_proxy", True)

        with pytest.MonkeyPatch.context() as mp:
            _patch_limiters(mp, sentinel)
            async with factory() as db:
                await register(
                    _make_request(
                        headers={"X-Forwarded-For": "2001:db8:1:2::1"},
                        peer=("198.51.100.9", 5),
                    ),
                    body=RegisterRequest(client_id="xff-v6"),
                    db=db,
                )

        assert set(sentinel.daily._buckets) == {"2001:db8:1:2::/64"}

    def test_helper_available_from_rate_limiter_module(self):
        """The helper is public/importable and agrees with ipaddress for a
        representative address."""
        assert ip_network_key("2001:db8:ffff:5:6:7:8:9") == "2001:db8:ffff:5::/64"
