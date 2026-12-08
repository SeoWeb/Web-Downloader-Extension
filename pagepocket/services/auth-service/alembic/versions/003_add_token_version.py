"""Add users.token_version for server-side access-token revocation

Revision ID: 003
Revises: 002
Create Date: 2026-12-08
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "003"
down_revision: str | None = "002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # server-side-session-revocation D1/D7: additive and inert for old code.
    # Existing users start at 1; access tokens issued before this deploy carry
    # no `ver` claim and are refreshed once through the normal 401 -> refresh
    # flow.
    op.add_column(
        "users",
        sa.Column("token_version", sa.Integer(), nullable=False, server_default="1"),
    )


def downgrade() -> None:
    op.drop_column("users", "token_version")
