"""Auth service SQLAlchemy models."""

import os
import sys
import uuid
from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
from db import Base


def _uuid():
    return str(uuid.uuid4())


def _now():
    return datetime.now(UTC)


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    # Nullable since easier-auth 002: Google-created accounts have no password.
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Google subject (id_token `sub`), unique when present. Nullable: password
    # accounts keep NULL until a first Google sign-in auto-links them.
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True, index=True)
    # Explicit sign-up origin for the admin dashboard: "password" (Register)
    # or "google" (GoogleAuth's NEW-user branch only). Nullable: accounts
    # created before this column keep NULL (unknown/legacy). google_sub
    # presence alone does NOT imply created-with-Google — GoogleAuth
    # auto-links Google identities onto EXISTING password accounts.
    created_via: Mapped[str | None] = mapped_column(String(20), nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    plan: Mapped[str] = mapped_column(String(50), nullable=False, default="free")
    is_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    # admin-dashboard D1: stamped with _now() on every successful Login /
    # GoogleAuth (NOT on Refresh/ChangePassword — those are not logins).
    # Nullable: NULL means the account has never signed in.
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # server-side-session-revocation D1: embedded as the `ver` claim in every
    # access token; bumped on logout / password change / account takeover so
    # previously issued access tokens stop validating at the gateway.
    token_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    # pro-gift-links: when the granted Pro window ends (UTC); NULL while the
    # plan was never granted via a gift link (legacy/indefinite 'pro' rows
    # keep NULL). The lazy fallback to 'free' (see servicer._downgrade_
    # expired_pro) clears both fields when the window has passed.
    plan_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class MigrationToken(Base):
    """One-time account-migration links (google-only-auth).

    Admin-generated for password-created users when password auth is
    disabled server-wide: redeeming the raw token during GoogleAuth attaches
    the verified Google identity to the token's existing account. Only the
    SHA-256 hash is stored (the raw token lives in the admin-issued link) —
    same secret-hygiene as RefreshToken/Redis pwreset tokens. Redemption is
    a conditional UPDATE (used_at IS NULL + unexpired), mirroring the
    Refresh single-use claim, so two concurrent presentations cannot both
    win.
    """

    __tablename__ = "migration_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # NULL = unclaimed; set by the atomic claim UPDATE on first redemption.
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)


class ProGrantToken(Base):
    """One-time free-Pro-month gift links (pro-gift-links).

    Admin-generated per user (ONE active link at a time — issuance enforces
    that; this table only stores them): redeeming the raw token activates
    30 days of Pro instantly, no sign-in required — the raw token IS the
    credential. Only the SHA-256 hash is stored (the raw token lives in the
    admin-issued link) — same secret-hygiene as RefreshToken/MigrationToken.
    Redemption is a conditional UPDATE (used_at IS NULL + unexpired),
    mirroring the Refresh/Migration single-use claim, so two concurrent
    presentations cannot both win. When the granted window ends the user
    falls back to 'free' lazily (servicer._downgrade_expired_pro) — no
    cron/sweeper.
    """

    __tablename__ = "pro_grant_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # NULL = unclaimed; set by the atomic claim UPDATE on first redemption.
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
