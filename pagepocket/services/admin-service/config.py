"""Admin service configuration: production fail-fast checks.

Mirrors ``services/api-gateway/config.py`` hygiene (and share-service's
module layout). Kept free of FastAPI/SQLAlchemy imports so the checks are
unit-testable in isolation.

Two values matter:

- ``ADMIN_API_TOKEN`` — the bearer-style shared secret every
  ``/api/admin/*`` request must present in the ``X-Admin-Token`` header.
  REQUIRED in production (the compose overlay carries a ``${:?}`` guard
  too, so an unprovisioned render fails before the container even starts);
  in non-production environments an unset token simply means every admin
  route answers 401 (fail closed — the middleware never compares against
  an empty expected value).
- ``DB_URL`` — the SQLAlchemy URL for the shared MySQL server. The service
  owns NO tables: the URL only names a default schema for pymysql; every
  statement uses fully qualified ``auth_db.*`` / ``archive_db.*`` names
  and runs as the SELECT-only ``pagepocket_admin`` user.
"""

import os

ENVIRONMENT = "ENVIRONMENT"
ADMIN_API_TOKEN = "ADMIN_API_TOKEN"
DB_URL = "DB_URL"

# The development default baked into docker-compose.yml — a well-known
# secret must never guard a production admin dashboard, so production
# refuses it the same way shared/jwt_utils refuses the dev JWT secret.
DEV_ADMIN_TOKEN_DEFAULT = "dev-admin-token-change-me"


class ConfigError(RuntimeError):
    """Raised when the configured environment is unsafe to boot."""


def get_environment() -> str:
    return os.environ.get(ENVIRONMENT, "development").strip().lower()


def is_production() -> bool:
    return get_environment() == "production"


def admin_api_token(raw: str | None = None) -> str:
    """Read ADMIN_API_TOKEN — the X-Admin-Token shared secret.

    Empty when unset: callers treat that as "no token configured" and the
    middleware rejects every admin request (fail closed, never open).
    """
    source = os.environ.get(ADMIN_API_TOKEN) if raw is None else raw
    return (source or "").strip()


def validate_db_url(db_url: str | None) -> None:
    """Refuse to boot without a DB_URL in EVERY environment.

    Unlike the token (dev may legitimately run with everything 401ing),
    the service is useless — and would crash confusingly mid-request —
    without its read-only database connection, so a missing URL fails at
    startup with a clear message instead of a KeyError traceback.
    """
    if not db_url or not db_url.strip():
        raise ConfigError(
            "DB_URL must be set — admin-service needs a read-only connection "
            "to the shared MySQL server (auth_db/archive_db are queried with "
            "fully qualified schema names)"
        )


def validate_prod_config(
    *,
    environment: str,
    admin_api_token: str | None,
) -> None:
    """Refuse unsafe production configurations.

    Raises ConfigError when running with ENVIRONMENT=production while
    ADMIN_API_TOKEN is unset/blank (every admin route would 401 forever —
    a dead deployment) or is still the well-known development default (a
    committed default must never survive into prod — deployment-routing:
    Production Secrets Have No Committed Defaults). Non-production
    environments pass unvalidated (dev must keep working with compose
    defaults).
    """
    env = (environment or "").strip().lower()
    if env != "production":
        return

    if not admin_api_token or not admin_api_token.strip():
        raise ConfigError(
            "ADMIN_API_TOKEN must be set when ENVIRONMENT=production — refusing to boot "
            "without the admin dashboard's X-Admin-Token shared secret"
        )
    if admin_api_token.strip() == DEV_ADMIN_TOKEN_DEFAULT:
        raise ConfigError(
            "ADMIN_API_TOKEN is still the well-known development default; refusing to boot "
            "with ENVIRONMENT=production. Generate a real secret (e.g. openssl rand -hex 32) "
            "and set it in pagepocket/.env before deploying."
        )


def enforce_startup_config() -> None:
    """Validate the current process environment, failing fast (SystemExit)."""
    try:
        validate_db_url(os.environ.get(DB_URL))
        validate_prod_config(
            environment=os.environ.get(ENVIRONMENT, "development"),
            admin_api_token=os.environ.get(ADMIN_API_TOKEN),
        )
    except ConfigError as exc:
        raise SystemExit(f"admin-service configuration error: {exc}") from exc
