"""Add users.last_login_at for the admin dashboard

IRREVERSIBLE: the downgrade drops users.last_login_at and every stamp
recorded in it; restore from the pre-migration dump instead of downgrading.

Revision ID: 004
Revises: 003
Create Date: 2026-12-14
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "004"
down_revision: str | None = "003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # admin-dashboard: additive and inert for old code. Nullable DATETIME —
    # NULL means the user has never logged in; Login/GoogleAuth stamp it via
    # the models._now() convention (Refresh/ChangePassword deliberately do
    # not count as logins).
    op.add_column("users", sa.Column("last_login_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "last_login_at")
