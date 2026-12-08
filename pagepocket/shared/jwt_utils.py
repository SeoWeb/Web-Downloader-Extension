"""JWT utility functions for HS256 access/refresh token management.

Also owns the SHARED JWT_SECRET production fail-fast (deploy-pipeline-hardening
D7/3.2, spec "Production Secrets Have No Committed Defaults"): every service
that consumes JWT_SECRET — api-gateway, auth-service, archive-service — must
refuse to boot with ENVIRONMENT=production while the secret is unset or still
the well-known development default. The rule used to live only in the
api-gateway's config module; it is canonical here so every consumer enforces
it. Services call validate_jwt_secret() from their own config modules (which
keeps their clean "<service> configuration error:" SystemExit messages), and
the import-time net below additionally catches any consumer that imports this
module without going through its config step.
"""

import hashlib
import os
import secrets
import time

import jwt

# Env-var names (the module global JWT_SECRET below is the secret VALUE, as
# before — tests patch it directly).
ENVIRONMENT = "ENVIRONMENT"
JWT_SECRET_ENV = "JWT_SECRET"

# The development default baked into docker-compose.yml — must never reach
# production. (Canonical home of the constant that used to live in
# services/api-gateway/config.py.)
DEV_JWT_SECRET_DEFAULT = "dev-secret-change-me"

ACCESS_TOKEN_EXPIRY = 1 * 3600  # 1 hour — short-lived; clients refresh on 401
REFRESH_TOKEN_EXPIRY = 30 * 24 * 3600  # 30 days


class ConfigError(RuntimeError):
    """Raised when the configured environment is unsafe to boot."""


def validate_jwt_secret(*, environment: str, jwt_secret: str | None) -> None:
    """Refuse unsafe production JWT configurations (shared fail-fast, D7).

    Raises ConfigError when running with ENVIRONMENT=production while
    JWT_SECRET is unset/blank or still the well-known development default —
    either way tokens would be unsigned-by-nothing or signed with a public
    constant. Non-production environments pass unvalidated (dev must keep
    working with compose defaults). Matching is case/space-tolerant on the
    environment value and strips the secret before the default comparison —
    identical to the api-gateway's original check this was extracted from.
    """
    env = (environment or "").strip().lower()
    if env != "production":
        return

    if not jwt_secret or not jwt_secret.strip():
        raise ConfigError(
            "JWT_SECRET must be set when ENVIRONMENT=production — refusing to boot "
            "with a missing signing secret"
        )
    if jwt_secret.strip() == DEV_JWT_SECRET_DEFAULT:
        raise ConfigError(
            "JWT_SECRET is still the well-known development default; refusing to boot "
            "with ENVIRONMENT=production. Generate a real secret before deploying."
        )


# D7/3.2 import-time net: ANY process importing jwt_utils under
# ENVIRONMENT=production dies right here on an unset or dev-default secret —
# before the module global below would raise a bare KeyError, or worse, start
# signing/verifying tokens with the public dev default. Services additionally
# enforce the same rule via their config modules BEFORE importing this module,
# so production containers exit with their own clean
# "<service> configuration error:" SystemExit line; this net is the safety
# belt for consumers that skip that step.
validate_jwt_secret(
    environment=os.environ.get(ENVIRONMENT, "development"),
    jwt_secret=os.environ.get(JWT_SECRET_ENV),
)

JWT_SECRET = os.environ[JWT_SECRET_ENV]


def issue_access_token(user_id: str, email: str, plan: str, ver: int) -> tuple[str, int]:
    """Issue an HS256 JWT access token. Returns (token, expires_at_unix).

    `ver` is the user's `token_version` at issuance (server-side-session-
    revocation D1): the gateway rejects the token once the stored version
    moves past it (logout, password change, takeover).
    """
    now = int(time.time())
    expires_at = now + ACCESS_TOKEN_EXPIRY
    payload = {
        "sub": user_id,
        "email": email,
        "plan": plan,
        "ver": int(ver),
        "iat": now,
        "exp": expires_at,
    }
    token = jwt.encode(payload, JWT_SECRET, algorithm="HS256")
    return token, expires_at


def issue_refresh_token() -> tuple[str, str, int]:
    """Issue a refresh token. Returns (raw_token, sha256_hash, expires_at_unix)."""
    raw = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    expires_at = int(time.time()) + REFRESH_TOKEN_EXPIRY
    return raw, token_hash, expires_at


def verify_access_token(token: str) -> dict | None:
    """Decode and verify an access token. Returns payload or None."""
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
        return None
