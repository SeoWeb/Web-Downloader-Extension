"""Auth service unit tests — jwt_utils + AuthServicer RPCs."""

import hashlib
import importlib.util
import os
import sys
import time
import unittest
import unittest.mock
from datetime import UTC, datetime

# ---------------------------------------------------------------------------
# Path setup — pre-load shared/db.py as 'db' to avoid name collision with
# the local db.py wrapper in services/auth-service/.
# ---------------------------------------------------------------------------
_shared = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared"))

_spec = importlib.util.spec_from_file_location("db", os.path.join(_shared, "db.py"))
_mod = importlib.util.module_from_spec(_spec)
sys.modules["db"] = _mod
_spec.loader.exec_module(_mod)

sys.path.insert(0, _shared)
sys.path.insert(0, os.path.join(_shared, "proto_generated"))
sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..")))

os.environ.setdefault("JWT_SECRET", "test-secret-key")

# Per-service module names (models/servicer) exist in every service. Import
# this suite's copies ONCE under an alias; tests/conftest.py re-points the
# shared sys.modules names per test for combined multi-suite runs.
_PP_ALIAS = "_ppsvc_auth-service_"
if _PP_ALIAS + "models" not in sys.modules:
    for _name in ("models", "servicer"):
        sys.modules.pop(_name, None)

import auth_pb2
import grpc
import servicer as _servicer_mod
import sqlalchemy
from db import Base, db_session, get_engine
from jwt_utils import (
    ACCESS_TOKEN_EXPIRY,
    REFRESH_TOKEN_EXPIRY,
    issue_access_token,
    issue_refresh_token,
    verify_access_token,
)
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
    """Create an in-memory SQLite database with auth tables."""
    engine = get_engine("sqlite://")
    Base.metadata.create_all(engine)
    return engine


class TestJWTUtils(unittest.TestCase):
    def test_issue_and_verify_access_token(self):
        token, _expires_at = issue_access_token("user-1", "a@b.com", "free", 1)
        payload = verify_access_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["sub"], "user-1")
        self.assertEqual(payload["email"], "a@b.com")
        self.assertEqual(payload["plan"], "free")

    def test_invalid_token_returns_none(self):
        payload = verify_access_token("garbage-token")
        self.assertIsNone(payload)

    def test_expired_token_returns_none(self):
        # Rewind the clock past the full token lifetime so the issued
        # token is genuinely expired regardless of ACCESS_TOKEN_EXPIRY.
        with unittest.mock.patch(
            "jwt_utils.time.time",
            return_value=time.time() - ACCESS_TOKEN_EXPIRY - 7200,
        ):
            token, _ = issue_access_token("user-1", "a@b.com", "free", 1)
        payload = verify_access_token(token)
        self.assertIsNone(payload)

    def test_issue_refresh_token(self):
        raw, token_hash, expires_at = issue_refresh_token()
        self.assertTrue(len(raw) > 30)
        expected = hashlib.sha256(raw.encode()).hexdigest()
        self.assertEqual(token_hash, expected)
        self.assertTrue(expires_at > time.time())

    def test_access_token_ttl_is_one_hour(self):
        # Spec (pagepocket-auth-service): access tokens MUST NOT exceed one
        # hour; exp == iat + 3600 exactly, and refresh stays at 30 days.
        self.assertEqual(ACCESS_TOKEN_EXPIRY, 3600)
        self.assertEqual(REFRESH_TOKEN_EXPIRY, 30 * 24 * 3600)

        token, expires_at = issue_access_token("user-1", "a@b.com", "free", 1)
        payload = verify_access_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["exp"] - payload["iat"], 3600)
        self.assertEqual(expires_at, payload["exp"])

    def test_wrong_secret_returns_none(self):
        token, _ = issue_access_token("user-1", "a@b.com", "free", 1)
        with unittest.mock.patch("jwt_utils.JWT_SECRET", "wrong-secret"):
            payload = verify_access_token(token)
        self.assertIsNone(payload)


# ---------------------------------------------------------------------------
# AuthServicer tests – use in-memory SQLite so ORM queries run for real
# ---------------------------------------------------------------------------


class TestAuthServicer(unittest.TestCase):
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
        self.svc = _servicer_mod.AuthServicer()

    # -- helpers --

    def _register_raw(self, email="alice@example.com", password="secret1234", name="Alice"):
        """Bare Register RPC — which never returns tokens."""
        ctx = _FakeRpcContext()
        req = auth_pb2.RegisterRequest(email=email, password=password, name=name)
        return self.svc.Register(req, ctx), ctx

    def _register(self, email="alice@example.com", password="secret1234", name="Alice"):
        """Register, then sign in (Register itself issues no tokens), and
        return the Login response — a full session for the new user."""
        self._register_raw(email, password, name)
        return self._login(email, password)

    def _login(self, email="alice@example.com", password="secret1234"):
        ctx = _FakeRpcContext()
        req = auth_pb2.LoginRequest(email=email, password=password)
        return self.svc.Login(req, ctx), ctx

    def _verify(self, token):
        ctx = _FakeRpcContext()
        return self.svc.Verify(auth_pb2.VerifyRequest(token=token), ctx), ctx

    # -- Verify returns the CURRENT plan from the users table (2.2) --

    def test_verify_returns_plan_from_users_table(self):
        """A plan change after token issuance must be reflected by Verify —
        the monolith binding flow stores what Verify returns."""
        registered, _ = self._register()
        user_id = registered.user.id
        token, _ = issue_access_token(user_id, "alice@example.com", "free", 1)

        # User upgrades to pro AFTER the token was issued.
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.id == user_id).one()
            user.plan = "pro"

        resp, _ = self._verify(token)
        self.assertTrue(resp.valid)
        self.assertEqual(resp.plan, "pro")

    def test_verify_falls_back_to_token_claims_without_user_row(self):
        token, _ = issue_access_token("ghost-user", "ghost@example.com", "team", 1)
        resp, _ = self._verify(token)
        self.assertTrue(resp.valid)
        self.assertEqual(resp.plan, "team")

    # -- Register --

    def test_register_success(self):
        resp, ctx = self._register_raw()
        self.assertIsNone(ctx.code)
        # Non-enumerable, token-less generic response (fix-register-user-enumeration).
        self.assertEqual(resp.SerializeToString(), b"")
        self.assertFalse(resp.access_token)
        self.assertFalse(resp.refresh_token)
        self.assertEqual(resp.expires_at, 0)

        with db_session(self.engine) as s:
            user = s.query(User).one()
            self.assertEqual(user.email, "alice@example.com")
            self.assertEqual(user.plan, "free")
            self.assertFalse(user.is_verified)
            self.assertEqual(user.token_version, 1)
            self.assertNotEqual(user.password_hash, "secret1234")
            self.assertEqual(s.query(RefreshToken).count(), 0)

    def test_register_duplicate_email_is_indistinguishable(self):
        new_resp, new_ctx = self._register_raw()
        dup_resp, dup_ctx = self._register_raw(password="another-pass1", name="Mallory")
        self.assertIsNone(dup_ctx.code)
        self.assertEqual(dup_ctx.code, new_ctx.code)
        self.assertEqual(dup_ctx.details, new_ctx.details)
        self.assertEqual(dup_resp.SerializeToString(), new_resp.SerializeToString())
        with db_session(self.engine) as s:
            self.assertEqual(s.query(User).count(), 1)
            # The original account is untouched by the duplicate attempt.
            self.assertEqual(s.query(User).one().name, "Alice")

    def test_register_hashes_password_on_every_path(self):
        """Timing parity: new and duplicate registrations each pay exactly one
        bcrypt hash."""
        with unittest.mock.patch.object(
            _servicer_mod.pwd_context, "hash", wraps=_servicer_mod.pwd_context.hash
        ) as hasher:
            self._register_raw()
            self.assertEqual(hasher.call_count, 1)
            self._register_raw()
            self.assertEqual(hasher.call_count, 2)

    def test_register_duplicate_notifies_owner_off_thread(self):
        self._register_raw()
        with unittest.mock.patch.object(_servicer_mod, "_queue_throttled_mail") as queue:
            self._register_raw()
            queue.assert_called_once()
            kind, email, subject, body = queue.call_args.args
        self.assertEqual((kind, email), ("dupreg", "alice@example.com"))
        self.assertEqual(subject, "PagePocket registration attempt for your email")
        self.assertIn("remains safe", body)
        self.assertNotIn("http://", body)

    def test_register_new_email_sends_no_notification(self):
        with unittest.mock.patch.object(_servicer_mod, "_queue_throttled_mail") as queue:
            self._register_raw()
            queue.assert_not_called()

    def test_register_response_identical_when_notification_fails(self):
        self._register_raw()
        baseline, base_ctx = self._register_raw()
        with unittest.mock.patch.object(
            _servicer_mod, "_queue_throttled_mail", side_effect=RuntimeError("smtp down")
        ):
            resp, ctx = self._register_raw()
        self.assertEqual(resp.SerializeToString(), baseline.SerializeToString())
        self.assertEqual((ctx.code, ctx.details), (base_ctx.code, base_ctx.details))

    def test_register_concurrent_insert_maps_to_generic_response(self):
        """Two Registers for one email race past the existence pre-check; the
        loser's INSERT hits the unique index (IntegrityError). It must get the
        exact generic response, never an unhandled 500."""
        new_resp, _ = self._register_raw()

        real_select = _servicer_mod.select

        def _blind_precheck(*args, **kwargs):
            stmt = real_select(*args, **kwargs)
            if args and args[0] is User:
                return stmt.where(sqlalchemy.false())  # pre-check sees nothing
            return stmt

        with (
            unittest.mock.patch.object(_servicer_mod, "select", _blind_precheck),
            unittest.mock.patch.object(_servicer_mod, "_queue_throttled_mail") as queue,
        ):
            resp, ctx = self._register_raw()
        self.assertIsNone(ctx.code)
        self.assertEqual(resp.SerializeToString(), new_resp.SerializeToString())
        queue.assert_called_once()  # the loser is a duplicate: owner is notified
        with db_session(self.engine) as s:
            self.assertEqual(s.query(User).count(), 1)

    def test_register_invalid_email(self):
        _resp, ctx = self._register_raw(email="not-an-email")
        self.assertEqual(ctx.code, grpc.StatusCode.INVALID_ARGUMENT)

    def test_register_short_password(self):
        _resp, ctx = self._register_raw(password="abc")
        self.assertEqual(ctx.code, grpc.StatusCode.INVALID_ARGUMENT)

    def test_register_empty_name(self):
        _resp, ctx = self._register_raw(name="")
        self.assertEqual(ctx.code, grpc.StatusCode.INVALID_ARGUMENT)

    # -- Login --

    def test_login_success(self):
        self._register_raw()
        resp, ctx = self._login()
        self.assertIsNone(ctx.code)
        self.assertTrue(resp.access_token)
        self.assertTrue(resp.refresh_token)
        self.assertEqual(resp.user.email, "alice@example.com")

    def test_login_wrong_email_same_error(self):
        _resp, ctx = self._login(email="nobody@example.com", password="secret1234")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, "invalid credentials")

    def test_login_unknown_email_runs_exactly_one_dummy_verify(self):
        with unittest.mock.patch.object(
            _servicer_mod.pwd_context, "verify", wraps=_servicer_mod.pwd_context.verify
        ) as verify:
            _resp, ctx = self._login(email="nobody@example.com", password="secret1234")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, "invalid credentials")
        verify.assert_called_once()
        self.assertEqual(verify.call_args.args[1], _servicer_mod._DUMMY_HASH)

    def test_login_null_password_hash_runs_exactly_one_dummy_verify(self):
        self._register_raw()
        with db_session(self.engine) as s:
            s.query(User).one().password_hash = None
        with unittest.mock.patch.object(
            _servicer_mod.pwd_context, "verify", wraps=_servicer_mod.pwd_context.verify
        ) as verify:
            _resp, ctx = self._login()
        self.assertEqual((ctx.code, ctx.details), (grpc.StatusCode.UNAUTHENTICATED, "invalid credentials"))
        verify.assert_called_once()
        self.assertEqual(verify.call_args.args[1], _servicer_mod._DUMMY_HASH)

    def test_login_wrong_password_runs_exactly_one_real_verify(self):
        self._register_raw()
        with unittest.mock.patch.object(
            _servicer_mod.pwd_context, "verify", wraps=_servicer_mod.pwd_context.verify
        ) as verify:
            _resp, ctx = self._login(password="wrong-password")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        verify.assert_called_once()
        self.assertNotEqual(verify.call_args.args[1], _servicer_mod._DUMMY_HASH)

    def test_login_wrong_password_same_error(self):
        self._register_raw()
        _resp, ctx = self._login(password="wrong-password")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, "invalid credentials")

    def test_login_error_messages_identical(self):
        _, ctx_bad_email = self._login(email="no@no.com")
        self._register_raw()
        _, ctx_bad_pw = self._login(password="wrong")
        self.assertEqual(ctx_bad_email.code, ctx_bad_pw.code)
        self.assertEqual(ctx_bad_email.details, ctx_bad_pw.details)

    # -- Verify --

    def test_verify_valid_token(self):
        reg_resp, _ = self._register()
        ctx = _FakeRpcContext()
        req = auth_pb2.VerifyRequest(token=reg_resp.access_token)
        resp = self.svc.Verify(req, ctx)
        self.assertTrue(resp.valid)
        self.assertEqual(resp.user_id, reg_resp.user.id)
        self.assertEqual(resp.email, "alice@example.com")

    def test_verify_invalid_token(self):
        ctx = _FakeRpcContext()
        req = auth_pb2.VerifyRequest(token="garbage")
        resp = self.svc.Verify(req, ctx)
        self.assertFalse(resp.valid)

    # -- Refresh --

    def test_refresh_success(self):
        reg_resp, _ = self._register()
        ctx = _FakeRpcContext()
        req = auth_pb2.RefreshRequest(refresh_token=reg_resp.refresh_token)
        resp = self.svc.Refresh(req, ctx)
        self.assertIsNone(ctx.code)
        self.assertTrue(resp.access_token)
        self.assertNotEqual(resp.refresh_token, reg_resp.refresh_token)

        with db_session(self.engine) as s:
            old_hash = hashlib.sha256(reg_resp.refresh_token.encode()).hexdigest()
            old_rt = s.query(RefreshToken).filter_by(token_hash=old_hash).one_or_none()
            self.assertIsNotNone(old_rt)
            self.assertIsNotNone(old_rt.revoked_at)
            self.assertEqual(s.query(RefreshToken).count(), 2)  # old (revoked) + new

    def test_refresh_rotation_invalidates_old_token(self):
        reg_resp, _ = self._register()
        ctx = _FakeRpcContext()
        self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token=reg_resp.refresh_token), ctx)

        ctx2 = _FakeRpcContext()
        self.svc.Refresh(
            auth_pb2.RefreshRequest(refresh_token=reg_resp.refresh_token), ctx2
        )
        self.assertEqual(ctx2.code, grpc.StatusCode.UNAUTHENTICATED)

    def test_refresh_reuse_detection_revokes_all(self):
        reg_resp, _ = self._register()
        ctx = _FakeRpcContext()
        self.svc.Refresh(
            auth_pb2.RefreshRequest(refresh_token=reg_resp.refresh_token), ctx
        )
        self.assertIsNone(ctx.code)

        # Replay the old (consumed) token.
        ctx2 = _FakeRpcContext()
        self.svc.Refresh(
            auth_pb2.RefreshRequest(refresh_token=reg_resp.refresh_token), ctx2
        )
        self.assertEqual(ctx2.code, grpc.StatusCode.UNAUTHENTICATED)

        with db_session(self.engine) as s:
            for t in s.query(RefreshToken).all():
                self.assertIsNotNone(t.revoked_at)

    def test_refresh_unknown_token(self):
        ctx = _FakeRpcContext()
        self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token="nonexistent-token"), ctx)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)

    def test_refresh_for_deleted_user_is_unauthenticated(self):
        reg_resp, _ = self._register()
        with db_session(self.engine) as s:
            s.query(User).delete()
        ctx = _FakeRpcContext()
        resp = self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token=reg_resp.refresh_token), ctx)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertFalse(resp.access_token)
        with db_session(self.engine) as s:
            self.assertEqual(s.query(RefreshToken).count(), 1)  # no new token minted
            self.assertIsNotNone(s.query(RefreshToken).one().revoked_at)

    # -- Logout --

    def test_logout_deletes_all_tokens(self):
        reg_resp, _ = self._register()
        self._login()  # second refresh token

        with db_session(self.engine) as s:
            self.assertEqual(s.query(RefreshToken).count(), 2)

        ctx = _FakeRpcContext()
        req = auth_pb2.LogoutRequest(user_id=reg_resp.user.id)
        resp = self.svc.Logout(req, ctx)
        self.assertTrue(resp.success)

        with db_session(self.engine) as s:
            self.assertEqual(s.query(RefreshToken).count(), 0)

    # -- token_version / `ver` claim (server-side-session-revocation) --

    def _stored_version(self, user_id):
        with db_session(self.engine) as s:
            return s.query(User).filter(User.id == user_id).one().token_version

    def _get_version(self, user_id):
        ctx = _FakeRpcContext()
        resp = self.svc.GetTokenVersion(auth_pb2.GetTokenVersionRequest(user_id=user_id), ctx)
        return resp, ctx

    def test_login_and_refresh_embed_current_ver(self):
        login_resp, _ = self._register()
        self.assertEqual(verify_access_token(login_resp.access_token)["ver"], 1)
        with db_session(self.engine) as s:
            s.query(User).one().token_version = 7
        ctx = _FakeRpcContext()
        refreshed = self.svc.Refresh(
            auth_pb2.RefreshRequest(refresh_token=login_resp.refresh_token), ctx
        )
        self.assertIsNone(ctx.code)
        self.assertEqual(verify_access_token(refreshed.access_token)["ver"], 7)
        again, _ = self._login()
        self.assertEqual(verify_access_token(again.access_token)["ver"], 7)

    def test_verify_rejects_stale_ver_but_accepts_current_and_legacy(self):
        reg, _ = self._register()
        uid = reg.user.id
        self.assertTrue(self._verify(reg.access_token)[0].valid)
        with db_session(self.engine) as s:
            s.query(User).one().token_version = 2
        self.assertFalse(self._verify(reg.access_token)[0].valid)
        fresh, _ = issue_access_token(uid, "alice@example.com", "free", 2)
        self.assertTrue(self._verify(fresh)[0].valid)

    def test_logout_bumps_token_version(self):
        reg, _ = self._register()
        before = self._stored_version(reg.user.id)
        self.svc.Logout(auth_pb2.LogoutRequest(user_id=reg.user.id), _FakeRpcContext())
        self.assertEqual(self._stored_version(reg.user.id), before + 1)
        self.assertEqual(self._get_version(reg.user.id)[0].version, before + 1)

    def test_logout_resolves_user_from_refresh_token(self):
        reg, _ = self._register()
        self._login()  # another session
        ctx = _FakeRpcContext()
        resp = self.svc.Logout(auth_pb2.LogoutRequest(refresh_token=reg.refresh_token), ctx)
        self.assertIsNone(ctx.code)
        self.assertTrue(resp.success)
        with db_session(self.engine) as s:
            self.assertEqual(s.query(RefreshToken).count(), 0)
        self.assertEqual(self._stored_version(reg.user.id), 2)

    def test_logout_with_nothing_to_revoke_changes_no_state(self):
        reg, _ = self._register()
        for request in (
            auth_pb2.LogoutRequest(),
            auth_pb2.LogoutRequest(refresh_token="not-a-real-token"),
        ):
            ctx = _FakeRpcContext()
            resp = self.svc.Logout(request, ctx)
            self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
            self.assertFalse(resp.success)
        self.assertEqual(self._stored_version(reg.user.id), 1)
        with db_session(self.engine) as s:
            self.assertEqual(s.query(RefreshToken).count(), 1)

    def test_logout_ignores_expired_or_revoked_refresh_token(self):
        reg, _ = self._register()
        with db_session(self.engine) as s:
            s.query(RefreshToken).update({"revoked_at": datetime.now(UTC)})
        ctx = _FakeRpcContext()
        self.svc.Logout(auth_pb2.LogoutRequest(refresh_token=reg.refresh_token), ctx)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._stored_version(reg.user.id), 1)

    def test_get_token_version_unknown_user_not_found(self):
        _resp, ctx = self._get_version("ghost")
        self.assertEqual(ctx.code, grpc.StatusCode.NOT_FOUND)

    # -- ChangePassword --

    def _change_password(self, user_id, current="secret1234", new="brand-new-pass1"):
        ctx = _FakeRpcContext()
        req = auth_pb2.ChangePasswordRequest(
            user_id=user_id, current_password=current, new_password=new
        )
        return self.svc.ChangePassword(req, ctx), ctx

    def test_change_password_rotates_everything_but_keeps_current_device(self):
        reg, _ = self._register()
        other, _ = self._login()  # another device
        resp, ctx = self._change_password(reg.user.id)
        self.assertIsNone(ctx.code)
        self.assertTrue(resp.access_token)
        self.assertEqual(verify_access_token(resp.access_token)["ver"], 2)
        # Old password dead, new works.
        _r, bad_ctx = self._login(password="secret1234")
        self.assertEqual(bad_ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        _r, ok_ctx = self._login(password="brand-new-pass1")
        self.assertIsNone(ok_ctx.code)
        # Other device's access token is stale; refresh tokens revoked/deleted.
        self.assertFalse(self._verify(other.access_token)[0].valid)
        rctx = _FakeRpcContext()
        self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token=other.refresh_token), rctx)
        self.assertEqual(rctx.code, grpc.StatusCode.UNAUTHENTICATED)
        # The returned pair keeps working.
        self.assertTrue(self._verify(resp.access_token)[0].valid)
        rctx2 = _FakeRpcContext()
        self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token=resp.refresh_token), rctx2)
        self.assertIsNone(rctx2.code)

    def test_change_password_wrong_current_is_unauthenticated_without_changes(self):
        reg, _ = self._register()
        _resp, ctx = self._change_password(reg.user.id, current="nope-nope-1")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._stored_version(reg.user.id), 1)
        self.assertIsNone(self._login()[1].code)

    def test_change_password_weak_new_password(self):
        reg, _ = self._register()
        _resp, ctx = self._change_password(reg.user.id, new="short")
        self.assertEqual(ctx.code, grpc.StatusCode.INVALID_ARGUMENT)
        self.assertEqual(self._stored_version(reg.user.id), 1)

    def test_change_password_google_only_account_is_failed_precondition(self):
        reg, _ = self._register()
        with db_session(self.engine) as s:
            s.query(User).one().password_hash = None
        _resp, ctx = self._change_password(reg.user.id)
        self.assertEqual(ctx.code, grpc.StatusCode.FAILED_PRECONDITION)

    def test_change_password_unknown_user_is_unauthenticated(self):
        _resp, ctx = self._change_password("ghost-user")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)

    # -- last_login_at (admin-dashboard D1) --

    def _last_login_at(self, email="alice@example.com"):
        """Plain value read INSIDE the session — ORM instances go stale
        (expired + detached) once db_session closes."""
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.email == email).one_or_none()
            return None if user is None else user.last_login_at

    def test_new_user_has_null_last_login_at(self):
        """NULL = never logged in: Register creates the account but is not a
        sign-in."""
        self._register_raw()
        self.assertIsNone(self._last_login_at())

    def test_login_stamps_last_login_at(self):
        self._register_raw()
        self.assertIsNone(self._last_login_at())
        _resp, ctx = self._login()
        self.assertIsNone(ctx.code)
        stamped = self._last_login_at()
        self.assertIsNotNone(stamped)

    def test_second_login_overwrites_last_login_at(self):
        self._register_raw()
        self._login()
        first = self._last_login_at()
        _resp, ctx = self._login()
        self.assertIsNone(ctx.code)
        second = self._last_login_at()
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertGreaterEqual(second, first)

    def test_refresh_does_not_stamp_last_login_at(self):
        """Token rotation is not a login — Refresh must leave the stamp
        untouched (admin-dashboard D1)."""
        reg, _ = self._register()  # Login stamped it once
        before = self._last_login_at()
        self.assertIsNotNone(before)
        ctx = _FakeRpcContext()
        self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token=reg.refresh_token), ctx)
        self.assertIsNone(ctx.code)
        self.assertEqual(self._last_login_at(), before)

    def test_change_password_does_not_stamp_last_login_at(self):
        """ChangePassword returns a fresh pair but is NOT a login — no
        last_login_at update (admin-dashboard D1)."""
        reg, _ = self._register()
        before = self._last_login_at()
        self.assertIsNotNone(before)
        _resp, ctx = self._change_password(reg.user.id)
        self.assertIsNone(ctx.code)
        self.assertEqual(self._last_login_at(), before)

    def test_failed_login_does_not_stamp_last_login_at(self):
        self._register_raw()
        _resp, ctx = self._login(password="wrong-password")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertIsNone(self._last_login_at())

    # -- created_via sign-up origin (admin-dashboard) --

    def _created_via(self, email="alice@example.com"):
        """Plain value read INSIDE the session — ORM instances go stale
        (expired + detached) once db_session closes."""
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.email == email).one_or_none()
            return None if user is None else user.created_via

    def test_register_stamps_created_via_password(self):
        """The password form is an account origin: Register stamps it."""
        self._register_raw()
        self.assertEqual(self._created_via(), "password")

    def test_login_does_not_overwrite_created_via(self):
        """Sign-ins are not sign-ups: Login must leave the origin stamp."""
        self._register_raw()
        _resp, ctx = self._login()
        self.assertIsNone(ctx.code)
        self.assertEqual(self._created_via(), "password")


class TestConcurrentRefresh(unittest.TestCase):
    """Rotation must be atomic: two simultaneous presentations of the SAME
    refresh token yield exactly one success; the loser trips reuse detection
    (which revokes every token for the user, including the winner's)."""

    def setUp(self):
        import tempfile

        import sqlalchemy as sa

        self._tmpdir = tempfile.TemporaryDirectory()
        self.engine = sa.create_engine(
            f"sqlite:///{self._tmpdir.name}/auth.db", connect_args={"timeout": 15}
        )
        Base.metadata.create_all(self.engine)
        orig_db_session = _servicer_mod.db_session
        engine = self.engine
        self._patchers = [
            unittest.mock.patch.object(_servicer_mod, "get_engine", return_value=engine),
            unittest.mock.patch.object(
                _servicer_mod, "db_session", lambda e=None: orig_db_session(e or engine)
            ),
        ]
        for p in self._patchers:
            p.start()
        self.svc = _servicer_mod.AuthServicer()

    def tearDown(self):
        for p in self._patchers:
            p.stop()
        self.engine.dispose()
        self._tmpdir.cleanup()

    def test_concurrent_reuse_yields_exactly_one_success(self):
        import threading

        from sqlalchemy import event

        self.svc.Register(
            auth_pb2.RegisterRequest(email="race@example.com", password="secret1234", name="R"),
            _FakeRpcContext(),
        )
        reg = self.svc.Login(
            auth_pb2.LoginRequest(email="race@example.com", password="secret1234"),
            _FakeRpcContext(),
        )
        # Force the worst interleaving: both requests have READ the token as
        # unrevoked before either one writes its revocation.
        barrier = threading.Barrier(2, timeout=10)
        waited = set()

        @event.listens_for(self.engine, "before_cursor_execute")
        def _sync(conn, cursor, statement, params, context, executemany):
            tid = threading.get_ident()
            if statement.lstrip().upper().startswith("UPDATE REFRESH_TOKENS") and tid not in waited:
                waited.add(tid)
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass

        results = []

        def _go():
            ctx = _FakeRpcContext()
            resp = self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token=reg.refresh_token), ctx)
            results.append((ctx.code, resp.access_token))

        threads = [threading.Thread(target=_go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        event.remove(self.engine, "before_cursor_execute", _sync)

        self.assertEqual(len(results), 2)
        successes = [r for r in results if r[0] is None and r[1]]
        failures = [r for r in results if r[0] == grpc.StatusCode.UNAUTHENTICATED]
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(len(failures), 1, results)
        # Reuse detection fired: every token for the user is revoked.
        with db_session(self.engine) as s:
            self.assertTrue(all(t.revoked_at is not None for t in s.query(RefreshToken).all()))


if __name__ == "__main__":
    unittest.main()
