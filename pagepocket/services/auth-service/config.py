"""Auth service configuration: Google sign-in credentials + prod fail-fast.

Kept free of gRPC imports so the checks are unit-testable in isolation —
same pattern as the api-gateway's config module (easier-auth D7): the Google
OAuth client credentials are REQUIRED in production and optional (warn)
elsewhere, where GoogleAuth rejects sign-in attempts with the generic
unauthenticated error and password login is unaffected.
"""

import logging
import os

logger = logging.getLogger(__name__)

ENVIRONMENT = "ENVIRONMENT"
JWT_SECRET = "JWT_SECRET"
GOOGLE_CLIENT_ID = "GOOGLE_CLIENT_ID"
GOOGLE_CLIENT_SECRET = "GOOGLE_CLIENT_SECRET"
PASSWORD_AUTH_DISABLED = "PASSWORD_AUTH_DISABLED"

# google-only-auth: truthy set for the PASSWORD_AUTH_DISABLED flag (case-
# insensitive). Unset/empty/any other value = password auth ENABLED, so
# existing deployments and tests are unaffected until compose flips it on.
_TRUTHY_FLAGS = {"1", "true", "yes", "on"}


class ConfigError(RuntimeError):
    """Raised when the configured environment is unsafe to boot."""


def get_environment() -> str:
    return os.environ.get(ENVIRONMENT, "development").strip().lower()


def is_production() -> bool:
    return get_environment() == "production"


def validate_prod_config(
    *,
    environment: str,
    jwt_secret: str | None,
    google_client_id: str | None,
    google_client_secret: str | None,
) -> None:
    """Refuse unsafe production configurations.

    Raises ConfigError when running with ENVIRONMENT=production while JWT_SECRET
    is unset or still the well-known development default (D7/3.2 — the rule is
    canonical in shared/jwt_utils.py so EVERY consumer enforces it; auth-service
    signs the tokens it issues, so it must never run on the public dev
    default), or while the Google OAuth client credentials are unset or blank —
    GoogleAuth could never succeed and the endpoint would be a dead 401
    surface. Non-production environments pass unvalidated (dev keeps working
    with compose defaults; GoogleAuth just rejects sign-ins and logs a
    warning).

    The jwt_utils import is deliberately function-local (same rationale as the
    api-gateway's config module): a module-level import would run jwt_utils'
    import-time net during main.py's `from config import ...` — BEFORE
    enforce_startup_config() — turning the clean SystemExit into a raw
    traceback. The shared error is re-wrapped as this module's ConfigError.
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

    for name, value in (
        (GOOGLE_CLIENT_ID, google_client_id),
        (GOOGLE_CLIENT_SECRET, google_client_secret),
    ):
        if not value or not value.strip():
            raise ConfigError(
                f"{name} must be set when ENVIRONMENT=production — refusing to boot "
                "without the Google sign-in credentials"
            )


def app_base_url() -> str:
    """Public web-app origin used for the sign-in link in notification emails."""
    return (os.environ.get("PUBLIC_APP_URL") or "https://pagepocket.app").strip().rstrip("/")


def google_credentials() -> tuple[str, str]:
    """Read the Google OAuth client credentials from the environment.

    Returns blank strings when unset — callers treat that as
    "Google sign-in not configured" and fail closed.
    """
    return (
        (os.environ.get(GOOGLE_CLIENT_ID) or "").strip(),
        (os.environ.get(GOOGLE_CLIENT_SECRET) or "").strip(),
    )


def password_auth_disabled() -> bool:
    """Read the google-only-auth feature flag from the environment.

    PASSWORD_AUTH_DISABLED ("1/true/yes/on", case-insensitive) hard-cuts
    password auth server-wide: Register/Login are refused, ForgotPassword
    is a silent no-op and ResetPassword always fails. Unset (or any other
    value) keeps password auth ENABLED — existing behavior and tests are
    unaffected. Compose sets it to "true" deliberately (hard cut); setting
    the compose value to "false" is the documented rollback. Read at call
    time (never cached) so tests can flip it per-case.
    """
    return (os.environ.get(PASSWORD_AUTH_DISABLED) or "").strip().lower() in _TRUTHY_FLAGS


def warn_if_google_signin_disabled() -> None:
    """Dev-only convenience alarm: GoogleAuth is dead weight until configured."""
    if not is_production() and not all(google_credentials()):
        logger.warning(
            "GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET not set — GoogleAuth rejects "
            "sign-in attempts until configured (password login is unaffected)"
        )


def enforce_startup_config() -> None:
    """Validate the current process environment, failing fast (SystemExit)."""
    try:
        validate_prod_config(
            environment=os.environ.get(ENVIRONMENT, "development"),
            jwt_secret=os.environ.get(JWT_SECRET),
            google_client_id=os.environ.get(GOOGLE_CLIENT_ID),
            google_client_secret=os.environ.get(GOOGLE_CLIENT_SECRET),
        )
    except ConfigError as exc:
        raise SystemExit(f"auth-service configuration error: {exc}") from exc
