"""server-side-session-revocation + fix-register-user-enumeration gateway tests."""

import importlib.util
import os
import sys
import unittest
from unittest import mock

import auth_pb2
import grpc
from fastapi.testclient import TestClient
from jwt_utils import issue_access_token
from token_version import TokenVersionCache, version_cache


class _RpcError(grpc.RpcError):
    def __init__(self, code, details="x"):
        self._c, self._d = code, details

    def code(self):
        return self._c

    def details(self):
        return self._d


def _load_main():
    path = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "main.py"))
    spec = importlib.util.spec_from_file_location("api_gateway_main_revocation", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["api_gateway_main_revocation"] = module
    spec.loader.exec_module(module)
    return module


def _token(ver=1, user="u1"):
    return issue_access_token(user, f"{user}@example.com", "free", ver)[0]


class TestTokenVersionCache(unittest.TestCase):
    def test_caches_within_ttl_and_refetches_after(self):
        now = [0.0]
        calls = []
        cache = TokenVersionCache(lambda u: calls.append(u) or 3, ttl=30, clock=lambda: now[0])
        self.assertEqual(cache.current_version("u"), 3)
        self.assertEqual(cache.current_version("u"), 3)
        self.assertEqual(len(calls), 1)
        now[0] = 31
        cache.current_version("u")
        self.assertEqual(len(calls), 2)

    def test_version_bump_visible_within_ttl_bound(self):
        now = [0.0]
        value = [1]
        cache = TokenVersionCache(lambda u: value[0], ttl=30, clock=lambda: now[0])
        self.assertEqual(cache.current_version("u"), 1)
        value[0] = 2
        self.assertEqual(cache.current_version("u"), 1)  # still cached
        now[0] = 30.5
        self.assertEqual(cache.current_version("u"), 2)  # visible after the TTL
        value[0] = 3
        cache.invalidate("u")
        self.assertEqual(cache.current_version("u"), 3)

    def test_lru_cap(self):
        cache = TokenVersionCache(lambda u: 1, max_entries=2)
        for u in ("a", "b", "c"):
            cache.current_version(u)
        self.assertEqual(len(cache._entries), 2)
        self.assertNotIn("a", cache._entries)

    def test_failure_without_cache_fails_open_with_signal(self):
        def boom(_):
            raise _RpcError(grpc.StatusCode.UNAVAILABLE)

        cache = TokenVersionCache(boom)
        with self.assertLogs("token_version", level="ERROR") as captured:
            self.assertIsNone(cache.current_version("u"))
        self.assertIn("security-signal", captured.output[0])

    def test_failure_with_stale_cache_keeps_enforcing_last_version(self):
        now = [0.0]
        state = {"fail": False}

        def fetch(_):
            if state["fail"]:
                raise RuntimeError("down")
            return 5

        cache = TokenVersionCache(fetch, ttl=30, clock=lambda: now[0])
        cache.current_version("u")
        state["fail"] = True
        now[0] = 100
        self.assertEqual(cache.current_version("u"), 5)

    def test_unknown_user_rejects_every_token(self):
        def nf(_):
            raise _RpcError(grpc.StatusCode.NOT_FOUND)

        self.assertEqual(TokenVersionCache(nf).current_version("ghost"), 0)


class _Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = _load_main()

    def setUp(self):
        self.versions = {}
        p = mock.patch.object(version_cache, "_fetcher", lambda uid: self.versions.get(uid, 1))
        p.start()
        self.addCleanup(p.stop)
        version_cache.clear()
        self.addCleanup(version_cache.clear)
        self.stub = mock.MagicMock()
        import routers.auth as auth_routes

        sp = mock.patch.object(auth_routes, "auth_stub", return_value=self.stub)
        sp.start()
        self.addCleanup(sp.stop)
        self.client = TestClient(self.main.app)
        self.addCleanup(self.client.close)

    def _h(self, token):
        return {"Authorization": f"Bearer {token}"}


class TestMiddlewareVersionCheck(_Base):
    def test_current_ver_passes(self):
        # /auth/password is authenticated; a 400 (missing body field) proves
        # the middleware let the request through.
        r = self.client.post("/api/v1/auth/password", headers=self._h(_token(1)), json={})
        self.assertEqual(r.status_code, 400)

    def test_stale_ver_is_401(self):
        self.versions["u1"] = 2
        r = self.client.get("/api/v1/archive/pages", headers=self._h(_token(1)))
        self.assertEqual(r.status_code, 401)

    def test_ver_less_token_is_401(self):
        import time

        import jwt
        import jwt_utils

        now = int(time.time())
        legacy = jwt.encode(
            {"sub": "u1", "email": "e", "plan": "free", "iat": now, "exp": now + 600},
            jwt_utils.JWT_SECRET,
            algorithm="HS256",
        )
        r = self.client.get("/api/v1/archive/pages", headers=self._h(legacy))
        self.assertEqual(r.status_code, 401)

    def test_lookup_failure_fails_open(self):
        def boom(_):
            raise RuntimeError("auth-service down")

        with mock.patch.object(version_cache, "_fetcher", boom):
            version_cache.clear()
            r = self.client.post("/api/v1/auth/password", headers=self._h(_token(1)), json={})
        self.assertEqual(r.status_code, 400)  # reached the handler


class TestSessionRoute(_Base):
    def test_valid_current_token_authenticated(self):
        r = self.client.get("/api/v1/auth/session", headers=self._h(_token(1)))
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["authenticated"])
        self.assertEqual(body["user"]["id"], "u1")

    def test_never_401_for_bad_states(self):
        self.versions["u1"] = 9
        for headers in ({}, self._h("garbage"), self._h(_token(1))):
            r = self.client.get("/api/v1/auth/session", headers=headers)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"authenticated": False})


class TestPasswordRoute(_Base):
    def test_success_returns_fresh_pair(self):
        self.stub.ChangePassword.return_value = auth_pb2.AuthResponse(
            access_token="a", refresh_token="r", expires_at=5
        )
        r = self.client.post(
            "/api/v1/auth/password",
            headers=self._h(_token(1)),
            json={"current_password": "old-pass-1", "new_password": "new-pass-12"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"access_token": "a", "refresh_token": "r", "expires_at": 5})
        sent = self.stub.ChangePassword.call_args.args[0]
        self.assertEqual((sent.user_id, sent.current_password), ("u1", "old-pass-1"))

    def test_wrong_current_password_is_400_never_401(self):
        self.stub.ChangePassword.side_effect = _RpcError(grpc.StatusCode.UNAUTHENTICATED, "invalid credentials")
        r = self.client.post(
            "/api/v1/auth/password",
            headers=self._h(_token(1)),
            json={"current_password": "x", "new_password": "new-pass-12"},
        )
        self.assertEqual(r.status_code, 400)

    def test_weak_password_is_400_and_google_only_is_409(self):
        self.stub.ChangePassword.side_effect = _RpcError(grpc.StatusCode.INVALID_ARGUMENT, "too short")
        body = {"current_password": "x", "new_password": "short"}
        self.assertEqual(
            self.client.post("/api/v1/auth/password", headers=self._h(_token(1)), json=body).status_code, 400
        )
        self.stub.ChangePassword.side_effect = _RpcError(grpc.StatusCode.FAILED_PRECONDITION, "no password")
        self.assertEqual(
            self.client.post("/api/v1/auth/password", headers=self._h(_token(1)), json=body).status_code, 409
        )

    def test_requires_authentication(self):
        r = self.client.post("/api/v1/auth/password", json={"current_password": "x", "new_password": "y"})
        self.assertEqual(r.status_code, 401)


class TestRegisterRoute(_Base):
    def test_new_and_duplicate_responses_identical_and_token_free(self):
        self.stub.Register.return_value = auth_pb2.AuthResponse()
        body = {"email": "a@b.co", "password": "secret-123", "name": "A"}
        first = self.client.post("/api/v1/auth/register", json=body)
        second = self.client.post("/api/v1/auth/register", json=body)
        self.assertEqual(first.status_code, 202)
        self.assertEqual((second.status_code, second.json()), (first.status_code, first.json()))
        self.assertEqual(list(first.json()), ["message"])

    def test_validation_errors_still_surface(self):
        self.stub.Register.side_effect = _RpcError(grpc.StatusCode.INVALID_ARGUMENT, "Invalid email")
        r = self.client.post("/api/v1/auth/register", json={"email": "x", "password": "p", "name": "n"})
        self.assertEqual(r.status_code, 400)


class TestGoogleRouteFlag(_Base):
    def test_password_login_removed_flag_passes_through(self):
        self.stub.GoogleAuth.return_value = auth_pb2.AuthResponse(
            access_token="a", refresh_token="r", expires_at=1, password_login_removed=True
        )
        r = self.client.post(
            "/api/v1/auth/google", json={"code": "c", "code_verifier": "v", "redirect_uri": "u"}
        )
        self.assertTrue(r.json()["password_login_removed"])


if __name__ == "__main__":
    unittest.main()
