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


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
