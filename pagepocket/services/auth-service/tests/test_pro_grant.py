"""Free-Pro-month gift link tests (pro-gift-links).

RedeemProGrant (UNAUTHENTICATED RPC): a single-use, user-bound, expiring
token activates 30 days of Pro for the link's user — no sign-in, no token
pair issued. Clones test_google_only_auth.py's engine-patching skeleton (no
Google mocks needed here — the raw token IS the credential).

Also covers the lazy Pro-window fallback (_downgrade_expired_pro) on its
two hook points: Verify (live plan re-read) and _auth_response_for (every
token-issuing RPC: Login here).
"""

import hashlib
import importlib.util
import os
import secrets
import sys
import unittest
import unittest.mock
from datetime import UTC, datetime, timedelta

# ---------------------------------------------------------------------------
# Path setup — identical to test_google_only_auth.py: pre-load shared/db.py
# as 'db' (only if another suite has not already loaded it) and put shared/,
# the generated stubs, and this service's dir on sys.path.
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
import grpc
import servicer as _servicer_mod
from db import Base, db_session, get_engine
from jwt_utils import issue_access_token
from models import ProGrantToken, RefreshToken, User

sys.modules[_PP_ALIAS + "models"] = sys.modules["models"]
sys.modules[_PP_ALIAS + "servicer"] = sys.modules["servicer"]

# The one constant refusal detail (must stay byte-stable — the gateway
# mirrors it verbatim on the 400 body).
PRO_GRANT_DEAD_DETAIL = "pro grant link is invalid or expired"

_PRO_GRANT_DAYS = 30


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


def _naive(dt):
    """Normalize to naive UTC the way the MySQL DATETIME round-trip does."""
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


class _ServicerFixture:
    """Shared engine patching for the RPC suites."""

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
            s.query(ProGrantToken).delete()
            s.query(RefreshToken).delete()
            s.query(User).delete()
        self.svc = _servicer_mod.AuthServicer()

    # -- helpers --

    def _seed_user(self, email="giftee@example.com", plan="free", plan_expires_at=None):
        with db_session(self.engine) as s:
            user = User(
                email=email,
                password_hash=None,
                name="Giftee",
                plan=plan,
                plan_expires_at=plan_expires_at,
                is_verified=True,
            )
            s.add(user)
            s.flush()
            user_id = user.id
        return user_id

    def _seed_token(self, user_id, *, raw=None, expires_at=None, used=False):
        """Insert a grant row for `user_id`; return the RAW token."""
        raw = raw or secrets.token_urlsafe(32)
        with db_session(self.engine) as s:
            s.add(
                ProGrantToken(
                    user_id=user_id,
                    token_hash=hashlib.sha256(raw.encode()).hexdigest(),
                    expires_at=expires_at or _naive(datetime.now(UTC)) + timedelta(days=30),
                    used_at=_naive(datetime.now(UTC)) if used else None,
                    created_at=_naive(datetime.now(UTC)),
                )
            )
        return raw

    def _redeem(self, raw):
        ctx = _FakeRpcContext()
        resp = self.svc.RedeemProGrant(auth_pb2.RedeemProGrantRequest(token=raw), ctx)
        return resp, ctx

    def _get_user(self, user_id):
        with db_session(self.engine) as s:
            u = s.get(User, user_id)
            return u.plan, u.plan_expires_at

    def _token_row(self, raw):
        token_hash = hashlib.sha256(raw.encode()).hexdigest()
        with db_session(self.engine) as s:
            row = (
                s.query(ProGrantToken).filter(ProGrantToken.token_hash == token_hash).one_or_none()
            )
            return None if row is None else (row.used_at, row.expires_at)


class TestProGrantRedemption(_ServicerFixture, unittest.TestCase):
    """RedeemProGrant: the gift-link contract."""

    def test_success_activates_thirty_days_of_pro(self):
        uid = self._seed_user()
        raw = self._seed_token(uid)
        before = datetime.now(UTC)

        resp, ctx = self._redeem(raw)

        self.assertIsNone(ctx.code)  # no gRPC error
        self.assertEqual(resp.user_id, uid)
        self.assertEqual(resp.user_email, "giftee@example.com")
        self.assertEqual(resp.plan, "pro")
        # RFC3339 UTC timestamp ~ now + 30 days.
        expires = datetime.fromisoformat(resp.plan_expires_at)
        self.assertEqual(expires.tzinfo.utcoffset(expires), timedelta(0))
        window = _naive(expires) - _naive(before)
        self.assertGreaterEqual(window, timedelta(days=_PRO_GRANT_DAYS, seconds=-5))
        self.assertLessEqual(window, timedelta(days=_PRO_GRANT_DAYS, seconds=5))

        plan, plan_expires_at = self._get_user(uid)
        self.assertEqual(plan, "pro")
        self.assertIsNotNone(plan_expires_at)
        self.assertLessEqual(abs((_naive(plan_expires_at) - _naive(expires)).total_seconds()), 1)
        # The link is consumed exactly once.
        used_at, _exp = self._token_row(raw)
        self.assertIsNotNone(used_at)

    def test_unknown_token_fails_with_constant_detail(self):
        uid = self._seed_user()
        self._seed_token(uid)
        raw = secrets.token_urlsafe(32)  # no row for this hash

        resp, ctx = self._redeem(raw)

        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, PRO_GRANT_DEAD_DETAIL)
        self.assertEqual(resp, auth_pb2.RedeemProGrantResponse())
        # Nobody was touched.
        self.assertEqual(self._get_user(uid), ("free", None))

    def test_empty_token_fails_with_constant_detail(self):
        self._seed_user()
        resp, ctx = self._redeem("")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, PRO_GRANT_DEAD_DETAIL)
        self.assertEqual(resp, auth_pb2.RedeemProGrantResponse())

    def test_already_used_token_fails_without_re_granting(self):
        uid = self._seed_user()
        raw = self._seed_token(uid)
        first, _ = self._redeem(raw)
        self.assertEqual(first.plan, "pro")

        # Consume the grant manually down to 'free' again, then replay.
        with db_session(self.engine) as s:
            u = s.get(User, uid)
            u.plan = "free"
            u.plan_expires_at = None

        resp, ctx = self._redeem(raw)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, PRO_GRANT_DEAD_DETAIL)
        self.assertEqual(resp, auth_pb2.RedeemProGrantResponse())
        self.assertEqual(self._get_user(uid), ("free", None))

    def test_expired_token_fails_and_stays_unconsumed(self):
        uid = self._seed_user()
        raw = self._seed_token(
            uid, expires_at=_naive(datetime.now(UTC)) - timedelta(minutes=1)
        )

        resp, ctx = self._redeem(raw)

        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, PRO_GRANT_DEAD_DETAIL)
        self.assertEqual(resp, auth_pb2.RedeemProGrantResponse())
        self.assertEqual(self._get_user(uid), ("free", None))
        # The claim UPDATE rolled back: the row is still unclaimed — a
        # rollback never burns the link.
        used_at, _exp = self._token_row(raw)
        self.assertIsNone(used_at)

    def test_redemption_is_user_bound_isolated(self):
        """A link flips ONLY its own user — never another account."""
        uid_a = self._seed_user(email="a@example.com")
        uid_b = self._seed_user(email="b@example.com")
        raw = self._seed_token(uid_a)

        resp, ctx = self._redeem(raw)

        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user_id, uid_a)
        self.assertEqual(self._get_user(uid_a)[0], "pro")
        self.assertEqual(self._get_user(uid_b), ("free", None))

    def test_token_for_deleted_user_fails_and_stays_unconsumed(self):
        uid = self._seed_user()
        raw = self._seed_token(uid)
        with db_session(self.engine) as s:
            s.delete(s.get(User, uid))

        _resp, ctx = self._redeem(raw)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, PRO_GRANT_DEAD_DETAIL)
        used_at, _exp = self._token_row(raw)
        self.assertIsNone(used_at)

    def test_success_does_not_issue_tokens_or_revoke_sessions(self):
        """Redemption is not a credential event: no refresh row, no bump."""
        uid = self._seed_user()
        raw = self._seed_token(uid)

        self._redeem(raw)

        with db_session(self.engine) as s:
            self.assertEqual(s.query(RefreshToken).filter(RefreshToken.user_id == uid).count(), 0)
            self.assertEqual(s.get(User, uid).token_version, 1)


class TestLazyProDowngrade(_ServicerFixture, unittest.TestCase):
    """_downgrade_expired_pro via its two hook points (Verify + Login)."""

    def _seed_pro(self, expires_at):
        return self._seed_user(plan="pro", plan_expires_at=expires_at)

    def _verify(self, uid, email):
        token, _exp = issue_access_token(uid, email, "pro", 1)
        return self.svc.Verify(auth_pb2.VerifyRequest(token=token), _FakeRpcContext())

    def test_verify_downgrades_expired_pro_and_persists(self):
        uid = self._seed_pro(_naive(datetime.now(UTC)) - timedelta(minutes=1))

        resp = self._verify(uid, "giftee@example.com")

        self.assertTrue(resp.valid)
        self.assertEqual(resp.plan, "free")
        plan, plan_expires_at = self._get_user(uid)
        self.assertEqual(plan, "free")
        self.assertIsNone(plan_expires_at)

    def test_verify_keeps_unexpired_pro_untouched(self):
        uid = self._seed_pro(_naive(datetime.now(UTC)) + timedelta(days=3))

        resp = self._verify(uid, "giftee@example.com")

        self.assertTrue(resp.valid)
        self.assertEqual(resp.plan, "pro")
        plan, plan_expires_at = self._get_user(uid)
        self.assertEqual(plan, "pro")
        self.assertIsNotNone(plan_expires_at)

    def test_verify_keeps_pro_without_expiry_untouched(self):
        """Legacy/indefinite 'pro' rows (plan_expires_at NULL) never downgrade."""
        uid = self._seed_pro(None)

        resp = self._verify(uid, "giftee@example.com")

        self.assertTrue(resp.valid)
        self.assertEqual(resp.plan, "pro")
        self.assertEqual(self._get_user(uid), ("pro", None))

    def test_login_mints_free_plan_after_expiry(self):
        """_auth_response_for hook: the fresh token pair must never carry a
        stale 'pro' — Login downgrades first, then issues."""
        uid = self._seed_pro(_naive(datetime.now(UTC)) - timedelta(days=1))
        with db_session(self.engine) as s:
            user = s.get(User, uid)
            user.password_hash = _servicer_mod.pwd_context.hash(
                _servicer_mod._bcrypt_truncate("secret1234")
            )

        ctx = _FakeRpcContext()
        resp = self.svc.Login(
            auth_pb2.LoginRequest(email="giftee@example.com", password="secret1234"), ctx
        )

        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.plan, "free")
        plan, plan_expires_at = self._get_user(uid)
        self.assertEqual(plan, "free")
        self.assertIsNone(plan_expires_at)

    def test_login_keeps_unexpired_pro_in_the_token(self):
        uid = self._seed_pro(_naive(datetime.now(UTC)) + timedelta(days=10))
        with db_session(self.engine) as s:
            user = s.get(User, uid)
            user.password_hash = _servicer_mod.pwd_context.hash(
                _servicer_mod._bcrypt_truncate("secret1234")
            )

        ctx = _FakeRpcContext()
        resp = self.svc.Login(
            auth_pb2.LoginRequest(email="giftee@example.com", password="secret1234"), ctx
        )

        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.plan, "pro")
        self.assertEqual(self._get_user(uid)[0], "pro")


if __name__ == "__main__":
    unittest.main()
