"""Google-only-auth gateway tests: /register honest 403, /google migration
passthrough, and the gRPC error mapping backstops.

The gateway reads its own PASSWORD_AUTH_DISABLED env (config pattern, raw
injectable — tests patch os.environ) and refuses /register with the SAME
constant detail the auth-service's PERMISSION_DENIED guard carries, without
an RPC round-trip. /google forwards the optional `migration_token` verbatim
(redemption mode). FAILED_PRECONDITION (dead/conflicting migration link) now
maps to 403 in the shared handler so the specific, deliberately user-facing
details reach the /migrate page.
"""

import asyncio
import json
import os
import unittest
from unittest.mock import MagicMock, patch

import auth_pb2
import grpc
from fastapi import HTTPException
from routers import auth as auth_routes
from routers import handle_grpc_error


class _FakeRpcError(grpc.RpcError):
    def __init__(self, code, details="fake"):
        self._code = code
        self._details = details

    def code(self):
        return self._code

    def details(self):
        return self._details


def _run(coro):
    return asyncio.run(coro)


REGISTER_DISABLED_DETAIL = "registration is disabled; use Google sign-in"


class TestRegisterGatewayEnforcement(unittest.TestCase):
    """/register: honest 403 from the gateway's own flag — no RPC call."""

    def setUp(self):
        self.stub = MagicMock()
        p = patch.object(auth_routes, "auth_stub", return_value=self.stub)
        p.start()
        self.addCleanup(p.stop)

    def test_flag_on_returns_403_without_calling_the_rpc(self):
        self.stub.Register.side_effect = AssertionError("RPC must not be called")
        with (
            patch.dict(os.environ, {"PASSWORD_AUTH_DISABLED": "true"}),
            self.assertRaises(HTTPException) as cm,
        ):
            _run(
                auth_routes.register(
                    {"email": "a@b.c", "password": "secret1234", "name": "A"}
                )
            )
        self.assertEqual(cm.exception.status_code, 403)
        self.assertEqual(
            cm.exception.detail,
            {"detail": REGISTER_DISABLED_DETAIL, "api_version": "v1"},
        )
        self.stub.Register.assert_not_called()

    def test_flag_on_refuses_even_a_garbage_body(self):
        """The guard precedes require_field: stale clients get the honest
        403 regardless of body shape (constant discipline, like the
        servicer's unconditional guard)."""
        self.stub.Register.side_effect = AssertionError("RPC must not be called")
        with (
            patch.dict(os.environ, {"PASSWORD_AUTH_DISABLED": "yes"}),
            self.assertRaises(HTTPException) as cm,
        ):
            _run(auth_routes.register({}))
        self.assertEqual(cm.exception.status_code, 403)
        self.assertEqual(cm.exception.detail["detail"], REGISTER_DISABLED_DETAIL)

    def test_flag_unset_keeps_the_generic_202(self):
        self.stub.Register.return_value = auth_pb2.AuthResponse()
        with patch.dict(os.environ, {"PASSWORD_AUTH_DISABLED": ""}):
            resp = _run(
                auth_routes.register(
                    {"email": "a@b.c", "password": "secret1234", "name": "A"}
                )
            )
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(json.loads(resp.body)["message"], auth_routes.REGISTER_GENERIC_MESSAGE)
        self.stub.Register.assert_called_once()


class TestGoogleRouteMigrationPassthrough(unittest.TestCase):
    """/google: optional migration_token is forwarded verbatim to the RPC."""

    def setUp(self):
        self.stub = MagicMock()
        p = patch.object(auth_routes, "auth_stub", return_value=self.stub)
        p.start()
        self.addCleanup(p.stop)
        self.stub.GoogleAuth.return_value = auth_pb2.AuthResponse(
            access_token="at",
            refresh_token="rt",
            expires_at=123,
            user=auth_pb2.User(
                id="u1", email="a@b.c", name="A", plan="free", is_verified=True, created_at="x"
            ),
            password_login_removed=True,
        )

    def _google(self, body):
        return _run(auth_routes.google(body))

    def _body(self, **extra):
        body = {"code": "c", "code_verifier": "v", "redirect_uri": "r"}
        body.update(extra)
        return body

    def test_migration_token_forwarded(self):
        resp = self._google(self._body(migration_token="one-time-link-token"))
        sent = self.stub.GoogleAuth.call_args.args[0]
        self.assertIsInstance(sent, auth_pb2.GoogleAuthRequest)
        self.assertEqual(sent.migration_token, "one-time-link-token")
        self.assertEqual(resp["password_login_removed"], True)

    def test_absent_migration_token_sends_empty_string(self):
        self._google(self._body())
        self.assertEqual(self.stub.GoogleAuth.call_args.args[0].migration_token, "")

    def test_non_string_migration_token_is_dropped(self):
        self._google(self._body(migration_token={"evil": True}))
        self.assertEqual(self.stub.GoogleAuth.call_args.args[0].migration_token, "")


class TestGrpcErrorMappingBackstops(unittest.TestCase):
    """The servicer guards remain authoritative: PERMISSION_DENIED (register)
    and FAILED_PRECONDITION (migration links) map to client-visible 403s
    with their specific, deliberately user-facing details."""

    def test_permission_denied_maps_to_403_with_detail(self):
        with self.assertRaises(HTTPException) as cm:
            handle_grpc_error(_FakeRpcError(grpc.StatusCode.PERMISSION_DENIED, REGISTER_DISABLED_DETAIL))
        self.assertEqual(cm.exception.status_code, 403)
        self.assertEqual(
            cm.exception.detail,
            {"detail": REGISTER_DISABLED_DETAIL, "api_version": "v1"},
        )

    def test_failed_precondition_migration_link_maps_to_403_with_detail(self):
        detail = "migration link is invalid or expired"
        with self.assertRaises(HTTPException) as cm:
            handle_grpc_error(_FakeRpcError(grpc.StatusCode.FAILED_PRECONDITION, detail))
        self.assertEqual(cm.exception.status_code, 403)
        self.assertEqual(cm.exception.detail, {"detail": detail, "api_version": "v1"})

    def test_login_unauthenticated_detail_flows_through(self):
        """/login has no gateway change: the servicer's UNAUTHENTICATED
        detail ('password sign-in has been disabled; use Google') reaches the
        client as a 401 via the shared handler."""
        detail = "password sign-in has been disabled; use Google"
        with self.assertRaises(HTTPException) as cm:
            handle_grpc_error(_FakeRpcError(grpc.StatusCode.UNAUTHENTICATED, detail))
        self.assertEqual(cm.exception.status_code, 401)
        self.assertEqual(cm.exception.detail, {"detail": detail, "api_version": "v1"})


if __name__ == "__main__":
    unittest.main()
