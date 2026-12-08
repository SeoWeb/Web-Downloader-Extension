"""LoginThrottleMiddleware: per-IP login class + per-account failure backoff."""

import hashlib
import unittest

import fakeredis
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from middleware.login_throttle import (
    LOGIN_FAIL_THRESHOLD,
    LoginThrottleMiddleware,
    login_account_key,
)
from middleware.rate_limit import RateLimitMiddleware, RedisRateLimiter
from starlette.responses import JSONResponse


class _DownRedis:
    def pipeline(self, *a, **k):
        raise ConnectionError("down")

    def __getattr__(self, name):
        raise ConnectionError("down")


def _build(limiter, **kw):
    app = FastAPI()
    app.add_middleware(LoginThrottleMiddleware, limiter=limiter, **kw)
    state = {"calls": 0, "status": 401, "bodies": []}

    @app.post("/api/v1/auth/login")
    async def login(request: Request):
        state["calls"] += 1
        try:
            state["bodies"].append(await request.json())
        except ValueError:
            state["bodies"].append(None)
        return JSONResponse(status_code=state["status"], content={"x": 1})

    @app.post("/api/v1/auth/register")
    async def register():
        return {"ok": True}

    return app, state


class TestLoginThrottle(unittest.TestCase):
    def setUp(self):
        self.redis = fakeredis.FakeStrictRedis(decode_responses=True)
        self.limiter = RedisRateLimiter(client=self.redis)
        self.app, self.state = _build(self.limiter)
        self.client = TestClient(self.app)

    def _login(self, email="Victim@Example.com", **kw):
        return self.client.post("/api/v1/auth/login", json={"email": email, "password": "pw"}, **kw)

    def test_per_ip_limit_is_ten_per_minute_in_own_namespace(self):
        self.state["status"] = 200
        codes = [self._login(email=f"u{i}@example.com").status_code for i in range(11)]
        self.assertEqual(codes[:10], [200] * 10)
        self.assertEqual(codes[10], 429)
        self.assertIsNotNone(self._login(email="z@example.com").headers.get("retry-after"))
        self.assertTrue(self.redis.keys("ratelimit:login_ip:*"))
        self.assertFalse(self.redis.keys("ratelimit:ip_auth:*"))  # generic bucket untouched here

    def test_other_routes_are_not_throttled(self):
        for _ in range(15):
            self.assertEqual(self.client.post("/api/v1/auth/register").status_code, 200)

    def test_five_failures_lock_the_account_without_forwarding(self):
        for _ in range(LOGIN_FAIL_THRESHOLD):
            self.assertEqual(self._login().status_code, 401)
        calls = self.state["calls"]
        blocked = self._login(email="  victim@example.com ")  # normalized to the same account
        self.assertEqual(blocked.status_code, 429)
        retry = int(blocked.headers["retry-after"])
        self.assertTrue(0 < retry <= 300)
        self.assertEqual(self.state["calls"], calls)  # not forwarded

    def test_blocked_attempts_do_not_increment(self):
        for _ in range(LOGIN_FAIL_THRESHOLD):
            self._login()
        key = login_account_key("victim@example.com")
        before = int(self.redis.get(key))
        for _ in range(3):
            self.assertEqual(self._login().status_code, 429)
        self.assertEqual(int(self.redis.get(key)), before)
        self.assertLessEqual(self.redis.ttl(key), 900)

    def test_success_resets_the_counter(self):
        for _ in range(3):
            self._login()
        self.state["status"] = 200
        self.assertEqual(self._login().status_code, 200)
        self.assertIsNone(self.redis.get(login_account_key("victim@example.com")))

    def test_other_statuses_do_not_count(self):
        self.state["status"] = 400
        for _ in range(8):
            self._login()
        self.assertIsNone(self.redis.get(login_account_key("victim@example.com")))

    def test_key_contains_only_a_hash_of_the_email(self):
        self._login()
        keys = self.redis.keys("ratelimit:loginacct:*")
        self.assertEqual(len(keys), 1)
        self.assertNotIn("victim", keys[0].lower())
        digest = hashlib.sha256(b"victim@example.com").hexdigest()[:24]
        self.assertEqual(keys[0], f"ratelimit:loginacct:{digest}")

    def test_body_still_reaches_the_handler(self):
        self.state["status"] = 200
        self._login(email="a@example.com")
        self.assertEqual(self.state["bodies"][0], {"email": "a@example.com", "password": "pw"})

    def test_oversized_or_garbage_bodies_skip_account_check_but_forward(self):
        r = self.client.post("/api/v1/auth/login", content=b"x" * 5000, headers={"content-type": "application/json"})
        self.assertNotEqual(r.status_code, 429)
        self.assertFalse(self.redis.keys("ratelimit:loginacct:*"))

    def test_redis_down_fails_open(self):
        app, state = _build(RedisRateLimiter(client=_DownRedis()))
        client = TestClient(app)
        for _ in range(LOGIN_FAIL_THRESHOLD + 3):
            r = client.post("/api/v1/auth/login", json={"email": "v@example.com", "password": "x"})
            self.assertEqual(r.status_code, 401)
        self.assertEqual(state["calls"], LOGIN_FAIL_THRESHOLD + 3)

    def test_works_inside_the_full_limiter_stack(self):
        app = FastAPI()
        app.add_middleware(LoginThrottleMiddleware, limiter=self.limiter)
        app.add_middleware(RateLimitMiddleware, limiter=self.limiter)

        @app.post("/api/v1/auth/login")
        async def login(request: Request):
            return {"email": (await request.json())["email"]}

        r = TestClient(app).post("/api/v1/auth/login", json={"email": "a@example.com", "password": "x"})
        self.assertEqual((r.status_code, r.json()), (200, {"email": "a@example.com"}))


if __name__ == "__main__":
    unittest.main()
