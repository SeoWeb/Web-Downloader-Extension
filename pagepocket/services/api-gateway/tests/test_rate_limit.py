"""Unit tests for the Redis-backed rate limiter (task 4.5).

Runs against fakeredis (no live stack): fixed-window semantics with bounded
expiries, real-client-IP keying behind a proxy (the global-bucket regression),
per-user keying when authenticated, fail-open + degraded health on Redis
outage, and recovery after the failure cooldown.
"""

import os
import time
import unittest
from typing import ClassVar
from unittest import mock

import fakeredis
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from middleware.rate_limit import (
    ARCHIVE_ASSET_LIMIT_PER_WINDOW,
    AUTH_LIMIT_PER_WINDOW,
    AUTHENTICATED_LIMIT_PER_WINDOW,
    SHARE_ASSET_LIMIT_PER_WINDOW,
    SHARE_PUBLIC_LIMIT_PER_WINDOW,
    WINDOW_SECONDS,
    RateLimitMiddleware,
    RedisRateLimiter,
    archive_asset_limit_from_env,
    client_ip_for_request,
    is_archive_asset_route,
    is_share_asset_route,
    share_asset_limit_from_env,
)
from routers.health import build_health_router


class _DownRedis:
    """Stands in for an unreachable Redis: every command raises."""

    def pipeline(self, *args, **kwargs):
        raise ConnectionError("Redis is down")


class _FlakyRedis(fakeredis.FakeStrictRedis):
    """Fails while `down`, else behaves as a real fakeredis client."""

    def __init__(self):
        super().__init__()
        self.down = True

    def pipeline(self, *args, **kwargs):
        if self.down:
            raise ConnectionError("Redis is down")
        return super().pipeline(*args, **kwargs)


class TestWindowSemantics(unittest.TestCase):
    def setUp(self):
        self.client = fakeredis.FakeStrictRedis()
        self.limiter = RedisRateLimiter(client=self.client)

    def test_limit_allows_n_then_denies(self):
        for _ in range(AUTH_LIMIT_PER_WINDOW):
            self.assertTrue(self.limiter.check("ip", "1.2.3.4", AUTH_LIMIT_PER_WINDOW))
        self.assertFalse(self.limiter.check("ip", "1.2.3.4", AUTH_LIMIT_PER_WINDOW))

    def test_authenticated_limit_is_higher(self):
        self.assertGreater(AUTHENTICATED_LIMIT_PER_WINDOW, AUTH_LIMIT_PER_WINDOW)
        for _ in range(AUTHENTICATED_LIMIT_PER_WINDOW):
            self.assertTrue(self.limiter.check("user", "u1", AUTHENTICATED_LIMIT_PER_WINDOW))
        self.assertFalse(self.limiter.check("user", "u1", AUTHENTICATED_LIMIT_PER_WINDOW))

    def test_counter_key_has_bounded_expiry(self):
        """Every key must carry a TTL within the window (bounded memory)."""
        self.limiter.check("ip", "1.2.3.4", 20)
        ttl = self.client.ttl("ratelimit:ip:1.2.3.4")
        self.assertGreater(ttl, 0)
        self.assertLessEqual(ttl, WINDOW_SECONDS)

    def test_key_rearmed_when_ttl_lost(self):
        """A key that lost its TTL must not become an immortal counter."""
        self.limiter.check("ip", "1.2.3.4", 20)
        self.client.persist("ratelimit:ip:1.2.3.4")  # simulate TTL loss
        self.assertEqual(self.client.ttl("ratelimit:ip:1.2.3.4"), -1)
        self.limiter.check("ip", "1.2.3.4", 20)  # re-arms the expiry
        self.assertGreater(self.client.ttl("ratelimit:ip:1.2.3.4"), 0)

    def test_window_expiry_resets_the_bucket(self):
        limiter = RedisRateLimiter(client=self.client, window=1)
        self.assertTrue(limiter.check("ip", "1.2.3.4", 1))
        self.assertFalse(limiter.check("ip", "1.2.3.4", 1))  # window full
        time.sleep(1.1)  # fakeredis honours TTLs in real time
        self.assertEqual(self.client.exists("ratelimit:ip:1.2.3.4"), 0)
        self.assertTrue(limiter.check("ip", "1.2.3.4", 1))  # fresh window

    def test_identities_get_independent_buckets(self):
        self.assertTrue(self.limiter.check("ip", "1.2.3.4", 1))
        self.assertFalse(self.limiter.check("ip", "1.2.3.4", 1))
        self.assertTrue(self.limiter.check("ip", "5.6.7.8", 1))

    def test_healthy_while_redis_responds(self):
        self.limiter.check("ip", "1.2.3.4", 20)
        self.assertTrue(self.limiter.healthy)
        self.assertEqual(self.limiter.health, "ok")


class TestFailOpen(unittest.TestCase):
    def test_redis_down_fails_open_and_marks_degraded(self):
        limiter = RedisRateLimiter(client=_DownRedis())
        self.assertTrue(limiter.check("ip", "1.2.3.4", 1))  # request forwarded
        self.assertFalse(limiter.healthy)
        self.assertEqual(limiter.health, "degraded")

    def test_fail_open_does_not_contact_redis_during_cooldown(self):
        flaky = _FlakyRedis()
        limiter = RedisRateLimiter(client=flaky, failure_cooldown=5.0)
        self.assertTrue(limiter.check("ip", "1.2.3.4", 1))
        self.assertFalse(limiter.healthy)

        flaky.down = False  # Redis recovered...
        # ...but within the cooldown the limiter fails open without calling it
        self.assertTrue(limiter.check("ip", "1.2.3.4", 1))
        self.assertFalse(limiter.healthy)

    def test_recovery_after_cooldown(self):
        now = [0.0]
        flaky = _FlakyRedis()
        limiter = RedisRateLimiter(client=flaky, failure_cooldown=5.0, clock=lambda: now[0])
        self.assertTrue(limiter.check("ip", "1.2.3.4", 1))
        self.assertFalse(limiter.healthy)

        now[0] += 6.0  # cooldown elapsed
        flaky.down = False
        self.assertTrue(limiter.check("ip", "1.2.3.4", 1))
        self.assertTrue(limiter.healthy)  # recovered and counting again
        self.assertFalse(limiter.check("ip", "1.2.3.4", 1))  # limit enforced again

    def test_missing_redis_url_fails_open_degraded(self):
        limiter = RedisRateLimiter(redis_url="", client=None)
        self.assertTrue(limiter.check("ip", "1.2.3.4", 1))
        self.assertFalse(limiter.healthy)


class TestClientIpResolution(unittest.TestCase):
    """Task 1.8 / spec "Spoof-Proof Client IP Derivation": rightmost-untrusted
    XFF walk; CF-Connecting-IP only from a trusted peer with no untrusted XFF
    entry beyond it."""

    def _request(self, headers=None, peer="10.0.0.1"):
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [
                (k.lower().encode(), v.encode())
                for k, v in (headers or {}).items()
            ],
            "query_string": b"",
            "client": (peer, 12345),
        }
        return Request(scope)

    def test_cf_ignored_from_untrusted_peer(self):
        """An untrusted peer's CF-Connecting-IP must not become the identity."""
        req = self._request({"CF-Connecting-IP": "6.6.6.6"}, peer="192.0.2.50")
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "192.0.2.50")

    def test_cf_used_from_trusted_peer_without_xff(self):
        req = self._request({"CF-Connecting-IP": "203.0.113.7"}, peer="10.0.0.9")
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "203.0.113.7")

    def test_xff_ignored_without_trusted_proxies(self):
        req = self._request({"X-Forwarded-For": "198.51.100.1"})
        self.assertEqual(client_ip_for_request(req, ()), "10.0.0.1")

    def test_rightmost_untrusted_xff_entry_wins(self):
        """Trusted proxy appends the real client: rightmost untrusted entry is
        the identity, the trusted hop entries are skipped."""
        req = self._request(
            {"X-Forwarded-For": "203.0.113.7, 198.51.100.1, 10.0.0.9"},
            peer="10.0.0.9",
        )
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "198.51.100.1")

    def test_leftmost_spoofed_entry_ignored(self):
        """Spec scenario: `1.2.3.4, 203.0.113.7` behind a trusted proxy must
        resolve to 203.0.113.7, never the attacker-supplied leftmost."""
        req = self._request({"X-Forwarded-For": "1.2.3.4, 203.0.113.7"}, peer="10.0.0.9")
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "203.0.113.7")

    def test_spoofed_xff_cannot_rotate_the_bucket(self):
        """Rotating the LEFTMOST (spoofable) XFF value must not change the
        identity the limiter buckets on."""
        proxies = ("10.0.0.0/8",)
        for spoofed in ("1.2.3.4", "5.6.7.8", "9.9.9.9"):
            req = self._request({"X-Forwarded-For": f"{spoofed}, 203.0.113.7"}, peer="10.0.0.9")
            self.assertEqual(client_ip_for_request(req, proxies), "203.0.113.7")

    def test_untrusted_peer_xff_ignored_entirely(self):
        req = self._request({"X-Forwarded-For": "198.51.100.1"}, peer="192.0.2.50")
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "192.0.2.50")

    def test_legit_nginx_chain_resolves_real_client(self):
        """nginx (trusted) forwards `X-Forwarded-For: <real client>` — the
        gateway must recover the client, not the nginx address."""
        req = self._request({"X-Forwarded-For": "203.0.113.7"}, peer="10.0.0.9")
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "203.0.113.7")

    def test_all_trusted_chain_with_cf_prefers_cf_header(self):
        """Only trusted proxies in XFF + trusted peer → CF-Connecting-IP is
        honored (no untrusted entry remains beyond it)."""
        req = self._request(
            {"X-Forwarded-For": "10.0.0.2", "CF-Connecting-IP": "203.0.113.7"},
            peer="10.0.0.9",
        )
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "203.0.113.7")

    def test_all_trusted_chain_without_cf_uses_rightmost_entry(self):
        req = self._request({"X-Forwarded-For": "10.0.0.2"}, peer="10.0.0.9")
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "10.0.0.2")

    def test_garbage_xff_entry_is_never_trusted(self):
        """An unparseable XFF entry cannot vouch for itself as a proxy, nor
        become a (rotatable) bucket key: the peer address is used."""
        req = self._request({"X-Forwarded-For": "not-an-ip"}, peer="10.0.0.9")
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "10.0.0.9")

    def test_garbage_rightmost_entry_stops_the_walk(self):
        """A spoofed valid address left of a garbage hop is never reached."""
        req = self._request({"X-Forwarded-For": "1.2.3.4, junk"}, peer="10.0.0.9")
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "10.0.0.9")

    def test_invalid_cf_header_ignored(self):
        req = self._request({"CF-Connecting-IP": "evil"}, peer="10.0.0.9")
        self.assertEqual(client_ip_for_request(req, ("10.0.0.0/8",)), "10.0.0.9")

    def test_frontend_single_value_contract(self):
        """The Next.js frontend (trusted peer) forwards exactly one derived
        address; the gateway keys on exactly that value."""
        req = self._request({"X-Forwarded-For": "203.0.113.7"}, peer="172.18.0.1")
        self.assertEqual(client_ip_for_request(req, ("172.18.0.1",)), "203.0.113.7")

    def test_ip_text_variants_share_one_bucket(self):
        proxies = ("10.0.0.0/8",)
        for variant in ("2001:DB8::1", "2001:db8:0:0::1", " 2001:db8::1 "):
            req = self._request({"X-Forwarded-For": variant}, peer="10.0.0.9")
            self.assertEqual(client_ip_for_request(req, proxies), "2001:db8::1")

    def test_peer_fallback_without_headers(self):
        self.assertEqual(client_ip_for_request(self._request(), ()), "10.0.0.1")


class TestMiddleware(unittest.TestCase):
    def _build_app(self, limiter, *, auth_limit=3, user_limit=5, share_public_limit=20, trusted_proxies=()):
        app = FastAPI()
        app.add_middleware(
            RateLimitMiddleware,
            limiter=limiter,
            auth_limit=auth_limit,
            authenticated_limit=user_limit,
            share_public_limit=share_public_limit,
            trusted_proxies=trusted_proxies,
        )

        # Simulates AuthMiddleware (outermost, added last): stamps user state.
        @app.middleware("http")
        async def fake_auth(request: Request, call_next):
            if request.headers.get("authorization") == "Bearer tok":
                request.state.user_id = "user-1"
            return await call_next(request)

        @app.get("/api/v1/auth/login")
        async def login():
            return {"ok": True}

        @app.get("/api/v1/archive/pages")
        async def pages():
            return {"pages": []}

        return app

    def test_cf_header_from_untrusted_peer_cannot_rotate_bucket(self):
        """Spec: CF-Connecting-IP from a peer not in TRUSTED_PROXIES must be
        ignored — rotating the header cannot rotate into a fresh bucket."""
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter, auth_limit=1)
        with TestClient(app) as client:
            r = client.get("/api/v1/auth/login", headers={"CF-Connecting-IP": "203.0.113.7"})
            self.assertEqual(r.status_code, 200)
            # Same (untrusted) peer bucket — the spoofed CF header changed nothing.
            r = client.get("/api/v1/auth/login", headers={"CF-Connecting-IP": "203.0.113.9"})
            self.assertEqual(r.status_code, 429)
            self.assertIn("Retry-After", r.headers)

    def test_xff_ignored_when_no_trusted_proxies_configured(self):
        """Without TRUSTED_PROXIES, rotating XFF cannot rotate the bucket:
        everything lands in the peer-address bucket."""
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter, auth_limit=1)
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/v1/auth/login", headers={"X-Forwarded-For": "1.1.1.1"}).status_code, 200)
            r = client.get("/api/v1/auth/login", headers={"X-Forwarded-For": "2.2.2.2"})
            self.assertEqual(r.status_code, 429)  # same peer bucket, not a fresh XFF bucket

    def test_public_share_routes_limited_per_ip(self):
        """Task 1.11: /api/v1/share/public/* gets its own 20/min-class per-IP
        bucket; a 429 must not forward the request upstream."""
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter, auth_limit=1, user_limit=1, share_public_limit=1)
        upstream_hits = []

        @app.get("/api/v1/share/public/{token}")
        async def public_share(token: str):
            upstream_hits.append(token)
            return {"page_id": "p1"}

        with TestClient(app) as client:
            self.assertEqual(client.get("/api/v1/share/public/tok").status_code, 200)
            r = client.get("/api/v1/share/public/tok")
            self.assertEqual(r.status_code, 429)
            self.assertIn("Retry-After", r.headers)
            self.assertEqual(upstream_hits, ["tok"])  # the 429 never reached upstream

    def test_authenticated_routes_keyed_by_user_id(self):
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter, user_limit=2)
        with TestClient(app) as client:
            headers = {"Authorization": "Bearer tok"}
            for _ in range(2):
                r = client.get("/api/v1/archive/pages", headers=headers)
                self.assertEqual(r.status_code, 200)
            r = client.get("/api/v1/archive/pages", headers=headers)
            self.assertEqual(r.status_code, 429)

    def test_health_endpoint_exempt_from_limiting(self):
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter, auth_limit=0)  # deny everything
        app.include_router(build_health_router(limiter))
        with TestClient(app) as client:
            r = client.get("/api/v1/health")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["rate_limiter"], "ok")

    def test_health_reports_degraded_when_redis_down(self):
        limiter = RedisRateLimiter(client=_DownRedis())
        app = self._build_app(limiter)
        app.include_router(build_health_router(limiter))
        with TestClient(app) as client:
            r = client.get("/api/v1/auth/login", headers={"CF-Connecting-IP": "1.2.3.4"})
            self.assertEqual(r.status_code, 200)  # fail open
            r = client.get("/api/v1/health")
            self.assertEqual(r.json()["rate_limiter"], "degraded")

    def test_rate_limited_response_shape(self):
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter, user_limit=0)
        with TestClient(app) as client:
            r = client.get("/api/v1/archive/pages", headers={"Authorization": "Bearer tok"})
            self.assertEqual(r.status_code, 429)
            self.assertEqual(r.json()["api_version"], "v1")
            self.assertIn("Retry-After", r.headers)


class TestShareRateClasses(unittest.TestCase):
    """Tasks 4.3/4.4 (spec "Public Share Routes Are Rate Limited"): the
    public share routes split into a viewer class (resolve/validate,
    20/min — the auth-class strictness) and an asset class (archived
    file/image reads, 3000/min default) with disjoint Redis key namespaces;
    share traffic never consumes the auth bucket and vice versa."""

    TRUSTED_PEER = ("10.0.0.0/8",)
    PEER = ("10.0.0.9", 50000)  # the trusted frontend hop

    def _build_app(self, limiter, *, auth_limit=AUTH_LIMIT_PER_WINDOW,
                   share_view_limit=SHARE_PUBLIC_LIMIT_PER_WINDOW,
                   share_asset_limit=None, hits=None):
        app = FastAPI()
        kwargs = {
            "limiter": limiter,
            "auth_limit": auth_limit,
            "share_public_limit": share_view_limit,
            "trusted_proxies": self.TRUSTED_PEER,
        }
        if share_asset_limit is not None:
            kwargs["share_asset_limit"] = share_asset_limit
        app.add_middleware(RateLimitMiddleware, **kwargs)

        # Routes mirror routers/share.py's public shapes (validate, image
        # listing, file proxy) so the middleware classifies real paths.
        @app.get("/api/v1/auth/login")
        async def login():
            return {"ok": True}

        @app.get("/api/v1/share/public/{token}")
        async def viewer(token: str):
            if hits is not None:
                hits.append(token)
            return {"page_id": "p1"}

        @app.get("/api/v1/share/public/{token}/images")
        async def images(token: str):
            return {"images": []}

        @app.get("/api/v1/share/public/{token}/f/{file_path:path}")
        async def file(token: str, file_path: str):
            return {"file": file_path}

        return app

    def _trusted_request(self, client, client_ip):
        """Headers the trusted frontend peer forwards (one derived client
        address, mirroring frontend src/lib/api/client-ip.ts)."""
        return {"X-Forwarded-For": client_ip}

    def test_asset_class_admits_100_hits_per_minute(self):
        """Spec scenario "Legitimate share viewers are unaffected": an
        asset-heavy shared page (100 asset reads by one IP) must not 429."""
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter)  # default budgets: 3000 asset / 20 viewer
        with TestClient(app, client=self.PEER) as client:
            headers = self._trusted_request(client, "203.0.113.7")
            for _ in range(100):
                r = client.get("/api/v1/share/public/tok/f/assets/img_1.png", headers=headers)
                self.assertEqual(r.status_code, 200)
            # The image-listing route is asset class too.
            for _ in range(20):
                r = client.get("/api/v1/share/public/tok/images", headers=headers)
                self.assertEqual(r.status_code, 200)

    def test_asset_class_429s_at_the_limit_plus_one(self):
        """The asset class enforces exactly its own budget (default 3000) and
        the 429 carries Retry-After."""
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter)
        with TestClient(app, client=self.PEER) as client:
            headers = self._trusted_request(client, "203.0.113.7")
            url = "/api/v1/share/public/tok/f/index.html"
            for _ in range(SHARE_ASSET_LIMIT_PER_WINDOW):
                self.assertEqual(client.get(url, headers=headers).status_code, 200)
            r = client.get(url, headers=headers)
            self.assertEqual(r.status_code, 429)
            self.assertIn("Retry-After", r.headers)

    def test_viewer_class_still_429s_at_hit_21(self):
        """The viewer route keeps the unchanged 20/min strictness; the 429
        must not forward the request upstream."""
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        upstream_hits = []
        app = self._build_app(limiter, hits=upstream_hits)
        with TestClient(app, client=self.PEER) as client:
            headers = self._trusted_request(client, "203.0.113.7")
            for _ in range(SHARE_PUBLIC_LIMIT_PER_WINDOW):
                r = client.get("/api/v1/share/public/tok", headers=headers)
                self.assertEqual(r.status_code, 200)
            r = client.get("/api/v1/share/public/tok", headers=headers)
            self.assertEqual(r.status_code, 429)
            self.assertIn("Retry-After", r.headers)
            self.assertEqual(len(upstream_hits), SHARE_PUBLIC_LIMIT_PER_WINDOW)  # 429 never reached upstream

    def test_client_ips_get_separate_asset_and_viewer_buckets(self):
        """Spec scenario "Viewers are bucketed individually behind the
        frontend": two client IPs arriving as trusted-peer requests with
        different XFF values never share a bucket, in either class."""
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter, share_view_limit=2, share_asset_limit=2)
        with TestClient(app, client=self.PEER) as client:
            ip_a = self._trusted_request(client, "203.0.113.7")
            ip_b = self._trusted_request(client, "198.51.100.9")

            asset_url = "/api/v1/share/public/tok/f/assets/img.png"
            self.assertEqual(client.get(asset_url, headers=ip_a).status_code, 200)
            self.assertEqual(client.get(asset_url, headers=ip_a).status_code, 200)
            self.assertEqual(client.get(asset_url, headers=ip_a).status_code, 429)  # A's asset bucket full
            self.assertEqual(client.get(asset_url, headers=ip_b).status_code, 200)  # B is a fresh bucket

            viewer_url = "/api/v1/share/public/tok"
            self.assertEqual(client.get(viewer_url, headers=ip_a).status_code, 200)
            self.assertEqual(client.get(viewer_url, headers=ip_a).status_code, 200)
            self.assertEqual(client.get(viewer_url, headers=ip_a).status_code, 429)  # A's viewer bucket full
            self.assertEqual(client.get(viewer_url, headers=ip_b).status_code, 200)  # B is a fresh bucket

    def test_share_classes_use_disjoint_redis_namespaces(self):
        """D4: kinds ``ip_auth`` / ``ip_share_view`` / ``ip_share_asset`` are
        distinct key namespaces, so classes can never share a bucket."""
        fakeredis_client = fakeredis.FakeStrictRedis()
        limiter = RedisRateLimiter(client=fakeredis_client)
        app = self._build_app(limiter)
        with TestClient(app, client=self.PEER) as client:
            headers = self._trusted_request(client, "203.0.113.7")
            self.assertEqual(client.get("/api/v1/auth/login", headers=headers).status_code, 200)
            self.assertEqual(client.get("/api/v1/share/public/tok", headers=headers).status_code, 200)
            self.assertEqual(client.get("/api/v1/share/public/tok/f/index.html", headers=headers).status_code, 200)

        keys = {k.decode() if isinstance(k, bytes) else k for k in fakeredis_client.keys("ratelimit:*")}
        self.assertEqual(
            keys,
            {
                "ratelimit:ip_auth:203.0.113.7",
                "ratelimit:ip_share_view:203.0.113.7",
                "ratelimit:ip_share_asset:203.0.113.7",
            },
        )

    def test_exhausting_asset_budget_does_not_affect_auth_admission(self):
        """Spec scenario "Share traffic does not consume the auth budget":
        3000+ asset hits from one IP leave the auth class's own 20/min budget
        fully intact."""
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter)  # defaults: asset 3000, auth 20
        with TestClient(app, client=self.PEER) as client:
            headers = self._trusted_request(client, "203.0.113.7")
            asset_url = "/api/v1/share/public/tok/f/assets/img.png"
            for _ in range(SHARE_ASSET_LIMIT_PER_WINDOW):
                self.assertEqual(client.get(asset_url, headers=headers).status_code, 200)
            self.assertEqual(client.get(asset_url, headers=headers).status_code, 429)  # asset budget exhausted...

            # ...yet the auth class is untouched: the full 20/min budget is
            # still available, and only its own limit denies.
            for _ in range(AUTH_LIMIT_PER_WINDOW):
                r = client.get("/api/v1/auth/login", headers=headers)
                self.assertEqual(r.status_code, 200)
            r = client.get("/api/v1/auth/login", headers=headers)
            self.assertEqual(r.status_code, 429)
            self.assertIn("Retry-After", r.headers)


class TestShareAssetRouteClassification(unittest.TestCase):
    """The asset/viewer split must track the real routers/share.py routes."""

    def test_viewer_route_is_not_asset(self):
        self.assertFalse(is_share_asset_route("/api/v1/share/public/tok"))

    def test_file_route_is_asset(self):
        self.assertTrue(is_share_asset_route("/api/v1/share/public/tok/f/index.html"))
        self.assertTrue(is_share_asset_route("/api/v1/share/public/tok/f/assets/img_1.png"))

    def test_images_route_is_asset(self):
        self.assertTrue(is_share_asset_route("/api/v1/share/public/tok/images"))

    def test_non_public_share_paths_are_not_asset(self):
        self.assertFalse(is_share_asset_route("/api/v1/share/tok"))
        self.assertFalse(is_share_asset_route("/api/v1/share"))

    def test_undefined_subpaths_fall_to_viewer_class(self):
        # Not real routes; must classify to the stricter (viewer) class.
        self.assertFalse(is_share_asset_route("/api/v1/share/public/tok/images/extra"))
        self.assertFalse(is_share_asset_route("/api/v1/share/public/f"))  # token "f"


class TestShareAssetLimitEnv(unittest.TestCase):
    """SHARE_ASSET_LIMIT_PER_WINDOW parsing (default 3000, forgiving fallback)."""

    def test_default_when_unset(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(share_asset_limit_from_env(), SHARE_ASSET_LIMIT_PER_WINDOW)

    def test_env_override(self):
        with mock.patch.dict(os.environ, {"SHARE_ASSET_LIMIT_PER_WINDOW": "500"}):
            self.assertEqual(share_asset_limit_from_env(), 500)

    def test_invalid_values_fall_back_to_default(self):
        for bad in ("abc", "0", "-5", "  ", ""):
            with mock.patch.dict(os.environ, {"SHARE_ASSET_LIMIT_PER_WINDOW": bad}):
                self.assertEqual(share_asset_limit_from_env(), SHARE_ASSET_LIMIT_PER_WINDOW)


class TestArchiveAssetBrowsing(unittest.TestCase):
    """Browsing an archived site: file/asset GETs must not hit the API bucket
    (600/min per user), API routes stay limited, and navigations get HTML 429."""

    def _build_app(self, limiter, **kwargs):
        app = FastAPI()
        app.add_middleware(RateLimitMiddleware, limiter=limiter, trusted_proxies=(), **kwargs)

        @app.middleware("http")
        async def fake_auth(request: Request, call_next):
            if request.headers.get("authorization") == "Bearer tok":
                request.state.user_id = "user-1"
            return await call_next(request)

        @app.get("/api/v1/archive/pages")
        async def pages():
            return {"pages": []}

        @app.get("/api/v1/archive/pages/{page_id}/f/{file_path:path}")
        async def file(page_id: str, file_path: str):
            return {"file": file_path}

        return app

    AUTH: ClassVar[dict[str, str]] = {"Authorization": "Bearer tok"}

    def test_300_archive_asset_gets_not_limited(self):
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter)
        with TestClient(app) as client:
            for i in range(300):
                r = client.get(f"/api/v1/archive/pages/p1/f/assets/a{i}.css", headers=self.AUTH)
                self.assertEqual(r.status_code, 200, i)
            # more than the API bucket (600) and it is still fine
            for i in range(400):
                r = client.get(f"/api/v1/archive/pages/p1/f/assets/b{i}.js", headers=self.AUTH)
                self.assertEqual(r.status_code, 200, i)
            # the API bucket was not consumed by the assets
            self.assertEqual(client.get("/api/v1/archive/pages", headers=self.AUTH).status_code, 200)

    def test_api_routes_still_limited(self):
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter, authenticated_limit=5)
        with TestClient(app) as client:
            for _ in range(5):
                self.assertEqual(client.get("/api/v1/archive/pages", headers=self.AUTH).status_code, 200)
            r = client.get("/api/v1/archive/pages", headers=self.AUTH)
            self.assertEqual(r.status_code, 429)
            self.assertEqual(r.json(), {"detail": "Rate limit exceeded", "api_version": "v1"})
            self.assertIn("Retry-After", r.headers)

    def test_archive_asset_class_has_its_own_limit_and_namespace(self):
        redis_client = fakeredis.FakeStrictRedis()
        limiter = RedisRateLimiter(client=redis_client)
        app = self._build_app(limiter, archive_asset_limit=3)
        with TestClient(app) as client:
            url = "/api/v1/archive/pages/p1/f/index.html"
            for _ in range(3):
                self.assertEqual(client.get(url, headers=self.AUTH).status_code, 200)
            self.assertEqual(client.get(url, headers=self.AUTH).status_code, 429)
        keys = {k.decode() for k in redis_client.keys("ratelimit:*")}
        self.assertEqual(keys, {"ratelimit:user_archive_asset:user-1"})

    def test_429_is_html_for_navigations_and_json_otherwise(self):
        limiter = RedisRateLimiter(client=fakeredis.FakeStrictRedis())
        app = self._build_app(limiter, archive_asset_limit=1)
        with TestClient(app) as client:
            url = "/api/v1/archive/pages/p1/f/page2.html"
            client.get(url, headers=self.AUTH)
            r = client.get(url, headers={**self.AUTH, "Sec-Fetch-Dest": "iframe", "Accept": "text/html"})
            self.assertEqual(r.status_code, 429)
            self.assertTrue(r.headers["content-type"].startswith("text/html"))
            self.assertIn("Retry-After", r.headers)
            self.assertIn("Too many requests", r.text)
            self.assertNotIn("api_version", r.text)
            self.assertIn("sandbox", r.headers["content-security-policy"])
            # sub-resource (script) and plain API callers keep flat JSON
            r = client.get(url, headers={**self.AUTH, "Sec-Fetch-Dest": "script"})
            self.assertEqual(r.status_code, 429)
            self.assertEqual(r.json(), {"detail": "Rate limit exceeded", "api_version": "v1"})
            self.assertIn("Retry-After", r.headers)

    def test_route_classification_and_env(self):
        self.assertTrue(is_archive_asset_route("/api/v1/archive/pages/p1/f/a/b.css"))
        self.assertFalse(is_archive_asset_route("/api/v1/archive/pages"))
        self.assertFalse(is_archive_asset_route("/api/v1/archive/pages/p1"))
        self.assertFalse(is_archive_asset_route("/api/v1/archive/pages/p1/zip"))
        self.assertFalse(is_archive_asset_route("/api/v1/archive/pages/ingest"))
        self.assertEqual(archive_asset_limit_from_env("bad"), ARCHIVE_ASSET_LIMIT_PER_WINDOW)
        self.assertEqual(archive_asset_limit_from_env("9"), 9)
        self.assertGreater(ARCHIVE_ASSET_LIMIT_PER_WINDOW, AUTHENTICATED_LIMIT_PER_WINDOW)
        self.assertGreaterEqual(SHARE_ASSET_LIMIT_PER_WINDOW, 3000)


if __name__ == "__main__":
    unittest.main()


class RateLimitKeyAndAssetShapeTests(unittest.TestCase):
    def test_ipv6_keyed_on_slash_64(self):
        from middleware.rate_limit import rate_limit_ip_key

        a = rate_limit_ip_key("2001:db8:1:2::1")
        b = rate_limit_ip_key("2001:db8:1:2:ffff:ffff:ffff:ffff")
        self.assertEqual(a, b)
        self.assertNotEqual(a, rate_limit_ip_key("2001:db8:1:3::1"))

    def test_ipv4_mapped_normalised(self):
        from middleware.rate_limit import rate_limit_ip_key

        self.assertEqual(rate_limit_ip_key("::ffff:203.0.113.7"), "203.0.113.7")
        self.assertEqual(rate_limit_ip_key("203.0.113.7"), "203.0.113.7")

    def test_asset_route_exact_shape(self):
        p = "/api/v1/share/public/"
        self.assertTrue(is_share_asset_route(p + "tok/f/a/b.png"))
        self.assertFalse(is_share_asset_route(p + "tok/x/f/y"))
        self.assertFalse(is_share_asset_route(p + "tok/other/f"))
