"""Gateway tests for POST /api/v1/account/pro/redeem (pro-gift-links).

The route is PUBLIC (middleware PUBLIC_PATHS): the caller authenticates by
holding the emailed raw token, not a session. Success forwards the RPC's
plan / RFC3339 expiry / user email; a dead token (UNAUTHENTICATED from the
auth-service) must be a 400 with ONE constant detail — never a 401, since
the frontend signs the user out on any 401 and a stale gift link must not
nuke an unrelated session. Clones test_google_only_auth.py's stub-mocking
skeleton.
"""

import asyncio
import unittest
from unittest.mock import MagicMock, patch

import auth_pb2
import grpc
from fastapi import HTTPException
from middleware import PUBLIC_PATHS
from routers import account as account_routes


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


PRO_GRANT_INVALID_DETAIL = "pro grant link is invalid or expired"


class TestProRedeemRoute(unittest.TestCase):
    """POST /pro/redeem: RPC passthrough + the 400 dead-token mapping."""

    def setUp(self):
        self.stub = MagicMock()
        p = patch.object(account_routes, "auth_stub", return_value=self.stub)
        p.start()
        self.addCleanup(p.stop)

    def test_success_maps_the_rpc_response(self):
        self.stub.RedeemProGrant.return_value = auth_pb2.RedeemProGrantResponse(
            user_id="u-1",
            user_email="giftee@example.com",
            plan="pro",
            plan_expires_at="2027-01-13T12:00:00+00:00",
        )
        resp = _run(account_routes.redeem_pro_grant({"token": "raw-token"}))
        self.assertEqual(resp, {
            "plan": "pro",
            "plan_expires_at": "2027-01-13T12:00:00+00:00",
            "user_email": "giftee@example.com",
        })
        self.stub.RedeemProGrant.assert_called_once()
        self.assertEqual(self.stub.RedeemProGrant.call_args[0][0].token, "raw-token")

    def test_unknown_token_is_400_with_constant_detail(self):
        self.stub.RedeemProGrant.side_effect = _FakeRpcError(
            grpc.StatusCode.UNAUTHENTICATED, PRO_GRANT_INVALID_DETAIL
        )
        with self.assertRaises(HTTPException) as cm:
            _run(account_routes.redeem_pro_grant({"token": "dead"}))
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(
            cm.exception.detail,
            {"detail": PRO_GRANT_INVALID_DETAIL, "api_version": "v1"},
        )

    def test_missing_token_is_require_field_400(self):
        self.stub.RedeemProGrant.side_effect = AssertionError("RPC must not be called")
        with self.assertRaises(HTTPException) as cm:
            _run(account_routes.redeem_pro_grant({}))
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(cm.exception.detail["detail"], "Missing required field: token")
        self.stub.RedeemProGrant.assert_not_called()

    def test_empty_token_forwards_and_maps_to_400(self):
        """require_field only rejects None — an empty token goes to the RPC
        and comes back as the same constant 400 (never a different shape)."""
        self.stub.RedeemProGrant.side_effect = _FakeRpcError(
            grpc.StatusCode.UNAUTHENTICATED, PRO_GRANT_INVALID_DETAIL
        )
        with self.assertRaises(HTTPException) as cm:
            _run(account_routes.redeem_pro_grant({"token": ""}))
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(cm.exception.detail["detail"], PRO_GRANT_INVALID_DETAIL)

    def test_upstream_outage_is_503_via_shared_handler(self):
        self.stub.RedeemProGrant.side_effect = _FakeRpcError(
            grpc.StatusCode.UNAVAILABLE, "auth down"
        )
        with self.assertRaises(HTTPException) as cm:
            _run(account_routes.redeem_pro_grant({"token": "raw-token"}))
        self.assertEqual(cm.exception.status_code, 503)


class TestProRedeemIsPublic(unittest.TestCase):
    """The route must stay reachable without a bearer session."""

    def test_route_in_public_paths(self):
        self.assertIn("/api/v1/account/pro/redeem", PUBLIC_PATHS)

    def test_route_registered_under_account_prefix(self):
        paths = {r.path for r in account_routes.router.routes}
        self.assertIn("/api/v1/account/pro/redeem", paths)


if __name__ == "__main__":
    unittest.main()
