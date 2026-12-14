"""Add migration_tokens for google-only-auth account conversion

IRREVERSIBLE: the downgrade drops migration_tokens and every one-time
account-migration link stored in it; pending links already handed to users
would stop redeeming (the raw token lives only in the admin-issued link,
never anywhere else), so restore from the pre-migration dump instead of
downgrading.

Revision ID: 006
Revises: 005
Create Date: 2026-12-14
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "006"
down_revision: str | None = "005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # google-only-auth: one-time account-migration links for password-created
    # users. Only the SHA-256 hash is stored (the raw token lives in the
    # admin-issued link); redemption is a conditional UPDATE on
    # used_at IS NULL + expires_at (single-use, Refresh-token style).
    # Mirrors refresh_tokens exactly (no FK constraint, plain indexed
    # user_id) — see 001_initial.
    op.create_table(
        "migration_tokens",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("token_hash", sa.String(64), unique=True, nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_migration_tokens_user_id", "migration_tokens", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_migration_tokens_user_id", table_name="migration_tokens")
    op.drop_table("migration_tokens")
