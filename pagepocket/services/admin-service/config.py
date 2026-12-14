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
  and runs as the ``pagepocket_admin`` user (SELECT-only on four tables,
  plus SELECT/INSERT/UPDATE on ``auth_db.migration_tokens`` for one-time
  Google migration links).
- ``MIGRATION_URL_BASE`` — scheme+host the one-time migration links point
  at (``<base>/migrate?token=...``). OPTIONAL with a production default
  (https://app.pagepocket.app); like the token it is stripped, and a
  trailing slash is normalized away so the route always joins cleanly.
- ``PRO_URL_BASE`` — scheme+host the one-time free-Pro-month gift links
  point at (``<base>/pro?token=...``). OPTIONAL with the same production
  default and the same strip/slash normalization (mirror of
  ``MIGRATION_URL_BASE``).

Mail inbox (admin-mail-inbox — Cloudflare-native):

- ``MAIL_INGEST_TOKEN`` — the shared secret the Cloudflare Email Worker
  must present in the ``X-Mail-Ingest-Token`` header on POST
  ``/api/admin/mail/ingest``. REQUIRED in production (compose ``${:?}``
  guard); unset in dev means every ingest request 401s (fail closed —
  the route never compares against an empty expected value).
- ``SMTP_HOST`` — the SMTP submission host outbound admin mail is sent
  through DIRECTLY (no relay worker): Cloudflare Email Service
  (smtp.mx.cloudflare.net), the same credentials auth-service's mailer
  already uses. REQUIRED in production (compose ``${:?}`` guard);
  absent in dev, the send route answers 503 ("mail sending not
  configured") instead of failing. The remaining mailer keys
  (SMTP_PORT/SMTP_USER/SMTP_PASSWORD/SMTP_TIMEOUT_SECS/SMTP_STARTTLS)
  are read by the service-local ``mailer.py`` straight from the
  environment, mirroring ``shared/mailer.py``.
- ``MAIL_FROM`` — From address (or full ``From:`` header) admin replies
  carry. OPTIONAL with a safe default (hello@pagepocket.app); a bare
  address is wrapped with the "PagePocket" display name (the mailer's
  formataddr), a value that already contains ``<`` is used verbatim.
"""

import os

ENVIRONMENT = "ENVIRONMENT"
ADMIN_API_TOKEN = "ADMIN_API_TOKEN"
DB_URL = "DB_URL"
MIGRATION_URL_BASE = "MIGRATION_URL_BASE"
PRO_URL_BASE = "PRO_URL_BASE"
MAIL_INGEST_TOKEN = "MAIL_INGEST_TOKEN"
SMTP_HOST = "SMTP_HOST"
MAIL_FROM = "MAIL_FROM"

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


# Where one-time migration links send the user (no trailing slash; the
# route appends "/migrate?token=..."). Deliberately NOT fail-fast: there is
# a safe production default, and a wrong value only mislabels links — the
# same "dev keeps working" stance as the token outside production.
MIGRATION_URL_BASE_DEFAULT = "https://app.pagepocket.app"


def migration_url_base(raw: str | None = None) -> str:
    """Read MIGRATION_URL_BASE, stripped and slash-normalized, or the default.

    Blank/unset -> the production default (app.pagepocket.app, where the
    auth-service serves /migrate). A raw argument overrides env (tests).
    """
    source = os.environ.get(MIGRATION_URL_BASE) if raw is None else raw
    return ((source or "").strip().rstrip("/")) or MIGRATION_URL_BASE_DEFAULT


# Where one-time free-Pro-month gift links send the user (no trailing
# slash; the route appends "/pro?token=..."). Same stance as the migration
# base above: safe production default, NOT fail-fast, trailing slash
# normalized away so the route always joins cleanly.
PRO_URL_BASE_DEFAULT = "https://app.pagepocket.app"


def pro_url_base(raw: str | None = None) -> str:
    """Read PRO_URL_BASE, stripped and slash-normalized, or the default.

    Blank/unset -> the production default (app.pagepocket.app, where the
    gateway serves /pro for redemption). A raw argument overrides env
    (tests).
    """
    source = os.environ.get(PRO_URL_BASE) if raw is None else raw
    return ((source or "").strip().rstrip("/")) or PRO_URL_BASE_DEFAULT


def mail_ingest_token(raw: str | None = None) -> str:
    """Read MAIL_INGEST_TOKEN — the X-Mail-Ingest-Token shared secret the
    Cloudflare Email Worker must present on POST /api/admin/mail/ingest.

    Empty when unset: callers treat that as "no ingest access configured"
    and the ingest route rejects every request (fail closed, never open —
    an empty header must never match an empty secret). The prod overlay
    carries a ``${MAIL_INGEST_TOKEN:?}`` guard too, so an unprovisioned
    production render fails before the container starts.
    """
    source = os.environ.get(MAIL_INGEST_TOKEN) if raw is None else raw
    return (source or "").strip()


def smtp_host(raw: str | None = None) -> str:
    """Read SMTP_HOST — the SMTP submission host outbound admin mail is
    sent through DIRECTLY (Cloudflare Email Service smtp.mx.cloudflare.net
    in this deployment; the same keys auth-service's mailer reads).

    Empty when unset: the send route answers 503 ("mail sending not
    configured") — dev keeps working without SMTP configured. Required
    in production by the compose ``${:?}`` guard.
    """
    source = os.environ.get(SMTP_HOST) if raw is None else raw
    return (source or "").strip()


# The inbox's own address — what admin replies send From unless MAIL_FROM
# says otherwise.
MAIL_FROM_DEFAULT = "hello@pagepocket.app"


def mail_from(raw: str | None = None) -> str:
    """Read MAIL_FROM — the From ADDRESS outbound admin mail uses.

    Blank/unset -> the default address (hello@pagepocket.app). A raw
    argument overrides env (tests). NOTE: MAIL_FROM is shared with the
    auth-service SMTP mailer (fix-register-user-enumeration) — one .env
    key deliberately feeds both From addresses. The ``From:`` HEADER
    (display-name wrapping / verbatim override) is built by the service
    mailer's ``_from_header`` — the auth-service formataddr convention.
    """
    source = os.environ.get(MAIL_FROM) if raw is None else raw
    return (source or "").strip() or MAIL_FROM_DEFAULT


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
