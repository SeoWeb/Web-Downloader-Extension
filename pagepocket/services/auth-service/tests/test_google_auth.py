"""GoogleAuth RPC unit tests (easier-auth 2.7).

Covers the six spec scenarios plus failure-mode edge cases: new-user creation,
auto-link to an existing password account, returning google_sub match,
unverifiable token material (signature/aud/exp/iss/email_verified), Google
dependency failure, link conflicts, and NULL password_hash login.

External HTTP is mocked at the servicer's own boundaries (`_exchange_google_code`
returns the Google token-endpoint body, `_fetch_jwks` serves a locally generated
JWKS) — the repo has no HTTP-mocking library, matching test_auth.py's
unittest.mock convention. ID tokens are genuinely RS256-signed with a locally
generated key so the signature-verification path runs for real.
"""

import hashlib
import importlib.util
import json
import os
import sys
import time
import types
import unittest
import unittest.mock
from datetime import UTC, datetime, timedelta

# ---------------------------------------------------------------------------
# Path setup — identical to test_auth.py: pre-load shared/db.py as 'db' (only
# if another suite has not already loaded it — a second Base with empty
# metadata would silently create no tables) and put shared/, the generated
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
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-google-client-id.apps.googleusercontent.com")
os.environ.setdefault("GOOGLE_CLIENT_SECRET", "test-google-client-secret")

# Per-service module aliases (see tests/conftest.py): register this suite's
# copies of the shared names exactly like test_auth.py does, regardless of
# which suite is collected first.
_PP_ALIAS = "_ppsvc_auth-service_"
if _PP_ALIAS + "models" not in sys.modules:
    for _name in ("models", "servicer"):
        sys.modules.pop(_name, None)

import auth_pb2
import grpc
import jwt
import servicer as _servicer_mod
from cryptography.hazmat.primitives.asymmetric import rsa as _rsa
from db import Base, db_session, get_engine
from jwt.algorithms import RSAAlgorithm
from jwt_utils import REFRESH_TOKEN_EXPIRY, verify_access_token
from models import RefreshToken, User

sys.modules[_PP_ALIAS + "models"] = sys.modules["models"]
sys.modules[_PP_ALIAS + "servicer"] = sys.modules["servicer"]

_CLIENT_ID = os.environ["GOOGLE_CLIENT_ID"]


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


class TestJWKSHeaderParsing(unittest.TestCase):
    def test_max_age_parsed(self):
        self.assertEqual(_servicer_mod._parse_cache_control_max_age("public, max-age=22821, must-revalidate"), 22821.0)

    def test_missing_or_unparseable_header_is_zero(self):
        self.assertEqual(_servicer_mod._parse_cache_control_max_age(None), 0.0)
        self.assertEqual(_servicer_mod._parse_cache_control_max_age("public"), 0.0)
        self.assertEqual(_servicer_mod._parse_cache_control_max_age(""), 0.0)


class TestExchangeGoogleCode(unittest.TestCase):
    """The exchange helper's own failure modes — network/5xx/JSON shapes."""

    def setUp(self):
        self.svc = object.__new__(_servicer_mod.AuthServicer)

    def test_unconfigured_credentials_fail_closed(self):
        env = {k: "" for k in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET")}
        with unittest.mock.patch.dict(os.environ, env):
            self.assertIsNone(self.svc._exchange_google_code("c", "v", "r"))

    def test_unreachable_endpoint_returns_none(self):
        import httpx

        with unittest.mock.patch.object(
            _servicer_mod.httpx, "post", side_effect=httpx.ConnectError("boom")
        ):
            self.assertIsNone(self.svc._exchange_google_code("c", "v", "r"))

    def test_google_5xx_returns_none(self):
        resp = types.SimpleNamespace(status_code=503)
        with unittest.mock.patch.object(_servicer_mod.httpx, "post", return_value=resp):
            self.assertIsNone(self.svc._exchange_google_code("c", "v", "r"))

    def test_non_200_logs_google_error_fields(self):
        resp = types.SimpleNamespace(
            status_code=400,
            json=lambda: {"error": "invalid_grant", "error_description": "Code was already redeemed."},
        )
        with (
            unittest.mock.patch.object(_servicer_mod.httpx, "post", return_value=resp),
            self.assertLogs(_servicer_mod.logger, level="WARNING") as captured,
        ):
            self.assertIsNone(self.svc._exchange_google_code("c", "v", "r"))
        self.assertTrue(
            any(
                "HTTP 400" in line and "error=invalid_grant" in line
                and "description=Code was already redeemed." in line
                for line in captured.output
            )
        )

    def test_non_200_non_json_logs_truncated_raw_text(self):
        resp = types.SimpleNamespace(status_code=400, text="x" * 500)
        with (
            unittest.mock.patch.object(_servicer_mod.httpx, "post", return_value=resp),
            self.assertLogs(_servicer_mod.logger, level="WARNING") as captured,
        ):
            self.assertIsNone(self.svc._exchange_google_code("c", "v", "r"))
        self.assertTrue(
            any(f"HTTP 400 description={'x' * 200}" in line for line in captured.output)
        )
        self.assertFalse(any("x" * 201 in line for line in captured.output))

    def test_non_json_body_returns_none(self):
        resp = types.SimpleNamespace(status_code=200, json=lambda: (_ for _ in ()).throw(ValueError()))
        with unittest.mock.patch.object(_servicer_mod.httpx, "post", return_value=resp):
            self.assertIsNone(self.svc._exchange_google_code("c", "v", "r"))

    def test_body_without_id_token_returns_none(self):
        resp = types.SimpleNamespace(status_code=200, json=lambda: {"error": "invalid_grant"})
        with unittest.mock.patch.object(_servicer_mod.httpx, "post", return_value=resp):
            self.assertIsNone(self.svc._exchange_google_code("c", "v", "r"))

    def test_sends_the_pkce_exchange_payload(self):
        captured = {}

        def _capture(url, **kwargs):
            captured["url"] = url
            captured["data"] = kwargs["data"]
            return types.SimpleNamespace(
                status_code=200, json=lambda: {"id_token": "tok"}
            )

        with unittest.mock.patch.object(_servicer_mod.httpx, "post", side_effect=_capture):
            body = self.svc._exchange_google_code("the-code", "the-verifier", "https://ext.chromiumapp.org/")
        self.assertEqual(body, {"id_token": "tok"})
        self.assertEqual(captured["url"], _servicer_mod._GOOGLE_TOKEN_URL)
        self.assertEqual(
            captured["data"],
            {
                "code": "the-code",
                "client_id": _CLIENT_ID,
                "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
                "code_verifier": "the-verifier",
                "redirect_uri": "https://ext.chromiumapp.org/",
                "grant_type": "authorization_code",
            },
        )


class TestGoogleAuth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = _init_db()
        cls.key_main, cls.jwk_main = _generate_key("test-kid-main")
        cls.key_other, cls.jwk_other = _generate_key("test-kid-other")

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

    def _google(self, id_token, **exchange_kwargs):
        """Run GoogleAuth with the token endpoint returning `id_token` and the
        JWKS endpoint serving this class's main key."""
        ctx = _FakeRpcContext()
        req = auth_pb2.GoogleAuthRequest(
            code="code",
            code_verifier="verifier",
            redirect_uri="https://ext.chromiumapp.org/",
            **exchange_kwargs,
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

    def _user_count(self):
        with db_session(self.engine) as s:
            return s.query(User).count()

    def _user_by_email(self, email):
        """Plain values read INSIDE the session — ORM instances go stale
        (expired + detached) once db_session closes."""
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.email == email).one_or_none()
            if user is None:
                return None
            return types.SimpleNamespace(
                id=user.id,
                email=user.email,
                google_sub=user.google_sub,
                password_hash=user.password_hash,
                created_via=user.created_via,
                plan=user.plan,
                is_verified=user.is_verified,
            )

    def _register(self, email="alice@example.com", password="secret1234", name="Alice"):
        """Register, then sign in (Register issues no tokens) — returns the
        Login response, i.e. a live session for the new account."""
        ctx = _FakeRpcContext()
        req = auth_pb2.RegisterRequest(email=email, password=password, name=name)
        self.svc.Register(req, ctx)
        return self._login(email, password)

    def _login(self, email="alice@example.com", password="secret1234"):
        ctx = _FakeRpcContext()
        req = auth_pb2.LoginRequest(email=email, password=password)
        return self.svc.Login(req, ctx), ctx

    # -- Scenario: Successful Google sign-in for a new user --

    def test_new_user_created_with_tokens(self):
        resp, ctx = self._google(self._id_token())
        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.email, "guser@example.com")
        self.assertEqual(resp.user.name, "Google User")
        self.assertEqual(resp.user.plan, "free")
        self.assertTrue(resp.user.is_verified)

        user = self._user_by_email("guser@example.com")
        self.assertIsNotNone(user)
        self.assertEqual(user.google_sub, "google-sub-1")
        self.assertIsNone(user.password_hash)
        self.assertEqual(user.plan, "free")
        self.assertTrue(user.is_verified)

        # Access token: real platform JWT (HS256, 1h) for the new user id.
        payload = verify_access_token(resp.access_token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["sub"], user.id)
        self.assertEqual(payload["exp"] - payload["iat"], 3600)

        # Refresh token: persisted SHA-256 row with a 30-day expiry.
        raw_hash = hashlib.sha256(resp.refresh_token.encode()).hexdigest()
        with db_session(self.engine) as s:
            rt = s.query(RefreshToken).filter_by(token_hash=raw_hash).one_or_none()
            self.assertIsNotNone(rt)
            rt_user_id = rt.user_id
            expires_at = rt.expires_at.replace(tzinfo=UTC) if rt.expires_at.tzinfo is None else rt.expires_at
        self.assertEqual(rt_user_id, user.id)
        self.assertGreaterEqual(
            expires_at - datetime.now(UTC),
            timedelta(seconds=REFRESH_TOKEN_EXPIRY - 60),
        )

    def test_missing_profile_name_falls_back_to_email_local_part(self):
        resp, ctx = self._google(self._id_token(name=""))
        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.name, "guser")

    # -- last_login_at (admin-dashboard D1) --

    def test_google_signin_stamps_last_login_at(self):
        """GoogleAuth IS a login on every success path (new user here) —
        same stamping as password Login."""
        self._google(self._id_token())
        with db_session(self.engine) as s:
            user = s.query(User).filter(User.email == "guser@example.com").one()
            self.assertIsNotNone(user.last_login_at)

    def test_google_signin_stamps_last_login_at_on_autolink(self):
        """Auto-link path (b): linking an existing verified password account
        counts as a sign-in and overwrites its last_login_at."""
        self._register(email="alice@example.com")
        self._mark_verified("alice@example.com")
        with db_session(self.engine) as s:
            before = s.query(User).filter(User.email == "alice@example.com").one().last_login_at
        resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="alice@example.com", name="Alice G")
        )
        self.assertIsNone(ctx.code)
        with db_session(self.engine) as s:
            after = s.query(User).filter(User.email == "alice@example.com").one().last_login_at
        self.assertIsNotNone(before)
        self.assertIsNotNone(after)
        self.assertGreaterEqual(after, before)
        # And the stamped user is the LINKED account, not a new row.
        self.assertEqual(resp.user.email, "alice@example.com")

    def test_failed_google_signin_does_not_stamp_last_login_at(self):
        """Every failure path returns before the DB write — no stamp, no
        mutation."""
        self._register(email="alice@example.com")
        self._mark_verified("alice@example.com")
        with db_session(self.engine) as s:
            before = s.query(User).filter(User.email == "alice@example.com").one().last_login_at
        _resp, ctx = self._google(self._id_token(expired=True))
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        with db_session(self.engine) as s:
            after = s.query(User).filter(User.email == "alice@example.com").one().last_login_at
        self.assertEqual(after, before)

    # -- created_via sign-up origin (admin-dashboard) --
    # google_sub presence alone ≠ created-with-Google: the auto-link branch
    # attaches a Google identity to an EXISTING password account, so only
    # branch (c) (new user) may stamp created_via="google".

    def test_new_google_user_stamps_created_via_google(self):
        self._google(self._id_token())
        user = self._user_by_email("guser@example.com")
        self.assertEqual(user.google_sub, "google-sub-1")
        self.assertEqual(user.created_via, "google")

    def test_autolink_keeps_created_via_password(self):
        """Auto-link to a verified password account: the account was created
        by the password form — linking Google must NOT stamp/overwrite the
        origin."""
        self._register(email="alice@example.com")
        self._mark_verified("alice@example.com")
        _resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="alice@example.com", name="Alice G")
        )
        self.assertIsNone(ctx.code)
        user = self._user_by_email("alice@example.com")
        self.assertEqual(user.google_sub, "sub-alice")
        self.assertIsNotNone(user.password_hash)
        self.assertEqual(user.created_via, "password")

    def test_takeover_link_keeps_created_via_password(self):
        """Unverified-account takeover: the password is dropped and Google is
        linked, but the row was still ORIGINALLY created via Register — the
        origin stamp is historical fact and must survive."""
        self._register(email="victim@example.com", password="attacker-pass")
        _resp, ctx = self._google(self._id_token(sub="sub-victim", email="victim@example.com"))
        self.assertIsNone(ctx.code)
        user = self._user_by_email("victim@example.com")
        self.assertIsNone(user.password_hash)
        self.assertEqual(user.google_sub, "sub-victim")
        self.assertEqual(user.created_via, "password")

    def test_returning_google_user_keeps_created_via(self):
        """Branch (a): the google_sub match must not re-stamp anything."""
        self._google(self._id_token(sub="stable-sub", email="original@example.com"))
        second, ctx2 = self._google(self._id_token(sub="stable-sub", email="original@example.com"))
        self.assertIsNone(ctx2.code)
        self.assertEqual(second.user.id, self._user_by_email("original@example.com").id)
        self.assertEqual(self._user_by_email("original@example.com").created_via, "google")
        self.assertEqual(self._user_count(), 1)

    # -- Scenario: Google sign-in links an existing password account --

    def _mark_verified(self, email):
        with db_session(self.engine) as s:
            s.query(User).filter(User.email == email).update({"is_verified": True})

    def test_links_existing_password_account_without_duplicate(self):
        """VERIFIED password account: linking keeps the password intact."""
        reg, _ = self._register(email="alice@example.com")
        self._mark_verified("alice@example.com")

        resp, ctx = self._google(
            self._id_token(sub="sub-alice", email="alice@example.com", name="Alice G")
        )
        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.id, reg.user.id)

        with db_session(self.engine) as s:
            users = s.query(User).all()
            self.assertEqual(len(users), 1)
            self.assertEqual(users[0].google_sub, "sub-alice")
            self.assertIsNotNone(users[0].password_hash)  # password account untouched

        # The pre-existing password still works after linking.
        _, login_ctx = self._login(email="alice@example.com")
        self.assertIsNone(login_ctx.code)

    def test_linking_verified_account_keeps_existing_sessions(self):
        reg, _ = self._register(email="alice@example.com")
        self._mark_verified("alice@example.com")
        _resp, ctx = self._google(self._id_token(sub="sub-alice", email="alice@example.com"))
        self.assertIsNone(ctx.code)
        raw_hash = hashlib.sha256(reg.refresh_token.encode()).hexdigest()
        with db_session(self.engine) as s:
            self.assertIsNone(s.query(RefreshToken).filter_by(token_hash=raw_hash).one().revoked_at)

    def test_linking_unverified_account_evicts_the_squatter(self):
        """Pre-account takeover: an attacker registers the victim's email with
        a password (unverified); the victim later signs in with Google. The
        attacker's password and sessions must die; the victim gets the
        account, now verified."""
        squatter, _ = self._register(email="victim@example.com", password="attacker-pass")
        self._login(email="victim@example.com", password="attacker-pass")  # 2nd session

        resp, ctx = self._google(self._id_token(sub="sub-victim", email="victim@example.com"))
        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.id, squatter.user.id)
        self.assertTrue(resp.user.is_verified)

        user = self._user_by_email("victim@example.com")
        self.assertEqual(user.google_sub, "sub-victim")
        self.assertIsNone(user.password_hash)
        self.assertTrue(user.is_verified)

        # Attacker's password no longer logs in ...
        _r, login_ctx = self._login(email="victim@example.com", password="attacker-pass")
        self.assertEqual(login_ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        # ... every pre-link refresh token is revoked, only the new one lives.
        new_hash = hashlib.sha256(resp.refresh_token.encode()).hexdigest()
        with db_session(self.engine) as s:
            rows = {t.token_hash: t.revoked_at for t in s.query(RefreshToken).all()}
        self.assertEqual(len(rows), 3)
        self.assertIsNone(rows.pop(new_hash))
        self.assertTrue(all(v is not None for v in rows.values()))
        # ... and the attacker's refresh token can no longer be rotated.
        rctx = _FakeRpcContext()
        self.svc.Refresh(auth_pb2.RefreshRequest(refresh_token=squatter.refresh_token), rctx)
        self.assertEqual(rctx.code, grpc.StatusCode.UNAUTHENTICATED)

    # -- Takeover notification hook (pagepocket-edge-and-share-fixes 6.1/6.4) --

    def test_unverified_takeover_calls_the_notification_hook(self):
        """Takeover: hash cleared, refresh tokens revoked, is_verified set,
        google_sub stored — and the notification hook runs once with the
        linked user."""
        reg, _ = self._register(email="victim@example.com", password="attacker-pass")
        self._login(email="victim@example.com", password="attacker-pass")  # 2nd session

        # Capture plain values INSIDE the live session — ORM instances go
        # stale (detached) once db_session closes (see _user_by_email).
        notified = {}
        with unittest.mock.patch.object(
            type(self.svc),
            "_notify_google_takeover",
            side_effect=lambda user: notified.update(id=user.id, email=user.email),
        ) as notify:
            resp, ctx = self._google(self._id_token(sub="sub-victim", email="victim@example.com"))
        self.assertIsNone(ctx.code)
        notify.assert_called_once()
        self.assertEqual(notified["id"], reg.user.id)
        self.assertEqual(notified["email"], "victim@example.com")

        user = self._user_by_email("victim@example.com")
        self.assertIsNone(user.password_hash)
        self.assertTrue(user.is_verified)
        self.assertEqual(user.google_sub, "sub-victim")

        # Every pre-takeover refresh token is revoked; only the fresh one lives.
        new_hash = hashlib.sha256(resp.refresh_token.encode()).hexdigest()
        with db_session(self.engine) as s:
            rows = {t.token_hash: t.revoked_at for t in s.query(RefreshToken).all()}
        self.assertEqual(len(rows), 3)
        self.assertIsNone(rows.pop(new_hash))
        self.assertTrue(all(v is not None for v in rows.values()))

    def test_takeover_emits_structured_audit_event(self):
        """The shipped notification behavior: the takeover logs a structured
        audit event carrying event type, user id, email and outcome."""
        self._register(email="victim@example.com", password="attacker-pass")
        with self.assertLogs(_servicer_mod.logger, level="WARNING") as captured:
            _resp, ctx = self._google(self._id_token(sub="sub-victim", email="victim@example.com"))
        self.assertIsNone(ctx.code)
        audit = [line for line in captured.output if "google_takeover_unverified_account" in line]
        self.assertEqual(len(audit), 1)
        victim = self._user_by_email("victim@example.com")
        self.assertIn(f"user_id={victim.id}", audit[0])
        # PII hygiene: masked address + fingerprint, never the plaintext email.
        self.assertNotIn("victim@example.com", audit[0])
        self.assertIn("email=v***@e***.com", audit[0])
        self.assertIn("email_fp=", audit[0])
        self.assertIn("outcome=password_removed_sessions_revoked", audit[0])

    def test_takeover_queues_security_email_and_bumps_token_version(self):
        reg, _ = self._register(email="victim@example.com", password="attacker-pass")
        old_ver = verify_access_token(reg.access_token)["ver"]
        with unittest.mock.patch.object(_servicer_mod, "_queue_throttled_mail") as queue:
            resp, ctx = self._google(self._id_token(sub="sub-victim", email="victim@example.com"))
        self.assertIsNone(ctx.code)
        queue.assert_called_once()
        kind, email, subject, body = queue.call_args.args
        self.assertEqual((kind, email), ("takeover", "victim@example.com"))
        self.assertIn("Security notice", subject)
        self.assertIn("password sign-in was removed", body)
        # Old access tokens die via token_version; the new pair carries the new ver.
        self.assertEqual(verify_access_token(resp.access_token)["ver"], old_ver + 1)
        verify_ctx = _FakeRpcContext()
        stale = self.svc.Verify(auth_pb2.VerifyRequest(token=reg.access_token), verify_ctx)
        self.assertFalse(stale.valid)
        self.assertTrue(self.svc.Verify(auth_pb2.VerifyRequest(token=resp.access_token), verify_ctx).valid)
        # One-time UI notice flag.
        self.assertTrue(resp.password_login_removed)

    def test_takeover_mailer_exception_still_returns_success(self):
        self._register(email="victim@example.com", password="attacker-pass")
        with unittest.mock.patch.object(
            _servicer_mod, "_queue_throttled_mail", side_effect=RuntimeError("smtp down")
        ):
            resp, ctx = self._google(self._id_token(sub="sub-victim", email="victim@example.com"))
        self.assertIsNone(ctx.code)
        self.assertTrue(resp.access_token)
        self.assertTrue(resp.password_login_removed)

    def test_non_takeover_sign_ins_do_not_set_the_notice_flag(self):
        new_resp, _ = self._google(self._id_token(sub="sub-new", email="new@example.com"))
        self.assertFalse(new_resp.password_login_removed)
        self._register(email="alice@example.com")
        self._mark_verified("alice@example.com")
        linked, _ = self._google(self._id_token(sub="sub-alice", email="alice@example.com"))
        self.assertFalse(linked.password_login_removed)
        self.assertEqual(verify_access_token(linked.access_token)["ver"], 1)

    def test_takeover_notification_failure_does_not_block_sign_in(self):
        """Spec 'Notification failure does not block sign-in': a raising hook
        is swallowed (and logged); the RPC still returns a full AuthResponse."""
        self._register(email="victim@example.com", password="attacker-pass")

        with (
            unittest.mock.patch.object(
                type(self.svc),
                "_notify_google_takeover",
                side_effect=RuntimeError("mailer down"),
            ),
            self.assertLogs(_servicer_mod.logger, level="WARNING") as captured,
        ):
            resp, ctx = self._google(self._id_token(sub="sub-victim", email="victim@example.com"))
        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.email, "victim@example.com")
        self.assertTrue(resp.user.is_verified)
        self.assertTrue(resp.access_token)
        self.assertTrue(resp.refresh_token)
        self.assertTrue(
            any("takeover notification failed" in line for line in captured.output)
        )
        # The takeover itself still applied.
        user = self._user_by_email("victim@example.com")
        self.assertIsNone(user.password_hash)
        self.assertEqual(user.google_sub, "sub-victim")

    def test_verified_link_sends_no_notification(self):
        """Spec 'Verified password account is linked without clearing the
        password': google_sub stored, password and sessions untouched, and
        the notification hook is never invoked."""
        reg, _ = self._register(email="alice@example.com")
        self._mark_verified("alice@example.com")

        with unittest.mock.patch.object(
            type(self.svc), "_notify_google_takeover"
        ) as notify:
            resp, ctx = self._google(self._id_token(sub="sub-alice", email="alice@example.com"))
        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.id, reg.user.id)
        notify.assert_not_called()

        user = self._user_by_email("alice@example.com")
        self.assertEqual(user.google_sub, "sub-alice")
        self.assertIsNotNone(user.password_hash)
        raw_hash = hashlib.sha256(reg.refresh_token.encode()).hexdigest()
        with db_session(self.engine) as s:
            self.assertIsNone(
                s.query(RefreshToken).filter_by(token_hash=raw_hash).one().revoked_at
            )

    # -- Scenario: Returning Google user --

    def test_returning_user_matches_by_google_sub_first(self):
        first, ctx = self._google(self._id_token(sub="stable-sub", email="original@example.com"))
        self.assertIsNone(ctx.code)

        # Same sub, DIFFERENT email in the token: the google_sub match wins —
        # the existing user authenticates and no second account is created.
        second, ctx2 = self._google(
            self._id_token(sub="stable-sub", email="renamed@example.com")
        )
        self.assertIsNone(ctx2.code)
        self.assertEqual(second.user.id, first.user.id)
        self.assertEqual(second.user.email, "original@example.com")
        self.assertEqual(self._user_count(), 1)

    def test_email_match_does_not_overwrite_a_different_google_sub(self):
        """A Google account whose sub differs from the stored link must not
        steal the email-matched account — refused without modification."""
        self._google(self._id_token(sub="sub-A", email="alice@example.com"))

        ctx = _FakeRpcContext()
        req = auth_pb2.GoogleAuthRequest(
            code="code", code_verifier="v", redirect_uri="r"
        )
        with (
            unittest.mock.patch.object(
                self.svc,
                "_exchange_google_code",
                return_value={"id_token": self._id_token(sub="sub-B", email="alice@example.com")},
            ),
            unittest.mock.patch.object(
                type(self.svc), "_fetch_jwks", return_value={"keys": [self.jwk_main]}
            ),
        ):
            self.svc.GoogleAuth(req, ctx)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 1)
        self.assertEqual(self._user_by_email("alice@example.com").google_sub, "sub-A")

    # -- Scenario: Invalid or unverifiable token material --

    def test_invalid_code_is_unauthenticated_without_user_mutation(self):
        ctx = _FakeRpcContext()
        req = auth_pb2.GoogleAuthRequest(code="code", code_verifier="v", redirect_uri="r")
        with unittest.mock.patch.object(self.svc, "_exchange_google_code", return_value=None):
            self.svc.GoogleAuth(req, ctx)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 0)

    def test_bad_signature_is_unauthenticated_without_user_mutation(self):
        # Signed with a key the JWKS does not serve.
        token = self._id_token(key=self.key_other, kid="test-kid-other")
        _resp, ctx = self._google(token)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 0)

    def test_wrong_audience_is_unauthenticated(self):
        token = self._id_token(aud="some-other-client-id")
        _resp, ctx = self._google(token)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 0)

    def test_expired_token_is_unauthenticated(self):
        token = self._id_token(expired=True)
        _resp, ctx = self._google(token)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 0)

    def test_unverified_email_is_unauthenticated(self):
        token = self._id_token(email_verified=False)
        _resp, ctx = self._google(token)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 0)

    def test_missing_email_verified_claim_is_unauthenticated(self):
        token = jwt.encode(
            {
                "iss": "https://accounts.google.com",
                "aud": _CLIENT_ID,
                "sub": "google-sub-1",
                "email": "guser@example.com",
                "iat": int(time.time()),
                "exp": int(time.time()) + 3600,
            },
            self.key_main,
            algorithm="RS256",
            headers={"kid": "test-kid-main"},
        )
        _resp, ctx = self._google(token)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 0)

    def test_wrong_issuer_is_unauthenticated(self):
        token = self._id_token(iss="https://evil.example.com")
        _resp, ctx = self._google(token)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 0)

    def test_garbage_token_is_unauthenticated(self):
        _resp, ctx = self._google("not-a-jwt")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 0)

    def test_all_google_failures_share_one_generic_message(self):
        """No enumeration, no Google internals: every failure uses the same
        short generic detail, in kind identical to login's 'invalid credentials'."""
        details = set()
        for token in (
            None,  # exchange failure (None body → no id_token)
            self._id_token(key=self.key_other, kid="test-kid-other"),  # bad signature
            self._id_token(aud="wrong"),  # bad audience
            self._id_token(expired=True),  # expired
            self._id_token(email_verified=False),  # unverified email
        ):
            if token is None:
                ctx = _FakeRpcContext()
                with unittest.mock.patch.object(
                    self.svc, "_exchange_google_code", return_value=None
                ):
                    self.svc.GoogleAuth(
                        auth_pb2.GoogleAuthRequest(code="c", code_verifier="v", redirect_uri="r"), ctx
                    )
            else:
                _, ctx = self._google(token)
            details.add(ctx.details)
        self.assertEqual(details, {"google sign-in failed"})

    # -- Scenario: Google dependency failure --

    def test_google_endpoint_unreachable_is_unauthenticated_without_mutation(self):
        import httpx

        ctx = _FakeRpcContext()
        req = auth_pb2.GoogleAuthRequest(code="c", code_verifier="v", redirect_uri="r")
        with unittest.mock.patch.object(
            _servicer_mod.httpx, "post", side_effect=httpx.ConnectError("down")
        ):
            self.svc.GoogleAuth(req, ctx)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(ctx.details, "google sign-in failed")
        self.assertEqual(self._user_count(), 0)

    def test_google_5xx_is_unauthenticated_without_mutation(self):
        ctx = _FakeRpcContext()
        req = auth_pb2.GoogleAuthRequest(code="c", code_verifier="v", redirect_uri="r")
        with unittest.mock.patch.object(
            _servicer_mod.httpx,
            "post",
            return_value=types.SimpleNamespace(status_code=500),
        ):
            self.svc.GoogleAuth(req, ctx)
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertEqual(self._user_count(), 0)

    # -- Scenario: Google-only account cannot password-login --

    def test_null_password_hash_login_is_generic_unauthenticated(self):
        self._google(self._id_token(sub="sub-g", email="googleonly@example.com"))

        # Sanity: the account really has no password hash.
        user = self._user_by_email("googleonly@example.com")
        self.assertIsNone(user.password_hash)

        _resp, ctx = self._login(email="googleonly@example.com", password="whatever-password")
        self.assertEqual(ctx.code, grpc.StatusCode.UNAUTHENTICATED)
        # Identical to the wrong-credentials message — no "has Google account"
        # enumeration.
        self.assertEqual(ctx.details, "invalid credentials")

        _resp, ctx_bad_email = self._login(email="nobody@example.com", password="whatever-password")
        self.assertEqual(ctx.details, ctx_bad_email.details)
        self.assertEqual(ctx.code, ctx_bad_email.code)

    # -- JWKS cache behaviour --

    def test_unknown_kid_triggers_single_jwks_refresh(self):
        """A rotated kid must force one cache-bypassing JWKS re-fetch."""
        token = self._id_token(kid="freshly-rotated-kid")
        ctx = _FakeRpcContext()
        req = auth_pb2.GoogleAuthRequest(code="code", code_verifier="v", redirect_uri="r")

        calls = []
        jwks_with_new_key = {"keys": [self.jwk_main | {"kid": "freshly-rotated-kid"}]}

        def _fake_fetch(force_refresh=False):
            calls.append(force_refresh)
            # First (cached-cache) lookup serves the STALE key set without
            # the kid; only the forced refresh carries the rotated key.
            return {"keys": []} if len(calls) == 1 else jwks_with_new_key

        with (
            unittest.mock.patch.object(
                self.svc, "_exchange_google_code", return_value={"id_token": token}
            ),
            unittest.mock.patch.object(type(self.svc), "_fetch_jwks", side_effect=_fake_fetch),
        ):
            resp = self.svc.GoogleAuth(req, ctx)

        self.assertIsNone(ctx.code)
        self.assertEqual(resp.user.email, "guser@example.com")
        # First lookup (cached) + one forced refresh — never a fetch loop.
        self.assertEqual(calls, [False, True])


if __name__ == "__main__":
    unittest.main()
