import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.logging_config import configure_logging
from app.middleware.body_limit import BodySizeLimitMiddleware
from app.middleware.large_body_gate import LargeBodyGateMiddleware
from app.middleware.request_filter import RequestFilterMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.services.storage_probe import probe_storage_writable

configure_logging()
logger = logging.getLogger(__name__)


def check_proxy_trust() -> None:
    """harden-login-security 3.3: behind nginx in production, TRUST_PROXY off
    keys every client by the proxy's address (shared rate-limit bucket) and
    breaks download_url's scheme — refuse to boot rather than degrade quietly."""
    if settings.environment.strip().lower() == "production" and not settings.trust_proxy:
        raise RuntimeError(
            "TRUST_PROXY must be true when ENVIRONMENT=production (the "
            "monolith runs behind nginx). Set TRUST_PROXY=true in server/.env."
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    logger.info("Server starting up...")

    check_proxy_trust()

    # Validate cloud archive config
    from app.services.archive_client import validate_config
    config_errors = validate_config()
    if config_errors:
        for err in config_errors:
            logger.error("Config error: %s", err)
        raise RuntimeError("Archive service config invalid: " + "; ".join(config_errors))

    # Validate auth service config (cloud identity binding)
    from app.services.auth_client import validate_config as validate_auth_config
    auth_errors = validate_auth_config()
    if auth_errors:
        for err in auth_errors:
            logger.error("Config error: %s", err)
        raise RuntimeError("Auth service config invalid: " + "; ".join(auth_errors))

    # Import models so Alembic/Auto-generate can discover them
    # Ensure storage root directory exists
    import os

    import app.models  # noqa: F401
    from app.db.database import async_session_factory, init_db
    os.makedirs(settings.storage_root, exist_ok=True)
    # Startup preflight (startup-resilience D1): a misconfigured host
    # (unwritable storage bind mount) must abort at boot with an
    # actionable message, not fail on the first user request.
    probe_storage_writable(settings.storage_root)
    # D10: keep Starlette's multipart spool files on the guarded storage
    # volume (docker-compose.yml sets TMPDIR to this path) so the disk guard
    # measures them and the periodic cleanup can reap stale .tmp files.
    tmp_dir = os.path.join(settings.storage_root, ".tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    logger.info("Temp spool directory: %s", tmp_dir)

    await init_db()

    # Run startup cleanup: stale sessions, expired sessions, orphaned keys/dirs
    from app.services.cleanup import cleanup_service
    try:
        async with async_session_factory() as db:
            try:
                await cleanup_service.run_startup_cleanup(db)
                await db.commit()
            except Exception:
                await db.rollback()
                logger.exception("Startup cleanup failed (non-fatal)")
    except Exception:
        logger.exception("Startup cleanup failed (non-fatal)")

    # Start periodic cleanup background task
    await cleanup_service.start_periodic_cleanup()

    yield

    # Shutdown: stop periodic cleanup
    await cleanup_service.stop_periodic_cleanup()
    logger.info("Server shutting down...")


app = FastAPI(
    title="Website Downloader Server",
    description="Server-side microservice for HTML merging, URL conversion, and ZIP assembly",
    version="1.0.0",
    lifespan=lifespan,
    # harden-prod-api-surface: no self-describing API map unless explicitly
    # enabled for local development (DOCS_ENABLED=true).
    docs_url="/docs" if settings.docs_enabled else None,
    redoc_url="/redoc" if settings.docs_enabled else None,
    openapi_url="/openapi.json" if settings.docs_enabled else None,
)

# Large-body concurrency gate — added FIRST so it is the innermost wrapper:
# oversized bodies are 413'd by the size limit below without taking a slot,
# and admitted large bodies hold a slot BEFORE FastAPI parses them.
app.add_middleware(LargeBodyGateMiddleware)

# Request body cap — 413 before any handler buffers an oversized body.
# Sits INSIDE CORS (its 413 still carries CORS headers).
app.add_middleware(BodySizeLimitMiddleware)

# CORS middleware - allow chrome-extension:// origins via regex
# (allow_origins treats entries as exact strings, not glob patterns,
# so chrome-extension://* would only match the literal asterisk)
# Additional configurable origins (e.g., for admin dashboards) from settings.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_origin_regex=settings.cors_extension_origin_regex,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "X-Content-Gzipped"],
)

# Security headers — strip Server header, add hardening headers
app.add_middleware(SecurityHeadersMiddleware)

# Request filtering — reject known bot-scan paths before any other processing
app.add_middleware(RequestFilterMiddleware)

# API routers
from app.api.routes import auth, cloud, download, health, html, resources, sessions

app.include_router(auth.router)
app.include_router(health.router)
app.include_router(sessions.router)
app.include_router(html.router)
app.include_router(resources.router)
app.include_router(download.router)
app.include_router(cloud.router)
