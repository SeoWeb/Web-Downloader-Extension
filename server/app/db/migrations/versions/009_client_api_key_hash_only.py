"""Stop storing plaintext API keys: hash-only clients

IRREVERSIBLE: the upgrade NULLs every plaintext ``clients.api_key`` value
(hash-only storage from here on). Plaintext cannot be recovered from the
hash, so the downgrade can only mint RANDOM placeholder keys — after a
downgrade every existing client's held key stops authenticating. The only
way back is restoring a pre-deploy backup
(``backup-mysql.sh --tag pre-deploy-<sha>``) taken before this revision ran.

Revision ID: 009
Revises: 008
Create Date: 2026-12-01

``clients.api_key`` becomes nullable. Every row gets its SHA-256
``api_key_hash`` (computed here for legacy rows that were never lazily
migrated), then the plaintext column is nulled out. Authentication uses the
hash exclusively from this revision on. Existing keys keep working — the
extension's held key hashes to the stored value.

Downgrade restores the column's NOT NULL constraint only after giving
hash-only rows an unusable random placeholder (plaintext cannot be
recovered from a hash).
"""
import hashlib
import secrets

import sqlalchemy as sa
from alembic import op

revision = "009"
down_revision = "008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "clients",
        "api_key",
        existing_type=sa.String(64),
        nullable=True,
        existing_comment="Cryptographically random API key for authentication",
        comment="DEPRECATED — always NULL; keys are stored only as api_key_hash",
    )

    conn = op.get_bind()
    clients = sa.table(
        "clients",
        sa.column("id", sa.String(36)),
        sa.column("api_key", sa.String(64)),
        sa.column("api_key_hash", sa.String(64)),
    )
    rows = conn.execute(
        sa.select(clients.c.id, clients.c.api_key).where(
            clients.c.api_key.is_not(None),
            clients.c.api_key_hash.is_(None),
        )
    ).fetchall()
    for row in rows:
        conn.execute(
            clients.update()
            .where(clients.c.id == row.id)
            .values(
                api_key_hash=hashlib.sha256(row.api_key.encode("utf-8")).hexdigest()
            )
        )
    conn.execute(
        clients.update()
        .where(clients.c.api_key_hash.is_not(None))
        .values(api_key=None)
    )


def downgrade() -> None:
    conn = op.get_bind()
    clients = sa.table(
        "clients",
        sa.column("id", sa.String(36)),
        sa.column("api_key", sa.String(64)),
    )
    rows = conn.execute(
        sa.select(clients.c.id).where(clients.c.api_key.is_(None))
    ).fetchall()
    for row in rows:
        conn.execute(
            clients.update()
            .where(clients.c.id == row.id)
            .values(api_key=secrets.token_hex(32))
        )
    op.alter_column(
        "clients",
        "api_key",
        existing_type=sa.String(64),
        nullable=False,
        comment="Cryptographically random API key for authentication",
    )
