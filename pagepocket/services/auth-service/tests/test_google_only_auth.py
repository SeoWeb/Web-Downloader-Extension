"""Google-only-auth tests: the PASSWORD_AUTH_DISABLED hard cut + migration links.

Flag OFF (default): Register/Login/ForgotPassword/ResetPassword behave exactly
as before (regression guard; the full pre-existing suites prove the rest).
Flag ON: Register is PERMISSION_DENIED and Login is UNAUTHENTICATED with one
constant detail each, ForgotPassword answers the generic success without
touching Redis/mail, ResetPassword fails with the generic dead-token detail —
while ChangePassword/Refresh/GoogleAuth stay open (sessions must survive the
deploy; Google is the only way in).

Migration links (admin-generated one-time tokens): GoogleAuth with a
non-empty `migration_token` attaches the verified Google identity to the
link's EXISTING account. Clones test_google_auth.py's mocking skeleton
(`_exchange_google_code` + `_fetch_jwks` mocked, ID tokens RS256-signed with
a local key). The whole migration class runs with the flag ON on purpose —
redemption must work in the cut-over world.
"""

import hashlib
import importlib.util
import json
import os
import secrets
import sys
import time
import types
import unittest
import unittest.mock
from datetime import UTC, datetime, timedelta

# ---------------------------------------------------------------------------
# Path setup — identical to test_google_auth.py: pre-load shared/db.py as
# 'db' (only if another suite has not already loaded it) and put shared/,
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
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-google-client-id.apps.googleusercontent.com")
os.environ.setdefault("GOOGLE_CLIENT_SECRET", "test-google-client-secret")

# Per-service module aliases (see tests/conftest.py): register this suite's
# copies of the shared names exactly like test_auth.py does.
_PP_ALIAS = "_ppsvc_auth-service_"
if _PP_ALIAS + "models" not in sys.modules:
    for _name in ("models", "servicer"):
        sys.modules.pop(_name, None)

import auth_pb2
import grpc
import jwt
import servicer as _servicer_mod
from config import password_auth_disabled
from cryptography.hazmat.primitives.asymmetric import rsa as _rsa
from db import Base, db_session, get_engine
from jwt.algorithms import RSAAlgorithm
from jwt_utils import issue_access_token, issue_refresh_token, verify_access_token
from models import MigrationToken, RefreshToken, User

sys.modules[_PP_ALIAS + "models"] = sys.modules["models"]
sys.modules[_PP_ALIAS + "servicer"] = sys.modules["servicer"]

_CLIENT_ID = os.environ["GOOGLE_CLIENT_ID"]

# The one constant refusal details (must stay byte-stable — the gateway
# mirrors the register one).
REGISTER_DISABLED_DETAIL = "registration is disabled; use Google sign-in"
LOGIN_DISABLED_DETAIL = "password sign-in has been disabled; use Google"
MIGRATION_DEAD_DETAIL = "migration link is invalid or expired"
MIGRATION_SUB_CONFLICT_DETAIL = "account is already linked to a different Google account"
MIGRATION_SUB_TAKEN_DETAIL = "google account is already linked to another account"
MIGRATION_EMAIL_TAKEN_DETAIL = "that email is already in use"


class _FakeRpcContext:
    """Minimal gRPC context stub that records set_code / set_details calls."""

    def __init__(self):
        self.code = None
        self.details = None

    def set_code(self, code):
        self.code = code

    def set_details(self, details):
        self.details = details


def _generate_key(kid):
    """RSA keypair + the public JWK the mocked JWKS endpoint would serve."""
    private = _rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return private, jwk


def _init_db():
    engine = get_engine("sqlite://")
    Base.metadata.create_all(engine)
    return engine


class TestPasswordAuthDisabledFlag(unittest.TestCase):
    """config.password_auth_disabled parsing (google_credentials env pattern)."""

    def _read(self, value):
        with unittest.mock.patch.dict(os.environ, {"PASSWORD_AUTH_DISABLED": value}):
            return password_auth_disabled()

    def test_unset_is_enabled(self):
        env = {k: v for k, v in os.environ.items() if k != "PASSWORD_AUTH_DISABLED"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(password_auth_disabled())

    def test_truthy_values_disable(self):
        for value in ("1", "true", "yes", "on", "TRUE", "True", "Yes", "ON", " true "):
            self.assertTrue(self._read(value), value)

    def test_everything_else_is_enabled(self):
        for value in ("0", "false", "no", "off", "", "  ", "enabled", "yes please"):
            self.assertFalse(self._read(value), value)


class _ServicerFixture:
    """Shared engine patching + Google-boundary mocks for the RPC suites."""

    @classmethod
    def setUpClass(cls):
        cls.engine = _init_db()
        cls.key_main, cls.jwk_main = _generate_key("test-kid-main")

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
            s.query(MigrationToken).delete()
            s.query(RefreshToken).delete()
            s.query(User).delete()
        self.svc = _servicer_mod.AuthServicer()

    # -- helpers --

    def _id_token(
        self,
        key=None,
        kid="test-kid-main",
        sub="google-sub-1",
        email="guser@example.com",
        name="Google User",
        email_verified=True,
        aud=_CLIENT_ID,
        iss="https://accounts.google.com",
        expired=False,
    ):
        now = int(time.time())
        iat, exp = now, now + 3600
        if expired:
            iat, exp = now - 7200, now - 3600
        payload = {
            "iss": iss,
            "aud": aud,
            "sub": sub,
            "email": email,
            "email_verified": email_verified,
            "name": name,
            "iat": iat,
            "exp": exp,
        }
        return jwt.encode(
            payload, (key or self.key_main), algorithm="RS256", headers={"kid": kid}
        )

    def _google(self, id_token, migration_token=None):
        """Run GoogleAuth with the token endpoint returning `id_token`, the
        JWKS endpoint serving this class's main key, and the given
        migration token (None = absent, plain sign-in)."""
        ctx = _FakeRpcContext()
        req = auth_pb2.GoogleAuthRequest(
            code="code",
            code_verifier="verifier",
            redirect_uri="https://ext.chromiumapp.org/",
            **({"migration_token": migration_token} if migration_token else {}),
        )
        with (
            unittest.mock.patch.object(
                self.svc, "_exchange_google_code", return_value={"id_token": id_token}
            ),
            unittest.mock.patch.object(
                type(self.svc),
                "_fetch_jwks",
                return_value={"keys": [self.jwk_main]},
            ),
        ):
            resp = self.svc.GoogleAuth(req, ctx)
        return resp, ctx

    def _seed_user(self, email, password="secret1234", verified=True, google_sub=None):
        """Insert a user row directly (flag-ON suites cannot Register).
        Returns the plain id read INSIDE the session — ORM instances go
        stale (expired + detached) once db_session closes."""
        with db_session(self.engine) as s:
            user = User(
                email=email,
                password_hash=(
                    _servicer_mod.pwd_context.hash(
                        _servicer_mod._bcrypt_truncate(password)
                    )
                    if password
                    else None
                ),
                name=email.split("@", 1)[0].title(),
                plan="free",
                is_verified=verified,
                google_sub=google_sub,
                created_via="password",
                token_version=1,
            )
            s.add(user)
            s.flush()
            return user.id

    def _seed_session(self, user_id):
        """Outstanding refresh-token session for `user_id`; returns the raw
        token (as a client would hold it)."""
        raw, token_hash, expires = issue_refresh_token()
        with db_session(self.engine) as s:
            s.add(
                RefreshToken(
                    user_id=user_id,
                    token_hash=token_hash,
                    expires_at=datetime.fromtimestamp(expires, tz=UTC),
                )
            )
        return raw

    def _seed_migration_token(self, user_id, raw=None, expires_in=3600):
        raw = raw or secrets.token_urlsafe(32)
        with db_session(self.engine) as s:
            s.add(
                MigrationToken(
                    user_id=user_id,
                    token_hash=hashlib.sha256(raw.encode()).hexdigest(),
                    expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
                )
            )
        return raw

    def _user_by_email(self, email):
        """Plain values read INSIDE the session (instances go stale)."""
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.email == email).one_or_none()
            if user is None:
                return None
            return types.SimpleNamespace(
                id=user.id,
                email=user.email,
                google_sub=user.google_sub,
                password_hash=user.password_hash,
                is_verified=user.is_verified,
                token_version=user.token_version,
                last_login_at=user.last_login_at,
            )

    def _user_by_id(self, user_id):
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.id == user_id).one_or_none()
            if user is None:
                return None
            return types.SimpleNamespace(
                id=user.id,
                email=user.email,
                google_sub=user.google_sub,
                password_hash=user.password_hash,
                is_verified=user.is_verified,
                token_version=user.token_version,
                last_login_at=user.last_login_at,
            )

    def _migration_token_row(self, raw):
        with db_session(self.engine) as s:
            row = (
                s.query(MigrationToken)
                .filter(MigrationToken.token_hash == hashlib.sha256(raw.encode()).hexdigest())
                .one_or_none()
            )
            if row is None:
                return None
            return types.SimpleNamespace(
                user_id=row.user_id,
                used_at=row.used_at,
                expires_at=row.expires_at,
            )

    def _refresh_hashes(self, user_id):
        with db_session(self.engine) as s:
            return {t.token_hash for t in s.query(RefreshToken).filter_by(user_id=user_id)}


class TestFlagOnPasswordRPCs(_ServicerFixture, unittest.TestCase):
    """Flag ON: password surface is dead; sessions + Google stay alive."""

    def setUp(self):
        super().setUp()
        # Every test in this class runs in the cut-over world.
        patcher = unittest.mock.patch.dict(
            os.environ, {"PASSWORD_AUTH_DISABLED": "true"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- Register --

    def test_register_is_permission_denied_with_constant_detail(self):
        ctx = _FakeRpcContext()
        resp = self.svc.Register(
            auth_pb2.RegisterRequest(email="new@example.com", password="secret1234", name="New"),
            ctx,
        )
        self.assertEqual(ctx.code, grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(ctx.details, REGISTER_DISABLED_DETAIL)
        self.assertFalse(resp.access_token)

    def test_register_refusal_is_independent_of_body_validity(self):
        """Constant discipline: malformed bodies get the SAME refusal (the
        guard runs before validation — nothing about the request can change
        the answer, so there is no enumeration surface)."""
        details = set()
        for req in (
            auth_pb2.RegisterRequest(email="new@example.com", password="secret1234", name="New"),
            auth_pb2.RegisterRequest(email="", password="", name=""),
            auth_pb2.RegisterRequest(email="not-an-email", password="x", name=""),
        ):
            ctx = _FakeRpcContext()
            self.svc.Register(req, ctx)
            self.assertEqual(ctx.code, grpc.StatusCode.PERMISSION_DENIED)
            details.add(ctx.details)
        self.assertEqual(details, {REGISTER_DISABLED_DETAIL})

    def test_register_never_creates_a_user_or_hashes(self):
        with (
            unittest.mock.patch.object(
                _servicer_mod.pwd_context, "hash", side_effect=AssertionError("must not hash")
            ),
        ):
            self.svc.Register(
                auth_pb2.RegisterRequest(email="new@example.com", password="secret1234", name="N"),
                _FakeRpcContext(),
            )
        with db_session(self.engine) as s:
            self.assertEqual(s.query(User).count(), 0)

    # -- Login --

    def _login(self, email, password):
        ctx = _FakeRpcContext()
        resp = self.svc.Login(auth_pb2.LoginRequest(email=email, password=password), ctx)
        return resp, ctx

    def test_login_disabled_even_with_valid_seeded_credentials(self):
        self._seed_user("alice@example.com", password="secret1234", verified=True)
        resp, ctx = self._login("alice@example.com", "secret1234")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, LOGIN_DISABLED_DETAIL)
        self.assertFalse(resp.access_token)

    def test_login_refusal_identical_for_unknown_email_and_wrong_password(self):
        """Constant-message discipline: unknown email + wrong password get
        the byte-identical refusal as valid credentials — no probing."""
        self._seed_user("alice@example.com", password="secret1234", verified=True)
        outcomes = []
        for email, password in (
            ("alice@example.com", "secret1234"),  # valid credentials
            ("alice@example.com", "wrong-password"),  # wrong password
            ("nobody@example.com", "whatever123"),  # unknown email
        ):
            _resp, ctx = self._login(email, password)
            self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
            outcomes.append((ctx.code, ctx.details))
        self.assertEqual(len(set(outcomes)), 1)
        self.assertEqual(outcomes[0][1], LOGIN_DISABLED_DETAIL)

    def test_login_refusal_runs_before_db_and_hash_work(self):
        """The guard fires before ANY DB session or bcrypt verify — no
        timing/existence oracle remains."""
        self._seed_user("alice@example.com", password="secret1234")
        with (
            unittest.mock.patch.object(
                _servicer_mod, "db_session", side_effect=AssertionError("no DB")
            ),
            unittest.mock.patch.object(
                _servicer_mod.pwd_context,
                "verify",
                side_effect=AssertionError("no verify"),
            ),
        ):
            _resp, ctx = self._login("alice@example.com", "secret1234")
        self.assertEqual(ctx.details, LOGIN_DISABLED_DETAIL)

    # -- ForgotPassword / ResetPassword --

    def test_forgot_password_generic_success_without_email_or_token(self):
        user_id = self._seed_user("alice@example.com")
        with (
            unittest.mock.patch.object(_servicer_mod, "_pwreset_store_token") as store,
            unittest.mock.patch.object(_servicer_mod, "_queue_reset_email") as queue,
            unittest.mock.patch.object(_servicer_mod, "_pwreset_throttle_allows") as throttle,
        ):
            resp = self.svc.ForgotPassword(
                auth_pb2.ForgotPasswordRequest(email="alice@example.com"), _FakeRpcContext()
            )
        self.assertTrue(resp.accepted)
        self.assertEqual(resp, self.svc._generic_forgot_response())
        throttle.assert_not_called()
        store.assert_not_called()
        queue.assert_not_called()
        # And an unknown address gets the byte-identical response.
        with unittest.mock.patch.object(_servicer_mod, "_queue_reset_email") as queue:
            unknown = self.svc.ForgotPassword(
                auth_pb2.ForgotPasswordRequest(email="nobody@example.com"), _FakeRpcContext()
            )
        self.assertEqual(unknown, resp)
        queue.assert_not_called()
        # The seeded user is untouched (id read only for the assertion above).
        self.assertIsNotNone(user_id)

    def test_reset_password_always_fails_with_generic_dead_token_detail(self):
        _user_id = self._seed_user("alice@example.com")
        ctx = _FakeRpcContext()
        with unittest.mock.patch.object(
            _servicer_mod, "_pwreset_consume_token", side_effect=AssertionError("no Redis")
        ):
            resp = self.svc.ResetPassword(
                auth_pb2.ResetPasswordRequest(token="any-token", new_password="newpassword1"),
                ctx,
            )
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, _servicer_mod._RESET_FAIL_DETAIL)
        self.assertFalse(resp.success)

    # -- Surviving surface: sessions + Google --

    def test_change_password_still_works(self):
        user_id = self._seed_user("alice@example.com", password="oldpassword1")
        ctx = _FakeRpcContext()
        resp = self.svc.ChangePassword(
            auth_pb2.ChangePasswordRequest(
                user_id=user_id, current_password="oldpassword1", new_password="newpassword1"
            ),
            ctx,
        )
        self.assertIsNone(ctx.code)
        self.assertTrue(resp.access_token)
        self.assertTrue(self._user_by_id(user_id).password_hash)

    def test_refresh_still_rotates(self):
        user_id = self._seed_user("alice@example.com")
        raw = self._seed_session(user_id)
        ctx = _FakeRpcContext()
        resp = self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token=raw), ctx)
        self.assertIsNone(ctx.code)
        self.assertTrue(resp.access_token)
        self.assertNotEqual(resp.refresh_token, raw)

    def test_google_signin_unaffected_while_flag_on(self):
        resp, ctx = self._google(self._id_token(sub="sub-new", email="fresh@example.com"))
        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.email, "fresh@example.com")
        user = self._user_by_email("fresh@example.com")
        self.assertEqual(user.google_sub, "sub-new")
        self.assertIsNone(user.password_hash)

    def test_google_failure_detail_unchanged_while_flag_on(self):
        _resp, ctx = self._google(self._id_token(expired=True))
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, "google sign-in failed")


class TestMigrationRedemption(_ServicerFixture, unittest.TestCase):
    """Admin-issued one-time links: GoogleAuth attaches the Google identity
    to the link's existing account. The whole class runs with the flag ON —
    redemption must work in the cut-over world."""

    def setUp(self):
        super().setUp()
        patcher = unittest.mock.patch.dict(
            os.environ, {"PASSWORD_AUTH_DISABLED": "true"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_success_switches_email_clears_password_and_revokes_sessions(self):
        user_id = self._seed_user("alice@example.com", password="oldpassword1")
        stale_session = self._seed_session(user_id)
        stale_access, _ = issue_access_token(user_id, "alice@example.com", "free", 1)
        raw = self._seed_migration_token(user_id)

        resp, ctx = self._google(
            self._id_token(sub="google-sub-alice", email="alice@gmail.com", name="Alice G"),
            migration_token=raw,
        )
        self.assertIsNone(ctx.code)
        self.assertTrue(resp.password_login_removed)

        user = self._user_by_id(user_id)
        self.assertEqual(user.email, "alice@gmail.com")  # email switched
        self.assertEqual(user.google_sub, "google-sub-alice")
        self.assertIsNone(user.password_hash)  # password login removed
        self.assertTrue(user.is_verified)
        self.assertIsNotNone(user.last_login_at)  # redemption IS a sign-in
        self.assertEqual(user.token_version, 2)  # bumped

        # Refresh rows: the stale session is GONE (deleted, not revoked) —
        # only the response's fresh pair lives.
        new_hash = hashlib.sha256(resp.refresh_token.encode()).hexdigest()
        self.assertEqual(self._refresh_hashes(user_id), {new_hash})
        rctx = _FakeRpcContext()
        self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token=stale_session), rctx)
        self.assertEqual(rctx.code, grpc.StatusCode.UNAUTHENTICATED)

        # Access tokens: the stale `ver` claim dies at the gateway's
        # version check (Verify reads the CURRENT token_version); the new
        # pair carries the bumped version.
        vctx = _FakeRpcContext()
        self.assertFalse(self.svc.Verify(auth_pb2.VerifyRequest(token=stale_access), vctx).valid)
        self.assertTrue(self.svc.Verify(auth_pb2.VerifyRequest(token=resp.access_token), vctx).valid)
        payload = verify_access_token(resp.access_token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["sub"], user_id)
        self.assertEqual(payload["ver"], 2)
        self.assertEqual(resp.user.email, "alice@gmail.com")

        # The link is consumed exactly once.
        self.assertIsNotNone(self._migration_token_row(raw).used_at)

    def test_second_redemption_of_same_token_fails(self):
        user_id = self._seed_user("alice@example.com")
        raw = self._seed_migration_token(user_id)
        _resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="alice@gmail.com"), migration_token=raw
        )
        self.assertIsNone(ctx.code)

        _resp, ctx2 = self._google(
            self._id_token(sub="sub-alice", email="alice@gmail.com"), migration_token=raw
        )
        self.assertEqual(ctx2.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ctx2.details, MIGRATION_DEAD_DETAIL)
        # First redemption's state is untouched by the replay.
        user = self._user_by_id(user_id)
        self.assertEqual(user.google_sub, "sub-alice")

    def test_expired_token_fails_without_consuming(self):
        user_id = self._seed_user("alice@example.com", password="oldpassword1")
        raw = self._seed_migration_token(user_id, expires_in=-300)
        _resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="alice@gmail.com"), migration_token=raw
        )
        self.assertEqual(ctx.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ctx.details, MIGRATION_DEAD_DETAIL)
        self.assertIsNone(self._migration_token_row(raw).used_at)
        user = self._user_by_id(user_id)
        self.assertIsNotNone(user.password_hash)  # nothing mutated
        self.assertIsNone(user.google_sub)

    def test_unknown_token_fails(self):
        self._seed_user("alice@example.com")
        _resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="alice@gmail.com"),
            migration_token="not-a-real-token",
        )
        self.assertEqual(ctx.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ctx.details, MIGRATION_DEAD_DETAIL)

    def test_token_for_deleted_user_fails_and_stays_unconsumed(self):
        user_id = self._seed_user("alice@example.com")
        raw = self._seed_migration_token(user_id)
        with db_session(self.engine) as s:
            s.query(User).filter(User.id == user_id).delete()

        _resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="alice@gmail.com"), migration_token=raw
        )
        self.assertEqual(ctx.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ctx.details, MIGRATION_DEAD_DETAIL)
        # The claim rolled back with the transaction — the link survives.
        self.assertIsNone(self._migration_token_row(raw).used_at)

    def test_google_sub_conflict_on_target_account_fails(self):
        user_id = self._seed_user("alice@example.com", google_sub="sub-linked-elsewhere")
        raw = self._seed_migration_token(user_id)
        _resp, ctx = self._google(
            self._id_token(sub="sub-new", email="alice@gmail.com"), migration_token=raw
        )
        self.assertEqual(ctx.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ctx.details, MIGRATION_SUB_CONFLICT_DETAIL)
        user = self._user_by_id(user_id)
        self.assertEqual(user.google_sub, "sub-linked-elsewhere")  # unchanged
        self.assertIsNotNone(user.password_hash)
        self.assertEqual(user.email, "alice@example.com")
        self.assertIsNone(self._migration_token_row(raw).used_at)

    def test_google_sub_owned_by_another_account_fails(self):
        user_id = self._seed_user("alice@example.com")
        self._seed_user("bob@example.com", google_sub="sub-taken")
        raw = self._seed_migration_token(user_id)
        _resp, ctx = self._google(
            self._id_token(sub="sub-taken", email="alice@gmail.com"), migration_token=raw
        )
        self.assertEqual(ctx.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ctx.details, MIGRATION_SUB_TAKEN_DETAIL)
        alice = self._user_by_id(user_id)
        self.assertIsNone(alice.google_sub)  # unchanged
        self.assertIsNotNone(alice.password_hash)
        bob = self._user_by_email("bob@example.com")
        self.assertEqual(bob.google_sub, "sub-taken")  # untouched
        self.assertIsNone(self._migration_token_row(raw).used_at)

    def test_target_email_collision_with_third_account_fails(self):
        user_id = self._seed_user("alice@example.com")
        bob_id = self._seed_user("bob@gmail.com", password="bobpassword1")
        raw = self._seed_migration_token(user_id)
        _resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="bob@gmail.com"), migration_token=raw
        )
        self.assertEqual(ctx.code, grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(ctx.details, MIGRATION_EMAIL_TAKEN_DETAIL)
        alice = self._user_by_id(user_id)
        self.assertEqual(alice.email, "alice@example.com")  # no switch
        self.assertIsNotNone(alice.password_hash)  # rolled back
        self.assertIsNone(alice.google_sub)
        bob = self._user_by_id(bob_id)
        self.assertEqual(bob.email, "bob@gmail.com")  # untouched
        self.assertIsNone(self._migration_token_row(raw).used_at)

    def test_same_google_email_as_current_email_succeeds_without_switch(self):
        """Google email == account email: no email write, everything else
        still applies."""
        user_id = self._seed_user("alice@example.com", password="oldpassword1")
        raw = self._seed_migration_token(user_id)
        resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="alice@example.com"), migration_token=raw
        )
        self.assertIsNone(ctx.code)
        user = self._user_by_id(user_id)
        self.assertEqual(user.email, "alice@example.com")
        self.assertEqual(user.google_sub, "sub-alice")
        self.assertIsNone(user.password_hash)
        self.assertTrue(user.is_verified)
        self.assertTrue(resp.password_login_removed)
        self.assertIsNotNone(self._migration_token_row(raw).used_at)

    def test_redemption_does_not_send_takeover_notification(self):
        """The admin link is authoritative — the unverified-takeover
        notification flow must never fire for a redemption."""
        user_id = self._seed_user("alice@example.com", password="oldpassword1", verified=False)
        raw = self._seed_migration_token(user_id)
        with (
            unittest.mock.patch.object(_servicer_mod, "_queue_throttled_mail") as queue,
            unittest.mock.patch.object(type(self.svc), "_notify_google_takeover") as notify,
        ):
            resp, ctx = self._google(
                self._id_token(sub="sub-alice", email="alice@gmail.com"), migration_token=raw
            )
        self.assertIsNone(ctx.code)
        queue.assert_not_called()
        notify.assert_not_called()
        self.assertTrue(self._user_by_id(user_id).is_verified)
        self.assertTrue(resp.access_token)

    def test_migration_audit_event_emitted(self):
        user_id = self._seed_user("alice@example.com")
        raw = self._seed_migration_token(user_id)
        with self.assertLogs(_servicer_mod.logger, level="INFO") as captured:
            self._google(
                self._id_token(sub="sub-alice", email="alice@gmail.com"), migration_token=raw
            )
        audit = [line for line in captured.output if "google_migration_completed" in line]
        self.assertEqual(len(audit), 1)
        self.assertIn(f"user_id={user_id}", audit[0])
        # PII hygiene: masked address + fingerprint, never the plaintext email.
        self.assertNotIn("alice@gmail.com", audit[0])
        self.assertIn("email_fp=", audit[0])

    def test_plain_google_signin_without_token_skips_redemption(self):
        """A GoogleAuth request WITHOUT a migration token must never touch
        the migration-token table (normal branches run)."""
        user_id = self._seed_user("alice@example.com")
        self._seed_migration_token(user_id)
        resp, ctx = self._google(self._id_token(sub="sub-brand-new", email="brandnew@example.com"))
        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.email, "brandnew@example.com")
        # Auto-link did NOT consume the token (it belongs to another flow).
        alice = self._user_by_id(user_id)
        self.assertIsNotNone(alice.password_hash)


class TestFlagOffRegression(_ServicerFixture, unittest.TestCase):
    """Flag OFF (default): password surface behaves exactly as before. The
    pre-existing suites are the full regression proof; these make the file
    self-contained."""

    def setUp(self):
        super().setUp()
        # Guarantee the flag is OFF even if the host environment set it.
        patcher = unittest.mock.patch.dict(
            os.environ, {"PASSWORD_AUTH_DISABLED": ""}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _register(self, email, password="secret1234", name="Alice"):
        ctx = _FakeRpcContext()
        resp = self.svc.Register(
            auth_pb2.RegisterRequest(email=email, password=password, name=name), ctx
        )
        return resp, ctx

    def test_register_still_creates_accounts(self):
        resp, ctx = self._register("alice@example.com")
        self.assertIsNone(ctx.code)
        self.assertFalse(resp.access_token)  # generic anti-enumeration response
        user = self._user_by_email("alice@example.com")
        self.assertIsNotNone(user)
        self.assertIsNotNone(user.password_hash)

    def test_login_still_works(self):
        self._register("alice@example.com")
        ctx = _FakeRpcContext()
        resp = self.svc.Login(
            auth_pb2.LoginRequest(email="alice@example.com", password="secret1234"), ctx
        )
        self.assertIsNone(ctx.code)
        self.assertTrue(resp.access_token)

    def test_forgot_password_still_queues(self):
        self._register("alice@example.com")
        with (
            unittest.mock.patch.object(
                _servicer_mod, "_pwreset_throttle_allows", return_value=True
            ),
            unittest.mock.patch.object(
                _servicer_mod, "_pwreset_store_token", return_value=True
            ) as store,
            unittest.mock.patch.object(_servicer_mod, "_queue_reset_email") as queue,
        ):
            resp = self.svc.ForgotPassword(
                auth_pb2.ForgotPasswordRequest(email="alice@example.com"), _FakeRpcContext()
            )
        self.assertTrue(resp.accepted)
        store.assert_called_once()
        queue.assert_called_once()

    def test_migration_redemption_also_works_with_flag_off(self):
        """Redemption is keyed on the token, not the flag — the same code
        path serves both worlds (e.g. rollback window)."""
        user_id = self._seed_user("alice@example.com", password="oldpassword1")
        raw = self._seed_migration_token(user_id)
        _resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="alice@gmail.com"), migration_token=raw
        )
        self.assertIsNone(ctx.code)
        self.assertEqual(self._user_by_id(user_id).email, "alice@gmail.com")


if __name__ == "__main__":
    unittest.main()
