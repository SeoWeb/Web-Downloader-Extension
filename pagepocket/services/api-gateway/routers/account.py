"""Account REST routes (public — token-credentialed, no bearer session)."""

import os
import sys

import grpc
from fastapi import APIRouter, HTTPException
from starlette.concurrency import run_in_threadpool

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "shared", "proto_generated"))

import auth_pb2
from grpc_clients import auth_stub

from routers import handle_grpc_error, require_field

router = APIRouter(prefix="/api/v1/account", tags=["account"])

# pro-gift-links: ONE constant body for every dead-token mode (unknown /
# expired / already used / user gone) — byte-for-byte the detail the
# auth-service's UNAUTHENTICATED refusal carries, and replay probing learns
# nothing (256-bit random tokens). Never a 401: the frontend signs the user
# out on any 401, and a stale gift link must not nuke an unrelated session.
PRO_GRANT_INVALID_MESSAGE = "pro grant link is invalid or expired"


@router.post("/pro/redeem")
async def redeem_pro_grant(body: dict):
    """Redeem a free-Pro-month gift link (pro-gift-links).

    Public: the caller authenticates by holding the emailed raw token, not a
    session — the gift activates Pro instantly on click, no sign-in. The
    gateway forwards the token to the auth-service's RedeemProGrant RPC,
    which atomically claims the link and stamps the 30-day Pro window.
    A dead token (unknown / expired / already used) is a 400 with the one
    constant detail below; the success body carries the plan, the RFC3339
    UTC expiry and the user's email for the success page greeting.
    """
    token = require_field(body, "token")
    try:
        resp = await run_in_threadpool(
            auth_stub().RedeemProGrant,
            auth_pb2.RedeemProGrantRequest(token=token),
            timeout=30,
        )
    except grpc.RpcError as e:
        if e.code() == grpc.StatusCode.UNAUTHENTICATED:
            raise HTTPException(
                status_code=400,
                detail={"detail": PRO_GRANT_INVALID_MESSAGE, "api_version": "v1"},
            ) from e
        handle_grpc_error(e)
    return {
        "plan": resp.plan,
        "plan_expires_at": resp.plan_expires_at,
        "user_email": resp.user_email,
    }
