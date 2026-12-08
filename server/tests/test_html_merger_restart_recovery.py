#!/usr/bin/env python3
"""Restart-recovery tests for the HTML merger (server-runtime-reliability 3.1-3.4).

Spec: openspec/changes/server-runtime-reliability/specs/server-html-merge/spec.md

- Restart between chunks of the main page: a chunk uploaded after the
  restart is registered as body content (NOT used as the skeleton) and the
  merged index.html contains the content of all chunks in scroll order.
- Restart with linked pages partly in memory: a linked page that exists
  only on disk plus a main page only in memory merge together — the
  merge must include both (no "No main page HTML found" failure).
- Genuinely first chunk: nothing persisted for the page → the skeleton
  initializes as before.
"""

import hashlib
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base
from app.models.client import Client
from app.models.session import Session, SessionStatus
from app.services.html_merger import HtmlMergerService


def make_test_dir():
    """Create a temporary directory for test storage."""
    return tempfile.mkdtemp(prefix="html_merger_restart_")


def screen_marker(i):
    return f"SCREEN-{i}-MARKER"


def screen_doc(i):
    """Full-document chunk for scroll index i (documentElement.outerHTML
    style — the skeleton source keeps its doctype through
    initialize_skeleton, so the disk loader's scroll-0 containment check
    matches real uploads)."""
    return (
        f"<!DOCTYPE html><html><head><title>Scroll {i}</title></head>"
        f"<body><p>{screen_marker(i)}</p></body></html>"
    )


def upload_chunk_via_service(service, session_id, page_hash, html, scroll_index,
                             page_type="main", page_url=None):
    """Persist a chunk file and mirror the upload route's post-commit
    merger calls (non-replace path): ensure_job → initialize_skeleton for a
    genuinely first chunk, else register_chunk."""
    content_hash = service.compute_content_hash(html)
    chunk_path = os.path.join(
        service.storage_root, session_id, "chunks", page_type, page_hash,
        f"{scroll_index}.html",
    )
    os.makedirs(os.path.dirname(chunk_path), exist_ok=True)
    with open(chunk_path, "w", encoding="utf-8") as f:
        f.write(html)

    job = service.ensure_job(
        session_id, page_hash, page_type=page_type, page_url=page_url
    )
    if not job.initialized:
        service.initialize_skeleton(job, html, scroll_index=scroll_index)
    elif not service.is_duplicate_chunk(job, content_hash, scroll_index):
        service.register_chunk(
            job, content_hash, scroll_index, chunk_path, len(html.encode("utf-8"))
        )
    return job


# ---------------------------------------------------------------------------
# Spec scenario 1: Restart between chunks of the main page
# ---------------------------------------------------------------------------

def test_restart_between_main_page_chunks_next_chunk_is_body_content():
    """Chunks 0-4 uploaded, the server restarted (_jobs cleared), chunks
    5-9 uploaded afterwards: chunk 5 is registered as body content, not
    used as the skeleton."""
    storage = make_test_dir()
    session_id = "restart-chunks-session"
    page_hash = "main"
    service = HtmlMergerService(storage_root=storage)

    for i in range(5):
        upload_chunk_via_service(service, session_id, page_hash, screen_doc(i), i)

    # Simulate a server restart: all in-memory job state is lost; the
    # persisted skeleton + chunk files remain on disk.
    service._jobs.clear()

    for i in range(5, 10):
        job = upload_chunk_via_service(
            service, session_id, page_hash, screen_doc(i), i
        )

    # The rebuilt job was initialized from the persisted skeleton, and the
    # post-restart chunks were registered as incremental body content.
    assert job.initialized, "job must be rebuilt as initialized from disk"
    assert job.skeleton_source_scroll_index == 0, (
        "restored skeleton source must be the original scroll-0 chunk"
    )
    chunk_paths = [
        os.path.join(storage, session_id, "chunks", "main", "main", f"{i}.html")
        for i in range(1, 10)
    ]
    assert job.chunks == chunk_paths, (
        "chunks 1-9 (scroll order) must be registered; the skeleton-source "
        "chunk 0 must stay consumed"
    )

    skeleton_path = os.path.join(storage, session_id, "skeletons", "main.html")
    assert job.skeleton_path == skeleton_path
    with open(skeleton_path, "r", encoding="utf-8") as f:
        skeleton = f.read()
    assert screen_marker(0) in skeleton, "persisted skeleton must be reused"
    assert all(screen_marker(i) not in skeleton for i in range(1, 10)), (
        "chunk 5 must not have been used as a (new) skeleton"
    )

    print("  PASS: test_restart_between_main_page_chunks_next_chunk_is_body_content")


def test_restart_between_main_page_chunks_merged_output_complete_and_ordered():
    """After the restart uploads, the merged index.html contains the
    content of chunks 0-9 in scroll order, each exactly once."""
    storage = make_test_dir()
    session_id = "restart-merge-session"
    service = HtmlMergerService(storage_root=storage)

    for i in range(5):
        upload_chunk_via_service(service, session_id, "main", screen_doc(i), i)
    service._jobs.clear()
    for i in range(5, 10):
        upload_chunk_via_service(service, session_id, "main", screen_doc(i), i)

    results = service.merge_session(session_id)
    result = results["main"]
    assert result.success, f"merge failed: {result.reason}"

    html_out = result.html
    positions = []
    for i in range(10):
        marker = screen_marker(i)
        assert html_out.count(marker) == 1, (
            f"{marker} must appear exactly once in the merged output"
        )
        positions.append(html_out.index(marker))
    assert positions == sorted(positions), (
        "chunk content must appear in scroll order"
    )

    print("  PASS: test_restart_between_main_page_chunks_merged_output_complete_and_ordered")


# ---------------------------------------------------------------------------
# Spec scenario 2: Restart with linked pages partly in memory
# ---------------------------------------------------------------------------

def test_merge_session_includes_disk_only_linked_page():
    """A linked page that exists only on disk (its in-memory job was lost)
    plus a main page only in memory: the merge includes both."""
    storage = make_test_dir()
    session_id = "disk-only-linked-session"
    linked_url = "https://example.com/about"
    linked_hash = hashlib.sha256(linked_url.encode("utf-8")).hexdigest()[:16]

    # The linked page received chunks BEFORE the restart: its chunks and
    # skeleton are persisted, but no in-memory job survives into the
    # post-restart process below.
    pre_restart = HtmlMergerService(storage_root=storage)
    upload_chunk_via_service(
        pre_restart, session_id, linked_hash, screen_doc(0), 0,
        page_type="linked", page_url=linked_url,
    )
    upload_chunk_via_service(
        pre_restart, session_id, linked_hash, screen_doc(1), 1,
        page_type="linked", page_url=linked_url,
    )

    # Post-restart process: only the main page is (re)built in memory.
    service = HtmlMergerService(storage_root=storage)
    upload_chunk_via_service(service, session_id, "main", screen_doc(0), 0)

    results = service.merge_session(session_id)

    # "No main page HTML found" is raised by the assembler when the main
    # result is missing or unsuccessful — both pages must merge instead.
    assert "main" in results, "main page must be merged"
    assert results["main"].success, f"main merge failed: {results['main'].reason}"
    assert linked_hash in results, (
        "the disk-only linked page must not be hidden by in-memory jobs"
    )
    assert results[linked_hash].success, (
        f"linked merge failed: {results[linked_hash].reason}"
    )
    assert screen_marker(0) in results["main"].html
    assert screen_marker(0) in results[linked_hash].html
    assert screen_marker(1) in results[linked_hash].html

    print("  PASS: test_merge_session_includes_disk_only_linked_page")


# ---------------------------------------------------------------------------
# Spec scenario 3: Genuinely first chunk
# ---------------------------------------------------------------------------

def test_genuinely_first_chunk_initializes_skeleton():
    """Nothing persisted for the page → the first chunk initializes the
    skeleton exactly as before."""
    storage = make_test_dir()
    session_id = "first-chunk-session"
    service = HtmlMergerService(storage_root=storage)

    job = upload_chunk_via_service(service, session_id, "main", screen_doc(0), 0)

    assert job.initialized
    assert job.skeleton_source_scroll_index == 0
    assert job.chunks == [], "the skeleton-source chunk is not registered as body content"
    skeleton_path = os.path.join(storage, session_id, "skeletons", "main.html")
    assert job.skeleton_path == skeleton_path
    assert os.path.exists(skeleton_path)
    with open(skeleton_path, "r", encoding="utf-8") as f:
        assert screen_marker(0) in f.read()

    # A page with nothing persisted falls back to a blank job (route-level
    # skeleton branch stays available for a genuinely first chunk).
    blank = service.ensure_job(session_id, "other-page", page_type="main")
    assert service.get_job(session_id, "other-page") is blank
    assert not blank.initialized
    assert blank.skeleton_path is None

    print("  PASS: test_genuinely_first_chunk_initializes_skeleton")


# ---------------------------------------------------------------------------
# 3.1/3.2 unit coverage: per-page loader and ensure_job
# ---------------------------------------------------------------------------

def test_load_job_from_disk_rebuilds_single_page():
    """_load_job_from_disk rebuilds one page: skeleton + scroll index
    restored, persisted chunks registered, job placed in _jobs."""
    storage = make_test_dir()
    session_id = "per-page-loader-session"
    service = HtmlMergerService(storage_root=storage)
    for i in range(3):
        upload_chunk_via_service(service, session_id, "main", screen_doc(i), i)
    service._jobs.clear()

    job = service._load_job_from_disk(session_id, "main", "main")
    assert job is not None
    assert job.initialized
    assert job.skeleton_source_scroll_index == 0
    chunk_dir = os.path.join(storage, session_id, "chunks", "main", "main")
    assert job.chunks == [
        os.path.join(chunk_dir, "1.html"),
        os.path.join(chunk_dir, "2.html"),
    ]
    assert service.get_job(session_id, "main") is job, (
        "the rebuilt job must be registered in _jobs"
    )

    # Nothing persisted for the page → None (no blank job invented).
    assert service._load_job_from_disk(session_id, "main", "missing") is None

    print("  PASS: test_load_job_from_disk_rebuilds_single_page")


def test_load_jobs_from_disk_session_loader_unchanged():
    """The session-wide loader keeps its behavior: one initialized job per
    persisted page (main + linked), honoring the page_type filter."""
    storage = make_test_dir()
    session_id = "session-loader-session"
    linked_hash = hashlib.sha256(
        b"https://example.com/linked"
    ).hexdigest()[:16]
    service = HtmlMergerService(storage_root=storage)
    upload_chunk_via_service(service, session_id, "main", screen_doc(0), 0)
    upload_chunk_via_service(service, session_id, "main", screen_doc(1), 1)
    upload_chunk_via_service(
        service, session_id, linked_hash, screen_doc(0), 0,
        page_type="linked", page_url="https://example.com/linked",
    )
    service._jobs.clear()

    jobs = service._load_jobs_from_disk(session_id)
    assert len(jobs) == 2
    assert all(job.initialized for job in jobs)
    assert {job.page_type for job in jobs} == {"main", "linked"}

    main_job = next(job for job in jobs if job.page_type == "main")
    chunk_dir = os.path.join(storage, session_id, "chunks", "main", "main")
    assert main_job.chunks == [os.path.join(chunk_dir, "1.html")], (
        "scroll-0 skeleton source stays consumed"
    )

    linked_jobs = service._load_jobs_from_disk(session_id, page_type="linked")
    assert len(linked_jobs) == 1
    assert linked_jobs[0].page_url_hash == linked_hash

    print("  PASS: test_load_jobs_from_disk_session_loader_unchanged")


def test_ensure_job_rejects_invalid_page_type():
    """ensure_job enforces the same closed page-type set as
    get_or_create_job (the value becomes a path component)."""
    service = HtmlMergerService(storage_root=make_test_dir())
    with pytest.raises(ValueError):
        service.ensure_job("sess", "hash", page_type="../evil")

    print("  PASS: test_ensure_job_rejects_invalid_page_type")


# ---------------------------------------------------------------------------
# Route-level restart recovery (upload path switched to ensure_job)
# ---------------------------------------------------------------------------

ROUTE_SESSION_ID = "sess-restart-route"


@pytest_asyncio.fixture
async def restart_env(tmp_path):
    """SQLite DB with a seeded client + scraping session and an isolated
    HtmlMergerService on the temp storage root (patched into the route's
    call-time import so job state stays hermetic)."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/restart.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as db:
        db.add(Client(
            id="client-1", api_key="key-1",
            api_key_hash=Client.hash_key("key-1"),
        ))
        db.add(Session(
            id=ROUTE_SESSION_ID, client_id="client-1",
            url="https://example.com",
            status=SessionStatus.SCRAPING,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        await db.commit()

    merger = HtmlMergerService(storage_root=str(tmp_path))
    try:
        yield factory, merger, str(tmp_path)
    finally:
        await engine.dispose()


async def _route_upload(factory, storage_root, merger, *, html, scroll_index,
                        session_id=ROUTE_SESSION_ID):
    """Invoke the HTML chunk upload route against the SQLite DB."""
    from app.api.routes.html import HtmlChunkRequest, upload_html_chunk

    async with factory() as db:
        with patch("app.api.routes.html.settings") as cfg, \
             patch("app.services.html_merger.html_merger_service", merger):
            cfg.max_session_size_mb = 100
            cfg.max_html_chunk_size_mb = 5
            cfg.storage_root = str(storage_root)
            resp = await upload_html_chunk(
                session_id=session_id,
                body=HtmlChunkRequest(
                    html=html,
                    scrollIndex=scroll_index,
                    pageType="main",
                    pageUrl=None,
                ),
                client=Client(id="client-1", api_key="key-1"),
                db=db,
            )
        # get_db() commits after the response in production; direct route
        # invocation commits explicitly (same as test_html_merger.py).
        await db.commit()
    return resp


@pytest.mark.asyncio
async def test_route_upload_after_restart_rebuilds_job_from_disk(restart_env):
    """Through upload_html_chunk: chunks 0-4, restart (_jobs cleared), then
    chunk 5 — the route's ensure_job rebuilds the job from the persisted
    skeleton/chunks, so chunk 5 is registered as body content instead of
    re-initializing the skeleton."""
    factory, merger, storage_root = restart_env

    for i in range(5):
        await _route_upload(
            factory, storage_root, merger, html=screen_doc(i), scroll_index=i
        )

    merger._jobs.clear()  # simulated restart

    resp = await _route_upload(
        factory, storage_root, merger, html=screen_doc(5), scroll_index=5
    )
    assert resp.deduplicated is False

    job = merger.get_job(ROUTE_SESSION_ID, "main")
    assert job is not None and job.initialized, (
        "ensure_job must rebuild the job from disk after the restart"
    )
    assert job.skeleton_source_scroll_index == 0
    chunk5_path = os.path.join(
        storage_root, ROUTE_SESSION_ID, "chunks", "main", "main", "5.html"
    )
    assert chunk5_path in job.chunks, (
        "chunk 5 must be registered as body content, not used as the skeleton"
    )
    with open(job.skeleton_path, "r", encoding="utf-8") as f:
        skeleton = f.read()
    assert screen_marker(0) in skeleton
    assert screen_marker(5) not in skeleton

    results = merger.merge_session(ROUTE_SESSION_ID)
    result = results["main"]
    assert result.success, f"merge failed: {result.reason}"
    positions = []
    for i in range(6):
        marker = screen_marker(i)
        assert result.html.count(marker) == 1
        positions.append(result.html.index(marker))
    assert positions == sorted(positions), "scroll order must be preserved"


def test_first_linked_chunk_keeps_page_url_through_disk_rebuild():
    """The upload route persists the chunk file BEFORE ensure_job, so the
    first chunk of every page is rebuilt from disk. The page URL (only known
    to the request) must survive it, else linked pages are stored under hash
    filenames and no link to them is ever rewritten."""
    storage = make_test_dir()
    url = "https://example.com/about"
    page_hash = hashlib.sha256(url.encode()).hexdigest()[:16]
    service = HtmlMergerService(storage_root=storage)
    upload_chunk_via_service(service, "sess-url", "main", screen_doc(0), 0)
    upload_chunk_via_service(
        service, "sess-url", page_hash, screen_doc(0), 0,
        page_type="linked", page_url=url,
    )
    results = service.merge_session("sess-url")
    assert results[page_hash].page_url == url
