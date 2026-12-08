"""HTML chunk upload route."""

import asyncio
import hashlib
import logging
import os
import uuid
from typing import Literal

import aiofiles
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import delete as sa_delete
from sqlalchemy import func as sa_func
from sqlalchemy import select
from sqlalchemy import text as sa_text
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_client, require_session_owner
from app.config import settings
from app.db.database import get_db
from app.models.client import Client
from app.models.html_chunk import HtmlChunk, PageType
from app.models.resource import Resource
from app.models.session import Session, SessionStatus
from app.services.quota import (
    add_session_bytes,
    get_session_counter_bytes,
    client_storage_quota_bytes,
    ensure_client_upload_quota,
    ensure_disk_capacity,
    get_client_usage_bytes,
    lock_session_for_quota,
)
from app.services.upload_guard import heavy_upload_slot

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/sessions", tags=["html"])


class HtmlChunkRequest(BaseModel):
    """Request body for HTML chunk upload."""

    html: str = Field(..., description="HTML chunk content")
    scrollIndex: int = Field(..., ge=0, description="Scroll position index")
    # Closed set (server-public-launch-hardening 5.1, D11): Pydantic
    # rejects any other value — including traversal strings such as
    # "../../other-session/chunks/main" — with 422 before the handler
    # touches the database or filesystem. Only the validated literal ever
    # reaches the chunk path layout or the merger service.
    pageType: Literal["main", "linked"] = Field(
        "main",
        description="Page type: 'main' or 'linked'",
    )
    pageUrl: str | None = Field(
        None,
        description="Full URL of the page (required for linked pages)",
    )


class HtmlChunkResponse(BaseModel):
    """Response for HTML chunk upload."""

    chunk_id: str
    chunk_count: int
    total_size: int
    deduplicated: bool = False
    # D4: true when the chunk replaced a superseded chunk at the same
    # (page, scroll index) with different content.  Additive field —
    # older clients ignore it.
    replaced: bool = False
    api_version: str = "v1"


async def _aggregate_counts(db: AsyncSession, session_id: str) -> tuple[int, int]:
    """Aggregate (chunk_count, total_size) for the response.

    Uses aggregate queries instead of reading session counters to avoid
    locking the session row (prevents deadlocks with concurrent uploads).
    """
    chunk_count_result = await db.execute(
        select(sa_func.count(HtmlChunk.id)).where(HtmlChunk.session_id == session_id)
    )
    chunk_count = chunk_count_result.scalar() or 0
    total_size_result = await db.execute(
        sa_text(
            "SELECT "
            "(SELECT COALESCE(SUM(size), 0) FROM resources WHERE session_id = :sid) "
            "+ (SELECT COALESCE(SUM(size), 0) FROM html_chunks WHERE session_id = :sid)"
        ),
        {"sid": session_id},
    )
    total_size = total_size_result.scalar() or 0
    return chunk_count, int(total_size)


@router.post(
    "/{session_id}/html",
    response_model=HtmlChunkResponse,
    summary="Upload an HTML chunk",
)
async def upload_html_chunk(
    session_id: str,
    body: HtmlChunkRequest,
    client: Client = Depends(get_current_client),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> HtmlChunkResponse:
    """Upload an HTML chunk to a session.

    First chunk initializes the skeleton. Subsequent chunks are appended.
    Duplicates are detected by content hash + scrollIndex.
    Chunks are stored in subdirectories by pageUrl hash.
    """
    # Heavy-upload concurrency slot (server-public-launch-hardening
    # 4.2, D7): held before any HANDLER work, so a request that cannot get
    # a slot is shed with 503 server_busy before anything is persisted.
    # NOTE: this does NOT bound body parsing — FastAPI has already parsed
    # (and holds) the JSON body by the time the handler runs. The parse
    # itself is bounded one layer up by LargeBodyGateMiddleware
    # (app/middleware/large_body_gate.py, max_concurrent_large_bodies) and
    # the body ceilings in BodySizeLimitMiddleware.
    async with heavy_upload_slot():
        # Global disk guard (507) — see app/services/quota.py.
        ensure_disk_capacity()

        # Get and validate session
        stmt = select(Session).where(Session.id == session_id)
        result = await db.execute(stmt)
        session = result.scalar_one_or_none()

        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error": "not_found", "message": f"Session {session_id} not found", "api_version": "v1"},
            )

        require_session_owner(client, session.client_id)

        # Only accept uploads when scraping or uploading
        if session.status not in (SessionStatus.SCRAPING, SessionStatus.UPLOADING):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "invalid_status",
                    "message": f"Cannot upload HTML when session is in '{session.status.value}' status",
                    "api_version": "v1",
                },
            )

        # Check chunk size limit
        # D8 (4.3): encode the chunk to bytes ONCE per request — the same
        # bytes feed the size accounting here and the content hash below,
        # instead of two full .encode() copies of a ≤16 MB body.
        html_bytes = body.html.encode("utf-8")
        chunk_size = len(html_bytes)
        max_chunk_mb = settings.max_html_chunk_size_mb
        if chunk_size > max_chunk_mb * 1024 * 1024:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail={
                    "error": "chunk_too_large",
                    "message": f"HTML chunk size ({chunk_size} bytes) exceeds limit ({max_chunk_mb}MB)",
                    "chunk_size": chunk_size,
                    "max_size": max_chunk_mb * 1024 * 1024,
                    "api_version": "v1",
                },
            )

        # Compute content hash and page URL hash.  Positioned BEFORE the
        # session-size pre-check (D4): the dedup and same-index conflict
        # lookups must run before charging, so a replacement upload is billed
        # its net growth and an exact retransmission short-circuits without
        # any charge.
        content_hash = hashlib.sha256(html_bytes).hexdigest()

        page_type = PageType.MAIN if body.pageType == "main" else PageType.LINKED
        if body.pageUrl:
            page_url_hash = hashlib.sha256(body.pageUrl.encode("utf-8")).hexdigest()[:16]
        else:
            page_url_hash = "main"

        # Quota race fix: serialize this session's accounting. The session row
        # lock is held until the commit below, so the dedup/conflict lookups and
        # the size measurement that follow see every previously committed
        # upload (see app/services/quota.py for the InnoDB read-view detail).
        # The client id is captured before the lock: it feeds the per-client
        # stored-byte quota gate below.
        client_id = session.client_id
        await lock_session_for_quota(db, session_id)

        # Check for duplicate chunk (same session + page + scroll_index + content).
        # first() (not scalar_one_or_none) tolerates legacy duplicate rows from
        # the pre-D4 overwrite bug without a MultipleResultsFound 500.
        dedup_stmt = select(HtmlChunk).where(
            HtmlChunk.session_id == session_id,
            HtmlChunk.page_url_hash == page_url_hash,
            HtmlChunk.scroll_index == body.scrollIndex,
            HtmlChunk.content_hash == content_hash,
        )
        dedup_result = await db.execute(dedup_stmt)
        existing_chunk = dedup_result.scalars().first()
        if existing_chunk:
            # Compute counts via aggregate (session counters are not updated
            # per-upload to avoid deadlocks)
            chunk_count, total_size = await _aggregate_counts(db, session_id)
            return HtmlChunkResponse(
                chunk_id=existing_chunk.id,
                chunk_count=chunk_count,
                total_size=total_size,
                deduplicated=True,
            )

        # D4 — same-index conflict detection: a chunk at this (page, scroll
        # index) with DIFFERENT content replaces the superseded chunk instead
        # of overwriting its file while inserting a second row referencing the
        # same path (the old behavior duplicated the chunk in merged output).
        # Exact retransmissions already returned via the dedup branch above,
        # so anything found here has a different content hash.  Runs BEFORE
        # the session-size pre-check so replacement is determined before
        # charging (D4).  The (session, page, scroll index) uniqueness is
        # enforced by the uq_html_chunks_page_scroll constraint (migration
        # 010): a concurrent insert that slips past this check fails with
        # IntegrityError below and is answered as a conflict, never as a
        # second row.
        conflict_stmt = select(HtmlChunk).where(
            HtmlChunk.session_id == session_id,
            HtmlChunk.page_url_hash == page_url_hash,
            HtmlChunk.scroll_index == body.scrollIndex,
        )
        conflict_result = await db.execute(conflict_stmt)
        superseded_chunks = conflict_result.scalars().all()
        replace_mode = bool(superseded_chunks)

        # Check cumulative session size limit (resources + html_chunks),
        # measured under the session row lock.  A replace upload is charged
        # its NET GROWTH (new size − superseded size, D4): the superseded bytes
        # are deleted in this same transaction.
        current_total_result = await db.execute(
            sa_text(
                "SELECT "
                "(SELECT COALESCE(SUM(size), 0) FROM resources WHERE session_id = :sid) "
                "+ (SELECT COALESCE(SUM(size), 0) FROM html_chunks WHERE session_id = :sid)"
            ),
            {"sid": session_id},
        )
        current_total = current_total_result.scalar() or 0
        max_session_bytes = settings.max_session_size_mb * 1024 * 1024
        superseded_size = sum(int(c.size) for c in superseded_chunks)
        charged_size = chunk_size - superseded_size if replace_mode else chunk_size
        if current_total - superseded_size + chunk_size > max_session_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail={
                    "error": "session_size_exceeded",
                    "message": f"HTML chunk upload would exceed session size limit ({settings.max_session_size_mb}MB)",
                    # True pre-state total (resources + HTML chunks) — the
                    # superseded bytes are still stored at this point.
                    "current_size": int(current_total),
                    # Net growth in replace mode (D4); full chunk size otherwise.
                    "upload_size": charged_size,
                    "max_size": max_session_bytes,
                    "api_version": "v1",
                },
            )

        # Per-client stored-byte quota (server-public-launch-hardening 2.2,
        # D1): enforced UNDER the session row lock taken above and BEFORE the
        # chunk row is inserted or any file is written. Projected client usage
        # = SUM(total_size) over the client's OTHER non-expired sessions +
        # THIS session's measured in-flight total (current_total above) + the
        # chunk's net growth — a replacement is charged its net growth exactly
        # like the session-size gate above (the superseded bytes are deleted in
        # this same transaction). A non-numeric or non-positive setting
        # disables the gate.
        quota_bytes = client_storage_quota_bytes(
            settings.max_storage_per_client_mb
        )
        if quota_bytes > 0:
            used_others = await get_client_usage_bytes(
                db, client_id, exclude_session_id=session_id
            )
            # This session's contribution is the larger of the measured
            # resources+chunks and its counter (which also covers content
            # texts and output).
            session_counter = await get_session_counter_bytes(db, session_id)
            ensure_client_upload_quota(
                int(used_others) + max(int(current_total), session_counter),
                charged_size,
                quota_bytes,
            )

        session_dir = os.path.join(settings.storage_root, session_id)
        chunks_dir = os.path.join(
            session_dir, "chunks", page_type.value, page_url_hash
        )
        chunk_filename = f"{body.scrollIndex}.html"
        storage_path = os.path.join(chunks_dir, chunk_filename)

        # Row first, file second: the DB insert (with the unique constraint)
        # decides which concurrent writer owns this (page, scroll index) BEFORE
        # anything touches the shared chunk file path.
        if replace_mode:
            # D4: delete the superseded rows in the SAME transaction that
            # inserts the replacement.  The html_chunks counter is NOT
            # incremented — the chunk count is unchanged by a replacement.
            await db.execute(
                sa_delete(HtmlChunk).where(
                    HtmlChunk.id.in_([c.id for c in superseded_chunks])
                )
            )

        chunk = HtmlChunk(
            session_id=session_id,
            page_type=page_type,
            page_url=body.pageUrl,
            page_url_hash=page_url_hash,
            scroll_index=body.scrollIndex,
            content_hash=content_hash,
            storage_path=storage_path,
            size=chunk_size,
        )
        db.add(chunk)
        try:
            await db.flush()
        except IntegrityError:
            # A concurrent upload won the (session, page, scroll index) slot.
            await db.rollback()
            dedup_result = await db.execute(dedup_stmt)
            existing_chunk = dedup_result.scalars().first()
            if existing_chunk:
                chunk_count, total_size = await _aggregate_counts(db, session_id)
                return HtmlChunkResponse(
                    chunk_id=existing_chunk.id,
                    chunk_count=chunk_count,
                    total_size=total_size,
                    deduplicated=True,
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "chunk_conflict",
                    "message": "A concurrent upload for this page and scroll index "
                    "is in progress; retry the upload.",
                    "api_version": "v1",
                },
            )

        # Quota counter: bill the chunk's NET growth (negative when a
        # replacement shrinks the chunk) into sessions.total_size.
        await add_session_bytes(db, session_id, charged_size)

        if not replace_mode:
            # Round 9 counter fix: every non-duplicate chunk increments the
            # stored sessions.html_chunks column atomically server-side (Core
            # UPDATE); the /status endpoint's live COUNT remains the
            # authoritative in-flight view.
            await db.execute(
                sa_update(Session)
                .where(Session.id == session_id)
                .values(html_chunks=Session.html_chunks + 1)
            )

        # Store chunk file on disk.  The content is written to a temp file and
        # atomically moved into place with os.replace (D4/D10): readers never
        # observe a missing or partially written chunk file, and in replace
        # mode the superseded content is swapped out without a gap.  aiofiles
        # keeps the write off the event loop (D10).
        temp_path = f"{storage_path}.tmp-{uuid.uuid4().hex[:12]}"
        try:
            os.makedirs(chunks_dir, exist_ok=True)
            async with aiofiles.open(temp_path, "w", encoding="utf-8") as f:
                await f.write(body.html)
            await asyncio.to_thread(os.replace, temp_path, storage_path)
        except OSError:
            # Best-effort temp cleanup; the final path either still holds the
            # superseded content or never existed.  The row is rolled back.
            try:
                os.remove(temp_path)
            except OSError:
                pass
            await db.rollback()
            raise

        # D2 — commit BEFORE the success response (get_db()'s teardown commit
        # runs after the response has been sent).
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            # Remove the chunk file written during this request so no orphan
            # file survives the failed upload.  (In replace mode the superseded
            # content is already gone — os.replace swapped the new content in —
            # so the rolled-back row may reference a missing file until the
            # client's retry re-replaces it; the 5xx tells the client exactly
            # that.)
            try:
                await asyncio.to_thread(os.remove, storage_path)
            except OSError:
                logger.warning(
                    "Failed to remove chunk file after commit failure: %s",
                    storage_path,
                )
            # In-memory merger state was never touched (it is only mutated
            # after a successful commit), but drop the session's jobs anyway:
            # the file on disk changed, and the disk reload is authoritative.
            from app.services.html_merger import html_merger_service
            html_merger_service.remove_session_jobs(session_id)
            raise

        # Register the chunk with the in-memory HTML merger service ONLY after
        # the commit succeeded, so a failed commit can never leave in-memory
        # state describing a chunk the database does not have.  The first
        # chunk initializes the skeleton; subsequent chunks are registered as
        # incremental body content.  In replace mode ONLY the new content is
        # registered (7.3): the superseded registration is swapped by
        # replace_chunk — except when the replaced index IS the skeleton source
        # (D3), which REGENERATES the skeleton instead.
        from app.services.html_merger import html_merger_service
        def _register_with_merger() -> None:
            # Runs in a worker thread: ensure_job may read + SHA-256 every
            # persisted chunk after a restart, and initialize_skeleton
            # writes the skeleton file — neither may block the event loop.
            # Server-runtime-reliability D5: rebuild the job from the
            # persisted skeleton/chunks when the in-memory state is missing
            # (e.g. after a restart), so this chunk is not mistaken for a
            # genuinely first chunk below.
            job = html_merger_service.ensure_job(
                session_id=session_id,
                page_url_hash=page_url_hash,
                # Validated enum value (5.1, D11) — never the raw body string.
                page_type=page_type.value,
                page_url=body.pageUrl,
            )
            skeleton_source_replace = (
                replace_mode
                and job.initialized
                and body.scrollIndex == job.skeleton_source_scroll_index
            )
            if not job.initialized or skeleton_source_replace:
                html_merger_service.initialize_skeleton(
                    job, body.html, scroll_index=body.scrollIndex
                )
            elif replace_mode:
                # ABSOLUTE size, not a delta: a job rebuilt from disk by
                # ensure_job above already read the NEW file (it was
                # written before this point) and holds its size; the
                # delta form double-counted in that restart-recovery case.
                html_merger_service.replace_chunk(
                    job,
                    content_hash,
                    body.scrollIndex,
                    storage_path,
                    new_size=chunk_size,
                )
            else:
                # Skip duplicate chunks (same content hash + scroll index)
                if not html_merger_service.is_duplicate_chunk(job, content_hash, body.scrollIndex):
                    html_merger_service.register_chunk(job, content_hash, body.scrollIndex, storage_path, chunk_size)

        try:
            await asyncio.to_thread(_register_with_merger)
        except Exception:
            # The chunk is committed and on disk; the in-memory job may be
            # inconsistent.  Drop the session's jobs so assembly reloads them
            # from disk (merge_session's fallback) instead of failing the upload.
            logger.exception(
                "Merger registration failed after commit; session %s will be "
                "reloaded from disk at assembly", session_id,
            )
            html_merger_service.remove_session_jobs(session_id)

        # Post-commit: remove superseded chunk files that lived at a different
        # path than the replaced one (e.g. rows written under an older storage
        # root); their rows are gone, so the files would orphan.  The reused
        # path's file IS the new content and must stay.
        for old_chunk in superseded_chunks:
            old_path = old_chunk.storage_path
            if old_path and old_path != storage_path and os.path.exists(old_path):
                try:
                    await asyncio.to_thread(os.remove, old_path)
                except OSError as exc:
                    logger.warning(
                        "Failed to remove superseded chunk file %s: %s", old_path, exc
                    )

        logger.info(
            "HTML chunk uploaded: session=%s scroll=%d page_type=%s size=%d%s",
            session_id,
            body.scrollIndex,
            page_type.value,
            chunk_size,
            " (replaced superseded chunk)" if replace_mode else "",
        )

        # Compute counts via aggregate (session counters are not updated
        # per-upload to avoid deadlocks)
        chunk_count, total_size = await _aggregate_counts(db, session_id)

        return HtmlChunkResponse(
            chunk_id=chunk.id,
            chunk_count=chunk_count,
            total_size=total_size,
            deduplicated=False,
            replaced=replace_mode,
        )
