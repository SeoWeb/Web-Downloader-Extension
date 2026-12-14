"""JWT authentication middleware for FastAPI."""

import os
import sys

from asset_tokens import ASSET_TOKEN_PATH_RE, verify_asset_token
from config import asset_token_secret
from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from token_version import version_cache

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "shared"))

from jwt_utils import verify_access_token

PUBLIC_PATHS = {
    "/api/v1/auth/register",
    "/api/v1/auth/login",
    "/api/v1/auth/google",
    "/api/v1/auth/refresh",
    # server-side-session-revocation: both routes do their own credential
    # handling (logout accepts a refresh token when the access token has
    # expired; session reports state instead of rejecting).
    "/api/v1/auth/logout",
    "/api/v1/auth/session",
    # forgot-password flow: the caller has no session (they lost the
    # password) — forgot authenticates by knowing the email, reset by
    # holding the single-use emailed token.
    "/api/v1/auth/password/forgot",
    "/api/v1/auth/password/reset",
    # pro-gift-links: redemption authenticates by holding the single-use
    # emailed gift token — activating Pro must work with no sign-in.
    "/api/v1/account/pro/redeem",
    "/api/v1/health",
}


def _unauthorized():
    return JSONResponse(
        status_code=401,
        content={"detail": "Invalid token", "api_version": "v1"},
    )


async def token_version_is_current(user_id: str, ver) -> bool:
    """Whether a token's `ver` claim matches the user's current version.

    A missing/non-integer `ver` never validates (ver-less tokens issued before
    the revocation rollout recover through the silent-refresh flow). A failed
    lookup with nothing cached FAILS OPEN (see token_version.py).
    """
    if isinstance(ver, bool) or not isinstance(ver, int):
        return False
    current = await run_in_threadpool(version_cache.current_version, user_id)
    return current is None or current == ver


async def verify_bearer_token(token: str) -> dict | None:
    """Signature + expiry + current token version. The ONE verification
    helper shared by the auth middleware and GET /auth/session."""
    payload = verify_access_token(token)
    if payload is None or not payload.get("sub"):
        return None
    if not await token_version_is_current(payload["sub"], payload.get("ver")):
        return None
    return payload


async def _asset_token_user_id(request: Request) -> str | None:
    """User id embedded in a valid path asset token, or None.

    Matches ONLY the archive file route carrying the token segment
    (`/f/at/{token}/{rest}`); any other path — and any invalid token,
    including with the feature disabled (empty ASSET_TOKEN_SECRET) —
    returns None so the caller falls through to the normal 401.
    """
    match = ASSET_TOKEN_PATH_RE.match(request.url.path)
    if match is None:
        return None
    claims = verify_asset_token(
        match.group("tok"),
        page_id=match.group("page"),
        secret=asset_token_secret(),
    )
    if claims is None:
        return None
    user_id, ver = claims
    # The token is bound to the session version it was minted under: after
    # logout / password change the owner's old asset URLs stop working.
    if not await token_version_is_current(user_id, ver):
        return None
    return user_id


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        # Allow CORS preflight requests
        if request.method == "OPTIONS":
            return await call_next(request)

        # Allow public paths
        if path in PUBLIC_PATHS:
            return await call_next(request)

        # Allow public share validation
        if path.startswith("/api/v1/share/public/"):
            return await call_next(request)

        # Require Authorization header
        auth = request.headers.get("Authorization")
        if not auth or not auth.startswith("Bearer "):
            # Fix E: with NO Authorization header at all, the archive FILE
            # route accepts a signed asset token embedded in the path as the
            # credential — the sandboxed viewer iframe runs on an opaque
            # origin, so its CORS-mode subresource loads (crossorigin tags,
            # webfonts) cannot carry cookies and would otherwise all 401.
            # The BFF mints the token; this side only validates. Any failure
            # (wrong page binding, expired, tampered, feature disabled)
            # falls through to the normal 401; Bearer-present requests never
            # enter this branch and never look at `at`.
            if not auth:
                asset_user_id = await _asset_token_user_id(request)
                if asset_user_id is not None:
                    request.state.user_id = asset_user_id
                    return await call_next(request)
            return _unauthorized()

        token = auth[7:]
        payload = await verify_bearer_token(token)
        if payload is None:
            return _unauthorized()

        request.state.user_id = payload["sub"]
        request.state.email = payload.get("email", "")
        request.state.plan = payload.get("plan", "free")

        return await call_next(request)
