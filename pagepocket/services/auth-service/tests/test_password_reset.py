"""Password-reset RPC unit tests (ForgotPassword / ResetPassword).

Covers the forgot-password flow end to end: anti-enumeration (known and
unknown emails get the byte-identical generic response), single-use tokens
(SHA-256 in Redis, 30-minute TTL), the dedicated 10-minute per-address
throttle, fail-closed behaviour when Redis is unavailable, the shared
password policy, and the ChangePassword session-revocation contract.

Redis is fakeredis (same as test_mailer.py); outbound email is asserted via
the `_queue_reset_email` boundary, exactly like test_auth.py asserts on
`_queue_throttled_mail` — no threads are spawned and no SMTP is touched.
"""

import importlib.util
import os
import sys
import unittest
import unittest.mock

# ---------------------------------------------------------------------------
# Path setup — identical to test_auth.py: pre-load shared/db.py as 'db' (only
# if another suite has not already loaded it) and put shared/, the generated
# stubs, and this service's dir on sys.path.
# ---------------------------------------------------------------------------
_shared = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared"))

if "db" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("db", os.path.join(_shared, "db.py"))
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["db"] = _mod
    _spec.loader.exec_module(_mod)

sys.path.insert(0, _shared)
sys.path.insert(0, os.path.join(_shared, "proto_generated"))
sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..")))

os.environ.setdefault("JWT_SECRET", "test-secret-key")

# Per-service module aliases (see tests/conftest.py): register this suite's
# copies of the shared names exactly like test_auth.py does.
_PP_ALIAS = "_ppsvc_auth-service_"
if _PP_ALIAS + "models" not in sys.modules:
    for _name in ("models", "servicer"):
        sys.modules.pop(_name, None)

import auth_pb2
import fakeredis
import grpc
import servicer as _servicer_mod
from db import Base, db_session, get_engine
from models import RefreshToken, User

sys.modules[_PP_ALIAS + "models"] = sys.modules["models"]
sys.modules[_PP_ALIAS + "servicer"] = sys.modules["servicer"]


class _FakeRpcContext:
    """Minimal gRPC context stub that records set_code / set_details calls."""

    def __init__(self):
        self.code = None
        self.details = None

    def set_code(self, code):
        self.code = code

    def set_details(self, details):
        self.details = details


def _init_db():
    engine = get_engine("sqlite://")
    Base.metadata.create_all(engine)
    return engine


def _user_id_of(engine, email):
    with db_session(engine) as s:
        return s.query(User).filter(User.email == email).one().id


class _PasswordResetTestCase(unittest.TestCase):
    """Shared fixtures: in-memory SQLite + fakeredis + email capture."""

    @classmethod
    def setUpClass(cls):
        cls.engine = _init_db()

        cls._engine_patcher = unittest.mock.patch.object(
            _servicer_mod, "get_engine", return_value=cls.engine
        )
        cls._engine_patcher.start()

        orig_db_session = _servicer_mod.db_session

        def _bound_session(engine_arg=None):
            return orig_db_session(engine_arg or cls.engine)

        cls._session_patcher = unittest.mock.patch.object(
            _servicer_mod, "db_session", _bound_session
        )
        cls._session_patcher.start()

    @classmethod
    def tearDownClass(cls):
        cls._engine_patcher.stop()
        cls._session_patcher.stop()

    def setUp(self):
        with db_session(self.engine) as s:
            s.query(RefreshToken).delete()
            s.query(User).delete()
        self.fake = fakeredis.FakeRedis(decode_responses=True)
        self._redis_patcher = unittest.mock.patch.object(
            _servicer_mod, "_get_redis", return_value=self.fake
        )
        self._redis_patcher.start()
        self.addCleanup(self._redis_patcher.stop)
        self.svc = _servicer_mod.AuthServicer()

    # -- helpers --

    def _register(self, email="alice@example.com", password="secret1234", name="Alice"):
        ctx = _FakeRpcContext()
        req = auth_pb2.RegisterRequest(email=email, password=password, name=name)
        return self.svc.Register(req, ctx), ctx

    def _forgot(self, email="alice@example.com"):
        ctx = _FakeRpcContext()
        req = auth_pb2.ForgotPasswordRequest(email=email)
        return self.svc.ForgotPassword(req, ctx), ctx

    def _reset(self, token, new_password="fresh-secret-1"):
        ctx = _FakeRpcContext()
        req = auth_pb2.ResetPasswordRequest(token=token, new_password=new_password)
        return self.svc.ResetPassword(req, ctx), ctx

    def _login(self, email="alice@example.com", password="secret1234"):
        ctx = _FakeRpcContext()
        req = auth_pb2.LoginRequest(email=email, password=password)
        return self.svc.Login(req, ctx), ctx

    def _forgot_and_capture_token(self, email="alice@example.com"):
        """ForgotPassword with the queue boundary mocked; return (response, token)."""
        with unittest.mock.patch.object(_servicer_mod, "_queue_reset_email") as queue:
            resp, ctx = self._forgot(email)
        token = queue.call_args.args[1] if queue.call_args else None
        return resp, ctx, token


class TestForgotPassword(_PasswordResetTestCase):
    def test_known_and_unknown_email_get_identical_response(self):
        self._register()
        known, known_ctx = self._forgot("alice@example.com")
        unknown, unknown_ctx = self._forgot("nobody@example.com")
        self.assertIsNone(known_ctx.code)
        self.assertIsNone(unknown_ctx.code)
        self.assertEqual(known.SerializeToString(), unknown.SerializeToString())

    def test_email_queued_only_for_known_user(self):
        self._register()
        with unittest.mock.patch.object(_servicer_mod, "_queue_reset_email") as queue:
            self._forgot("alice@example.com")
            self._forgot("nobody@example.com")
        queue.assert_called_once()  # only the known address
        queued_email, _token = queue.call_args.args
        self.assertEqual(queued_email, "alice@example.com")

    def test_email_body_carries_single_use_link(self):
        self._register()
        with (
            unittest.mock.patch.object(_servicer_mod, "send_best_effort") as send,
            unittest.mock.patch.object(
                _servicer_mod, "_pwreset_store_token", return_value=True
            ),
        ):
            thread = _servicer_mod._queue_reset_email("alice@example.com", "tok123")
            thread.join(timeout=5)
        self.assertTrue(send.called)
        to, subject, body = send.call_args.args
        self.assertEqual(to, "alice@example.com")
        self.assertEqual(subject, _servicer_mod._RESET_SUBJECT)
        self.assertIn(
            f"{_servicer_mod.app_base_url()}/reset-password?token=tok123", body
        )
        self.assertIn("30 minutes", body)

    def test_throttle_suppresses_second_mail_but_response_stays_generic(self):
        self._register()
        with unittest.mock.patch.object(_servicer_mod, "_queue_reset_email") as queue:
            first, first_ctx = self._forgot("alice@example.com")
            second, second_ctx = self._forgot("alice@example.com")
        queue.assert_called_once()  # 10-minute per-address throttle
        # Responses identical anyway (throttling must not leak anything).
        self.assertEqual(first.SerializeToString(), second.SerializeToString())
        self.assertIsNone(first_ctx.code)
        self.assertIsNone(second_ctx.code)

    def test_throttle_is_per_address_and_keys_hold_no_pii(self):
        self._register(email="bob@example.com")
        with unittest.mock.patch.object(_servicer_mod, "_queue_reset_email"):
            self._forgot("alice@example.com")
            self._forgot("ALICE@example.com ")  # same mailbox, different form
            self._forgot("bob@example.com")  # different mailbox goes through
        keys = self.fake.keys("pwreset:throttle:*")
        self.assertEqual(len(keys), 2)
        self.assertTrue(all("alice" not in k and "example" not in k for k in keys))
        self.assertTrue(all(0 < self.fake.ttl(k) <= _servicer_mod._PWRESET_THROTTLE_SECONDS for k in keys))

    def test_redis_down_fails_closed_without_mail(self):
        self._register()
        with (
            unittest.mock.patch.object(
                _servicer_mod, "_get_redis", side_effect=ConnectionError("down")
            ),
            unittest.mock.patch.object(_servicer_mod, "_queue_reset_email") as queue,
        ):
            resp, ctx = self._forgot("alice@example.com")
        queue.assert_not_called()
        # Response is indistinguishable from the happy path.
        generic = _servicer_mod.AuthServicer._generic_forgot_response()
        self.assertEqual(resp.SerializeToString(), generic.SerializeToString())
        self.assertIsNone(ctx.code)

    def test_redis_unset_fails_closed_without_mail(self):
        self._register()
        with (
            unittest.mock.patch.object(_servicer_mod, "_get_redis", return_value=None),
            unittest.mock.patch.object(_servicer_mod, "_queue_reset_email") as queue,
        ):
            resp, _ctx = self._forgot("alice@example.com")
        queue.assert_not_called()
        self.assertTrue(resp.accepted)

    def test_invalid_email_rejected(self):
        _resp, ctx = self._forgot("not-an-email")
        self.assertEqual(ctx.code, grpc.StatusCode.INVALID_ARGUMENT)

    def test_token_stored_hashed_with_ttl(self):
        self._register()
        _resp, _ctx, token = self._forgot_and_capture_token()
        self.assertTrue(token)
        hashed_keys = self.fake.keys("pwreset:*")
        hashed_keys = [k for k in hashed_keys if ":throttle:" not in k]
        self.assertEqual(hashed_keys, [f"pwreset:{_servicer_mod._pwreset_token_hash(token)}"])
        self.assertNotIn(token, hashed_keys[0])  # only the hash is stored
        self.assertEqual(self.fake.get(hashed_keys[0]), _user_id_of(self.engine, "alice@example.com"))
        self.assertLessEqual(self.fake.ttl(hashed_keys[0]), _servicer_mod._PWRESET_TOKEN_TTL_SECONDS)


class TestResetPassword(_PasswordResetTestCase):
    def test_happy_path_updates_password(self):
        self._register()
        _resp, _ctx, token = self._forgot_and_capture_token()
        resp, ctx = self._reset(token, "brand-new-pass")
        self.assertTrue(resp.success)
        self.assertIsNone(ctx.code)
        # New password signs in; the old one is dead.
        new_login, new_ctx = self._login(password="brand-new-pass")
        self.assertIsNone(new_ctx.code)
        self.assertTrue(new_login.access_token)
        _old, old_ctx = self._login(password="secret1234")
        self.assertEqual(old_ctx.code, grpc.StatusCode.UNAUTHENTICATED)

    def test_token_is_single_use(self):
        self._register()
        _resp, _ctx, token = self._forgot_and_capture_token()
        first, _first_ctx = self._reset(token, "brand-new-pass")
        self.assertTrue(first.success)
        replay, replay_ctx = self._reset(token, "another-pass-1")
        self.assertEqual(replay_ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(replay_ctx.details, _servicer_mod._RESET_FAIL_DETAIL)
        self.assertFalse(replay.success)
        # The replay did not change the password again.
        _login, login_ctx = self._login(password="brand-new-pass")
        self.assertIsNone(login_ctx.code)

    def test_unknown_token_rejected_with_generic_detail(self):
        _resp, ctx = self._reset("never-issued-token")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, _servicer_mod._RESET_FAIL_DETAIL)

    def test_expired_token_rejected_like_any_dead_token(self):
        self._register()
        _resp, _ctx, token = self._forgot_and_capture_token()
        # Simulate the 30-minute TTL elapsing: the key is gone from Redis.
        self.fake.delete(f"pwreset:{_servicer_mod._pwreset_token_hash(token)}")
        _resp, ctx = self._reset(token, "brand-new-pass")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, _servicer_mod._RESET_FAIL_DETAIL)

    def test_weak_password_rejected_without_consuming_token(self):
        self._register()
        _resp, _ctx, token = self._forgot_and_capture_token()
        _resp, ctx = self._reset(token, "short")
        self.assertEqual(ctx.code, grpc.StatusCode.INVALID_ARGUMENT)
        self.assertEqual(ctx.details, "Password must be at least 8 characters")
        # The token was validated first and is still usable.
        resp, retry_ctx = self._reset(token, "brand-new-pass")
        self.assertIsNone(retry_ctx.code)
        self.assertTrue(resp.success)

    def test_empty_token_behaves_like_dead_token(self):
        self._register()
        _resp, ctx = self._reset("", "brand-new-pass")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, _servicer_mod._RESET_FAIL_DETAIL)

    def test_reset_sets_password_for_google_only_account(self):
        """Google-only accounts (password_hash NULL) are reset like any
        other: the token holder proved control of the email."""
        self._register()
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.email == "alice@example.com").one()
            user.password_hash = None
        _resp, _ctx, token = self._forgot_and_capture_token()
        resp, ctx = self._reset(token, "brand-new-pass")
        self.assertTrue(resp.success)
        self.assertIsNone(ctx.code)
        _login, login_ctx = self._login(password="brand-new-pass")
        self.assertIsNone(login_ctx.code)

    def test_reset_revokes_every_session(self):
        """The ChangePassword session-revocation contract: refresh tokens
        deleted, token_version bumped (outstanding access tokens die)."""
        self._register()
        login, _ = self._login()
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.email == "alice@example.com").one()
            old_version = user.token_version or 1
            self.assertEqual(
                s.query(RefreshToken).filter(RefreshToken.user_id == user.id).count(), 1
            )
        _resp, _ctx, token = self._forgot_and_capture_token()
        _resp, _ctx = self._reset(token, "brand-new-pass")
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.email == "alice@example.com").one()
            self.assertEqual(user.token_version, old_version + 1)
            self.assertEqual(
                s.query(RefreshToken).filter(RefreshToken.user_id == user.id).count(), 0
            )
        # The pre-reset access token no longer verifies: the Verify RPC
        # rejects a token stamped with an older token_version.
        verify_ctx = _FakeRpcContext()
        verified = self.svc.Verify(
            auth_pb2.VerifyRequest(token=login.access_token), verify_ctx
        )
        self.assertFalse(verified.valid)

    def test_token_for_deleted_user_is_dead(self):
        self._register()
        _resp, _ctx, token = self._forgot_and_capture_token()
        with db_session(self.engine) as s:
            s.query(User).filter(User.email == "alice@example.com").delete()
        _resp, ctx = self._reset(token, "brand-new-pass")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, _servicer_mod._RESET_FAIL_DETAIL)
        # The token was consumed even though the reset failed.
        _resp, ctx = self._reset(token, "brand-new-pass")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)


if __name__ == "__main__":
    unittest.main()
