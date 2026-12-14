"""Add pro_grant_tokens + users.plan_expires_at for free-Pro-month gift links

IRREVERSIBLE: the downgrade drops pro_grant_tokens and every one-time gift
link stored in it, plus users.plan_expires_at (which would make granted Pro
windows indefinite again) — pending links already handed to users would stop
redeeming (the raw token lives only in the admin-issued link, never anywhere
else), so restore from the pre-migration dump instead of downgrading.

Revision ID: 007
Revises: 006
Create Date: 2026-12-14
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "007"
down_revision: str | None = "006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # pro-gift-links: one-time free-Pro-month gift links. Only the SHA-256
    # hash is stored (the raw token lives in the admin-issued link);
    # redemption is a conditional UPDATE on used_at IS NULL + expires_at
    # (single-use, Refresh-token style). Mirrors migration_tokens /
    # refresh_tokens exactly (no FK constraint, plain indexed user_id) —
    # see 006 / 001_initial.
    op.create_table(
        "pro_grant_tokens",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("token_hash", sa.String(64), unique=True, nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_pro_grant_tokens_user_id", "pro_grant_tokens", ["user_id"])

    # When the granted Pro window ends (UTC); NULL while the plan was never
    # granted via a gift link. Additive and inert for old code — redemption
    # stamps it (redemption + 30 days) and the lazy fallback clears it again
    # (servicer._downgrade_expired_pro), so no sweeper/cron exists.
    op.add_column("users", sa.Column("plan_expires_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "plan_expires_at")
    op.drop_index("ix_pro_grant_tokens_user_id", table_name="pro_grant_tokens")
    op.drop_table("pro_grant_tokens")
