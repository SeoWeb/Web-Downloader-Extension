"""Archive service configuration: JWT_SECRET production fail-fast.

Mirrors ``services/api-gateway/config.py`` and
``services/auth-service/config.py`` hygiene (deploy-pipeline-hardening D7/3.2,
spec "Production Secrets Have No Committed Defaults"): compose hands
archive-service the same JWT_SECRET the gateway and auth-service get, so it
must fail fast under ENVIRONMENT=production just like they do — previously
only the gateway checked anything and archive-service had no config module at
all. Kept free of gRPC/service imports so the check is unit-testable in
isolation.
"""

import os

ENVIRONMENT = "ENVIRONMENT"
JWT_SECRET = "JWT_SECRET"


class ConfigError(RuntimeError):
    """Raised when the configured environment is unsafe to boot."""


def get_environment() -> str:
    return os.environ.get(ENVIRONMENT, "development").strip().lower()


def is_production() -> bool:
    return get_environment() == "production"


def validate_prod_config(*, environment: str, jwt_secret: str | None) -> None:
    """Refuse unsafe production configurations.

    Delegates the JWT_SECRET rule to shared/jwt_utils.py (validate_jwt_secret)
    — the canonical check every consumer runs — and re-wraps its ConfigError
    as this module's own so callers only ever see archive-service's ConfigError.
    Non-production environments pass unvalidated (dev keeps working with
    compose defaults).

    The jwt_utils import is deliberately function-local (same rationale as the
    other services' config modules): a module-level import would run jwt_utils'
    import-time net during main.py's `from config import ...` — BEFORE
    enforce_startup_config() — turning the clean SystemExit into a raw
    traceback.
    """
    env = (environment or "").strip().lower()
    if env != "production":
        return

    try:
        from jwt_utils import validate_jwt_secret

        validate_jwt_secret(environment=env, jwt_secret=jwt_secret)
    except RuntimeError as exc:
        # RuntimeError, not ConfigError: the shared jwt_utils.ConfigError is a
        # different class, and the from-import above can itself raise it via
        # jwt_utils' import-time net before any local binding exists.
        raise ConfigError(str(exc)) from exc


def enforce_startup_config() -> None:
    """Validate the current process environment, failing fast (SystemExit)."""
    try:
        validate_prod_config(
            environment=os.environ.get(ENVIRONMENT, "development"),
            jwt_secret=os.environ.get(JWT_SECRET),
        )
    except ConfigError as exc:
        raise SystemExit(f"archive-service configuration error: {exc}") from exc
