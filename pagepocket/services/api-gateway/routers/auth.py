"""Auth REST routes."""

import os
import sys

import grpc
from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from token_version import version_cache

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "shared", "proto_generated"))

import auth_pb2
from config import password_auth_disabled
from grpc_clients import auth_stub
from jwt_utils import verify_access_token
from middleware import verify_bearer_token

from routers import handle_grpc_error, require_field

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

# fix-register-user-enumeration D7: ONE constant body for every successful
# registration — new and duplicate emails are indistinguishable.
REGISTER_GENERIC_MESSAGE = (
    "If this email is new, we've created your account. Sign in to continue."
)

# google-only-auth: the honest answer for a stale client hitting /register
# while password auth is hard-cut server-wide. Byte-for-byte the same detail
# the auth-service's PERMISSION_DENIED guard carries (handle_grpc_error maps
# that to 403 too), so gateway-side and servicer-side refusals are
# indistinguishable.
REGISTER_DISABLED_MESSAGE = "registration is disabled; use Google sign-in"

# forgot-password: ONE constant body for every email — known and unknown
# addresses are indistinguishable (anti-enumeration), and no tokens are
# ever issued here.
FORGOT_GENERIC_MESSAGE = (
    "If that address exists, we've sent password reset instructions."
)

# Every dead-token mode (unknown / expired / already used) gets this one
# generic message — replay probing learns nothing.
RESET_INVALID_MESSAGE = "This reset link is invalid or has expired"


def _bearer_token(request: Request) -> str | None:
    auth = request.headers.get("Authorization") or ""
    return auth[7:] if auth.startswith("Bearer ") and len(auth) > 7 else None


def _unauthorized() -> HTTPException:
    return HTTPException(status_code=401, detail={"detail": "Invalid token", "api_version": "v1"})


@router.post("/register")
async def register(body: dict):
    # google-only-auth: gateway-side enforcement so stale clients get an
    # honest 403 without burning an RPC round-trip; the servicer's own
    # PERMISSION_DENIED guard remains the authoritative backstop. The
    # constant detail mirrors the servicer's exactly.
    if password_auth_disabled():
        raise HTTPException(
            status_code=403,
            detail={"detail": REGISTER_DISABLED_MESSAGE, "api_version": "v1"},
        )
    email = require_field(body, "email")
    password = require_field(body, "password")
    name = require_field(body, "name")
    try:
        await run_in_threadpool(
            auth_stub().Register,
            auth_pb2.RegisterRequest(
                email=email,
                password=password,
                name=name,
            ),
            timeout=30,
        )
    except grpc.RpcError as e:
        handle_grpc_error(e)
    # Same status + body for new and existing emails; never any tokens.
    return JSONResponse(status_code=202, content={"message": REGISTER_GENERIC_MESSAGE})


@router.post("/login")
async def login(body: dict):
    email = require_field(body, "email")
    password = require_field(body, "password")
    try:
        resp = await run_in_threadpool(
            auth_stub().Login,
            auth_pb2.LoginRequest(
                email=email,
                password=password,
            ),
            timeout=30,
        )
    except grpc.RpcError as e:
        handle_grpc_error(e)
    return {
        "access_token": resp.access_token,
        "refresh_token": resp.refresh_token,
        "expires_at": resp.expires_at,
        "user": {
            "id": resp.user.id,
            "email": resp.user.email,
            "name": resp.user.name,
            "plan": resp.user.plan,
            "is_verified": resp.user.is_verified,
            "created_at": resp.user.created_at,
        },
    }


@router.post("/google")
async def google(body: dict):
    """Google sign-in (easier-auth): the extension runs the PKCE
    launchWebAuthFlow and posts {code, code_verifier, redirect_uri}; the
    auth service exchanges the code server-side, verifies the ID token and
    issues the normal token pair. UNAUTHENTICATED from the service (invalid
    code, unverifiable token, Google outage) maps to 401 via the shared
    handler — no Google internals leak to the client.

    google-only-auth: an optional `migration_token` (admin-issued one-time
    account-migration link) is passed through verbatim — its presence
    switches the auth service into redemption mode (attach the Google
    identity to the link's existing account). FAILED_PRECONDITION from a
    dead/conflicting link maps to 403 via the shared handler."""
    code = require_field(body, "code")
    code_verifier = require_field(body, "code_verifier")
    redirect_uri = require_field(body, "redirect_uri")
    migration_token = body.get("migration_token") or ""
    if not isinstance(migration_token, str):
        migration_token = ""
    try:
        resp = await run_in_threadpool(
            auth_stub().GoogleAuth,
            auth_pb2.GoogleAuthRequest(
                code=code,
                code_verifier=code_verifier,
                redirect_uri=redirect_uri,
                migration_token=migration_token,
            ),
            timeout=30,
        )
    except grpc.RpcError as e:
        handle_grpc_error(e)
    return {
        "access_token": resp.access_token,
        "refresh_token": resp.refresh_token,
        "expires_at": resp.expires_at,
        "user": {
            "id": resp.user.id,
            "email": resp.user.email,
            "name": resp.user.name,
            "plan": resp.user.plan,
            "is_verified": resp.user.is_verified,
            "created_at": resp.user.created_at,
        },
        # True when this sign-in removed an unverified password login: the
        # frontend shows a one-time notice.
        "password_login_removed": resp.password_login_removed,
    }


@router.post("/refresh")
async def refresh(body: dict):
    refresh_token = require_field(body, "refresh_token")
    try:
        resp = await run_in_threadpool(
            auth_stub().Refresh,
            auth_pb2.RefreshRequest(
                refresh_token=refresh_token,
            ),
            timeout=30,
        )
    except grpc.RpcError as e:
        handle_grpc_error(e)
    return {
        "access_token": resp.access_token,
        "refresh_token": resp.refresh_token,
        "expires_at": resp.expires_at,
    }


@router.post("/logout")
async def logout(request: Request):
    """Revoke every session for the caller (server-side-session-revocation).

    Public path (exempt from the bearer middleware) because an expired access
    token must not block revocation; the handler demands a credential itself:
    a signature-valid bearer, or a `refresh_token` in the JSON body.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — empty / non-JSON body is fine
        body = {}
    refresh_token = body.get("refresh_token") if isinstance(body, dict) else None
    if not isinstance(refresh_token, str):
        refresh_token = ""

    user_id = ""
    bearer = _bearer_token(request)
    if bearer:
        # Signature + expiry only: a stale version still identifies the owner.
        payload = verify_access_token(bearer)
        if payload and payload.get("sub"):
            user_id = payload["sub"]
    if not user_id and not refresh_token:
        raise _unauthorized()

    try:
        await run_in_threadpool(
            auth_stub().Logout,
            auth_pb2.LogoutRequest(user_id=user_id, refresh_token=refresh_token),
            timeout=30,
        )
    except grpc.RpcError as e:
        handle_grpc_error(e)
    if user_id:
        version_cache.invalidate(user_id)
    return {"success": True}


@router.get("/session")
async def session_status(request: Request):
    """Report (never enforce) whether the bearer is a verified, current
    session: signature, expiry and token version — the same helper the auth
    middleware uses."""
    token = _bearer_token(request)
    payload = await verify_bearer_token(token) if token else None
    if payload is None:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "user": {
            "id": payload["sub"],
            "email": payload.get("email", ""),
            "plan": payload.get("plan", "free"),
        },
    }


@router.post("/password")
async def change_password(request: Request, body: dict):
    current_password = require_field(body, "current_password")
    new_password = require_field(body, "new_password")
    user_id = request.state.user_id
    try:
        resp = await run_in_threadpool(
            auth_stub().ChangePassword,
            auth_pb2.ChangePasswordRequest(
                user_id=user_id,
                current_password=current_password,
                new_password=new_password,
            ),
            timeout=30,
        )
    except grpc.RpcError as e:
        code = e.code()
        # Wrong current password is 400, NEVER 401: the frontend signs the
        # user out on any 401, and a form typo must not nuke the session.
        if code == grpc.StatusCode.UNAUTHENTICATED:
            raise HTTPException(
                status_code=400,
                detail={"detail": "Current password is incorrect", "api_version": "v1"},
            ) from e
        if code == grpc.StatusCode.FAILED_PRECONDITION:
            raise HTTPException(
                status_code=409,
                detail={"detail": "This account has no password to change", "api_version": "v1"},
            ) from e
        handle_grpc_error(e)
    version_cache.invalidate(user_id)
    return {
        "access_token": resp.access_token,
        "refresh_token": resp.refresh_token,
        "expires_at": resp.expires_at,
    }


@router.post("/password/forgot")
async def forgot_password(body: dict):
    """Queue a password-reset email (forgot-password flow).

    Public: the caller lost their password. The gateway forwards the email
    and answers with the constant 202 below — known and unknown emails are
    indistinguishable (the auth service enforces the same contract RPC-side),
    and no tokens are issued.
    """
    email = require_field(body, "email")
    try:
        await run_in_threadpool(
            auth_stub().ForgotPassword,
            auth_pb2.ForgotPasswordRequest(email=email),
            timeout=30,
        )
    except grpc.RpcError as e:
        handle_grpc_error(e)
    # Same status + body for new and existing emails; never any tokens.
    return JSONResponse(status_code=202, content={"message": FORGOT_GENERIC_MESSAGE})


@router.post("/password/reset")
async def reset_password(body: dict):
    """Consume a reset token and set the new password (forgot-password flow).

    Public: the caller authenticates with the emailed token, not a session.
    An invalid, expired or already-used token is a 400 (never a 401 — the
    frontend signs the user out on any 401, and a stale link must not nuke
    an unrelated session)."""
    token = require_field(body, "token")
    new_password = require_field(body, "new_password")
    try:
        await run_in_threadpool(
            auth_stub().ResetPassword,
            auth_pb2.ResetPasswordRequest(token=token, new_password=new_password),
            timeout=30,
        )
    except grpc.RpcError as e:
        code = e.code()
        if code == grpc.StatusCode.UNAUTHENTICATED:
            raise HTTPException(
                status_code=400,
                detail={"detail": RESET_INVALID_MESSAGE, "api_version": "v1"},
            ) from e
        handle_grpc_error(e)
    return {"success": True}
