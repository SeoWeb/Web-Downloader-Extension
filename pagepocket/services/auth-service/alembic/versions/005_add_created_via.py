"""Add users.created_via explicit sign-up origin for the admin dashboard

IRREVERSIBLE: the downgrade drops users.created_via and every origin stamp
in it; the backfill heuristic cannot be replayed meaningfully afterwards
(rows created while the column existed have no password/google credential
snapshot to classify), so restore from the pre-migration dump instead of
downgrading.

Revision ID: 005
Revises: 004
Create Date: 2026-12-14
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "005"
down_revision: str | None = "004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # admin-dashboard: additive and inert for old code. Nullable String(20) —
    # "password" (Register) | "google" (GoogleAuth's NEW-user branch) | NULL
    # (unknown/legacy). google_sub presence alone must NOT be read as
    # created-with-Google: GoogleAuth auto-links Google identities onto
    # EXISTING password accounts, hence the explicit column.
    op.add_column("users", sa.Column("created_via", sa.String(20), nullable=True))

    # One-time heuristic backfill of the pre-tracking accounts. An account
    # holding BOTH credentials was a password account that later got Google
    # auto-linked (autolink only ever applies to pre-existing accounts), so
    # password wins; google_sub-only accounts were created by Google. Rows
    # with neither credential keep NULL (unknown).
    op.execute(
        sa.text(
            "UPDATE users SET created_via = CASE "
            "WHEN password_hash IS NOT NULL THEN 'password' "
            "WHEN google_sub IS NOT NULL THEN 'google' "
            "ELSE NULL END"
        )
    )


def downgrade() -> None:
    op.drop_column("users", "created_via")
