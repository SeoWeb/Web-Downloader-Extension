"""Unique (session_id, page_url_hash, scroll_index) on html_chunks

IRREVERSIBLE: the dedup pass DELETEs all but the most recently uploaded
html_chunks row per (session_id, page_url_hash, scroll_index); the dropped
duplicate rows cannot be reconstructed, so a downgrade restores only the
old index, not the deleted data. Recovery = the pre-deploy backup
(``backup-mysql.sh --tag pre-deploy-<sha>``) taken before this revision ran.

Revision ID: 010
Revises: 009
Create Date: 2026-12-01

The HTML chunk route's same-index conflict detection was check-then-act;
two concurrent uploads for the same (page, scroll index) could both insert.
The database now enforces one row per slot and the route maps the
IntegrityError to a conflict. Legacy duplicates (pre-D4 overwrite bug) are
collapsed first, keeping the most recently uploaded row of each slot. The
stricter key supersedes the content-hash dedup index, which is dropped.
"""
import sqlalchemy as sa
from alembic import op

revision = "010"
down_revision = "009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    chunks = sa.table(
        "html_chunks",
        sa.column("id", sa.String(36)),
        sa.column("session_id", sa.String(36)),
        sa.column("page_url_hash", sa.String(64)),
        sa.column("scroll_index", sa.Integer),
        sa.column("uploaded_at", sa.DateTime),
    )
    dup_slots = conn.execute(
        sa.select(chunks.c.session_id, chunks.c.page_url_hash, chunks.c.scroll_index)
        .group_by(chunks.c.session_id, chunks.c.page_url_hash, chunks.c.scroll_index)
        .having(sa.func.count() > 1)
    ).fetchall()
    for slot in dup_slots:
        ids = [
            r.id
            for r in conn.execute(
                sa.select(chunks.c.id)
                .where(
                    chunks.c.session_id == slot.session_id,
                    chunks.c.page_url_hash == slot.page_url_hash,
                    chunks.c.scroll_index == slot.scroll_index,
                )
                .order_by(chunks.c.uploaded_at.desc(), chunks.c.id.desc())
            ).fetchall()
        ]
        conn.execute(chunks.delete().where(chunks.c.id.in_(ids[1:])))

    op.create_index(
        "uq_html_chunks_page_scroll",
        "html_chunks",
        ["session_id", "page_url_hash", "scroll_index"],
        unique=True,
    )
    op.drop_index("uq_html_chunks_dedup", table_name="html_chunks")


def downgrade() -> None:
    op.create_index(
        "uq_html_chunks_dedup",
        "html_chunks",
        ["session_id", "page_url_hash", "scroll_index", "content_hash"],
        unique=True,
    )
    op.drop_index("uq_html_chunks_page_scroll", table_name="html_chunks")
