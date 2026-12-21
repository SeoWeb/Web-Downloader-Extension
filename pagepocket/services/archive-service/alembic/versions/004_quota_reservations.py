"""Quota reservation ledger (fix-quota-meter-drift D3)

Revision ID: 004
Revises: 003
Create Date: 2026-12-21

quota_reservations records every PENDING ingest reservation — one row per
in-flight ingest, keyed by the ingest's page_id — written in the SAME
transaction that increments the user_quotas counters. A crash/OOM between
reserve and confirm therefore leaves a durable ledger row instead of a leak:
the stale-reservation sweeper and the boot/shutdown reclaim (D6/D9) release
both counters by the exact amounts the row recorded.

IRREVERSIBLE: the downgrade drops the quota_reservations table — any pending
reservation rows are destroyed with it, so downgrade is only safe before the
ledger-aware code ships.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "004"
down_revision: str | None = "003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "quota_reservations",
        # id = the ingest's page_id, so the R2 prefix {user_id}/{id}/ is
        # derivable from the row alone.
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("extension_job_id", sa.String(36), nullable=True),
        sa.Column("bytes", sa.BigInteger(), nullable=False),
        sa.Column("pages", sa.Integer(), nullable=False),
        sa.Column("quota_window_reset_at", sa.DateTime(), nullable=False),
        sa.Column("instance_id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_quota_reservations_user_id", "quota_reservations", ["user_id"]
    )
    op.create_index(
        "ix_quota_reservations_created_at", "quota_reservations", ["created_at"]
    )


def downgrade() -> None:
    op.drop_table("quota_reservations")
