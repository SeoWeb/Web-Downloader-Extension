"""Admin service entry point: read-only admin data API (admin dashboard).

A tiny FastAPI service (the only HTTP service besides the api-gateway):
nginx proxies admin.pagepocket.app to 127.0.0.1:8091 on the host, so the
admin dashboard is same-origin and there is deliberately NO CORS. Every
``/api/admin/*`` route requires the shared secret in the ``X-Admin-Token``
header, compared with hmac.compare_digest (constant-time — header values
must never be compared with ``==``). ``/healthz`` is UNAUTHENTICATED: the
compose healthcheck and operators probe it from inside the host/container,
and it must never leak or depend on the token.
"""

import hashlib
import hmac
import logging
import os
import secrets
import sys
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

# Make `python main.py` work from a repo checkout (pagepocket/shared next to
# services/) and keep working in the container, where PYTHONPATH already
# points at /app/shared. Idempotent: nonexistent entries are harmless.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared", "proto_generated"))

# Fail fast BEFORE building the app: a clean configuration error beats a
# KeyError traceback at first request (same pattern as the api-gateway).
from config import (
    DEV_ADMIN_TOKEN_DEFAULT,
    admin_api_token,
    enforce_startup_config,
    migration_url_base,
)
from logging_config import configure_logging
from queries import (
    fetch_user_detail,
    fetch_user_pages,
    fetch_users_overview,
    get_admin_engine,
    insert_migration_token,
    invalidate_pending_migration_tokens,
    user_email,
    user_exists,
    utc_iso,
)

enforce_startup_config()
configure_logging()

ADMIN_TOKEN_HEADER = "X-Admin-Token"
ADMIN_PREFIX = "/api/admin/"
PORT = 8091


def _token_matches(provided: str, expected: str) -> bool:
    """Constant-time comparison, failing closed on either side being empty.

    An unset/empty expected token means "no admin access configured": the
    middleware must never let an empty header match an empty secret.
    """
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def create_app(engine=None, expected_token: str | None = None) -> FastAPI:
    """Build the FastAPI app.

    ``engine``/``expected_token`` are injectable for tests; production
    boots resolve them from the environment (DB_URL / ADMIN_API_TOKEN).
    """
    resolved_engine = engine if engine is not None else None

    def _engine():
        # Lazily (re)build from env so importing main.py never opens a DB
        # connection; create_engine itself is lazy, this just caches it.
        nonlocal resolved_engine
        if resolved_engine is None:
            resolved_engine = get_admin_engine()
        return resolved_engine

    def _expected_token() -> str:
        if expected_token is not None:
            return expected_token
        return admin_api_token()

    app = FastAPI(
        title="PagePocket Admin API",
        version="v1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,  # read-only surface = the routes below; no schema publishing
    )

    @app.middleware("http")
    async def admin_token_guard(request, call_next):
        """401 {"detail":"unauthorized"} for /api/admin/* without the secret.

        /healthz stays public (compose healthcheck + operator probes); the
        OpenAPI docs routes are disabled above so the surface is exactly
        the three read routes + the one write route (migration-link) plus
        health.
        """
        if request.url.path.startswith(ADMIN_PREFIX):
            provided = request.headers.get(ADMIN_TOKEN_HEADER, "")
            if not _token_matches(provided, _expected_token()):
                return JSONResponse(status_code=401, content={"detail": "unauthorized"})
        return await call_next(request)

    @app.get("/api/admin/users")
    def list_users():
        return {
            "users": fetch_users_overview(_engine()),
            "generated_at": utc_iso(datetime.now(UTC)),
        }

    @app.get("/api/admin/users/{user_id}")
    def user_detail(user_id: str):
        detail = fetch_user_detail(_engine(), user_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="not found")
        return detail

    @app.get("/api/admin/users/{user_id}/pages")
    def user_pages(user_id: str):
        engine = _engine()
        if not user_exists(engine, user_id):
            raise HTTPException(status_code=404, detail="not found")
        pages = fetch_user_pages(engine, user_id)
        return {"pages": pages, "count": len(pages)}

    # One-time Google migration link (google-only-auth): the ONLY write the
    # admin API exposes. Raw token is generated here, returned in the URL,
    # and never persisted — the DB keeps only its sha256 hexdigest. The
    # middleware above already required X-Admin-Token for this path.
    @app.post("/api/admin/users/{user_id}/migration-link")
    def create_migration_link(user_id: str):
        engine = _engine()
        if not user_exists(engine, user_id):
            raise HTTPException(status_code=404, detail="user not found")
        raw = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        # DB stores naive UTC; the response carries the Z-suffixed ISO form.
        expires = (datetime.now(UTC) + timedelta(days=30)).astimezone(UTC)
        # Single active token per user: expire any still-unclaimed link
        # FIRST, then insert the new one (each helper commits; worst case
        # between the two is "no active link", never two).
        invalidate_pending_migration_tokens(engine, user_id)
        insert_migration_token(
            engine,
            user_id,
            token_hash,
            expires,
            token_id=str(uuid.uuid4()),  # id column convention: refresh_tokens/migration_tokens default
        )
        return {
            "url": f"{migration_url_base()}/migrate?token={raw}",
            "expires_at": utc_iso(expires),
            "user_email": user_email(engine, user_id),
        }

    @app.get("/healthz")
    def healthz():
        # Unauthenticated liveness only — no DB probe (a DB blip must not
        # flap the container health; the routes themselves surface DB
        # errors to nginx/logs).
        return {"status": "ok", "service": "admin-service"}

    return app


# Dev-boot safety net (production is enforced by enforce_startup_config +
# the compose ${ADMIN_API_TOKEN:?} guard): warn loudly when the well-known
# dev default is what guards a running admin API.
if admin_api_token() == DEV_ADMIN_TOKEN_DEFAULT:
    logging.getLogger(__name__).warning(
        "ADMIN_API_TOKEN is the well-known development default — the admin "
        "API is protected only by a public value until a real secret is set"
    )

app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
