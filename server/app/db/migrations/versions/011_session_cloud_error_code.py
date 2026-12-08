"""Add cloud_error_code to sessions

Revision ID: 011
Revises: 010
Create Date: 2026-12-08
"""
import sqlalchemy as sa
from alembic import op

revision = "011"
down_revision = "010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sessions",
        sa.Column(
            "cloud_error_code",
            sa.String(32),
            nullable=True,
            comment="Cloud push failure class: storage_full, page_quota, upload_failed",
        ),
    )


def downgrade() -> None:
    op.drop_column("sessions", "cloud_error_code")
