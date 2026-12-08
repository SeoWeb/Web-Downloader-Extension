"""End-to-end tests for the closed HTML-chunk pageType set (task 6.5).

Spec: openspec/changes/server-public-launch-hardening/specs/server-html-merge
Requirement "HTML chunk page type is a closed set" + scenario "Normal chunk
cleanup still works" (of "Confined recursive deletion").

Gaps this file closes (everything else was already covered — see the
scenario map in the module docstring of test_safe_rmtree.py):

* "Traversal page type rejected" at the WIRE level: a real HTTP request
  with pageType "../../other-session/chunks/main" (and further escaping
  variants) must answer 422 from FastAPI's request validation
  (``Literal["main", "linked"]``, 5.1) and leave NO merger job, NO chunk
  row and NO file/directory behind. Direct-handler tests cannot exercise
  the framework validation layer that produces the 422.
* "Valid page types accepted" at the wire level for BOTH literals (the
  handler-level coverage lives in test_html_merger.py and
  test_session_counters.py).
* "Normal chunk cleanup still works": after a successful main-page merge
  the session's ``chunks/main/main`` directory is removed (service-level
  deletion via safe_rmtree; test_full_merge only pins the chunk FILES and
  the skeleton, not the directory itself).

Harness: real SQLite DB (see conftest) + a minimal FastAPI app holding
only the html router with dependency overrides (get_db → the SQLite
factory, get_current_client → the seeded client), driven through
httpx.ASGITransport — the same pattern as test_cloud_link.py's
TestAuthHeaderWireContract. The route's call-time merger import is
patched with an isolated HtmlMergerService so the ``_jobs`` registry
assertions stay hermetic (same approach as test_html_merger.py's
``replace_env``).
"""

import hashlib
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models import Base
from app.models.client import Client
from app.models.html_chunk import HtmlChunk, PageType
from app.models.session import Session, SessionStatus
from app.services.html_merger import HtmlMergerService

SESSION_ID = "sess-pagetype"
SKELETON = (
    "<!DOCTYPE html><html><head><title>PT</title></head>"
    "<body><p>SKELETON</p></body></html>"
)
CHUNK = "<html><body><p>CHUNK-CONTENT</p></body></html>"

# Escaping pageType payloads: the spec names the first one explicitly.
TRAVERSAL_PAGE_TYPES = [
    "../../other-session/chunks/main",
    "../other-session",
    "main/../../escape",
]


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def html_env(tmp_path, monkeypatch):
    """SQLite DB with a seeded client + scraping session, a temp storage
    root and an isolated merger; yields (factory, merger, storage_root).

    The returned app builder wires the router with dependency overrides so
    tests drive the real ASGI stack (request validation included).
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/pagetype.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as db:
        db.add(Client(
            id="client-1", api_key="key-1",
            api_key_hash=Client.hash_key("key-1"),
        ))
        db.add(Session(
            id=SESSION_ID, client_id="client-1",
            url="https://example.com",
            status=SessionStatus.SCRAPING,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        ))
        await db.commit()

    storage_root = tmp_path / "storage"
    storage_root.mkdir()
    monkeypatch.setattr(settings, "storage_root", str(storage_root))

    merger = HtmlMergerService(storage_root=str(storage_root))
    # The route imports the singleton at call time, so patching the module
    # attribute keeps the whole request path (and the assertions about
    # _jobs) on the isolated instance.
    monkeypatch.setattr(
        "app.services.html_merger.html_merger_service", merger
    )

    def _build_app():
        from fastapi import FastAPI

        from app.api.dependencies import get_current_client
        from app.api.routes import html
        from app.db.database import get_db

        app = FastAPI()
        app.include_router(html.router)

        async def _override_db():
            async with factory() as db:
                yield db

        async def _override_client():
            return Client(id="client-1", api_key="key-1")

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_current_client] = _override_client
        return app

    try:
        yield factory, merger, str(storage_root), _build_app
    finally:
        await engine.dispose()


def _tree(root):
    """Sorted list of every file/directory under ``root`` (relative paths).

    Used to prove a rejected request changed NOTHING on disk.
    """
    entries = []
    for dirpath, _dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        entries.append(rel_dir)
        for name in filenames:
            entries.append(os.path.join(rel_dir, name))
    return sorted(entries)


async def _chunk_count(factory, session_id=SESSION_ID) -> int:
    async with factory() as db:
        rows = (await db.execute(
            select(HtmlChunk).where(HtmlChunk.session_id == session_id)
        )).scalars().all()
        return len(rows)


async def _post_chunk(app, payload) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.post(
            f"/api/v1/sessions/{SESSION_ID}/html",
            json=payload,
            headers={"X-API-Key": "key-1"},
        )


# ---------------------------------------------------------------------------
# Scenario: Traversal page type rejected
#   422 AND no merger job, no chunk row, no file/directory created.
# ---------------------------------------------------------------------------


class TestTraversalPageTypeRejected:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_page_type", TRAVERSAL_PAGE_TYPES)
    async def test_traversal_page_type_rejected_422_no_side_effects(
        self, html_env, bad_page_type
    ):
        factory, merger, storage_root, build_app = html_env
        app = build_app()
        tree_before = _tree(storage_root)

        resp = await _post_chunk(app, {
            "html": SKELETON,
            "scrollIndex": 0,
            "pageType": bad_page_type,
        })

        # The 422 comes from FastAPI request validation, BEFORE the handler
        # runs (no DB or filesystem access may happen).
        assert resp.status_code == 422, resp.text
        assert "pageType" in resp.text, (
            "the validation error must name the offending pageType field"
        )

        # No merger job (service._jobs registry).
        assert merger._jobs == {}, "no assembly job may be created"

        # No chunk row in the database.
        assert await _chunk_count(factory) == 0

        # No file or directory created anywhere under the storage root —
        # in particular no session chunks/ tree and no other-session/ dir
        # (the traversal target must never materialize).
        assert not os.path.exists(
            os.path.join(storage_root, SESSION_ID, "chunks")
        )
        assert not os.path.exists(os.path.join(storage_root, "other-session"))
        assert _tree(storage_root) == tree_before, (
            "a rejected traversal upload must not touch the storage tree"
        )


# ---------------------------------------------------------------------------
# Scenario: Valid page types accepted (wire level; handler level lives in
# test_html_merger.py / test_session_counters.py)
# ---------------------------------------------------------------------------


class TestValidPageTypesAccepted:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("page_type", ["main", "linked"])
    async def test_valid_page_type_processes_normally(self, html_env, page_type):
        factory, merger, storage_root, build_app = html_env
        app = build_app()

        page_url = (
            None if page_type == "main"
            else "https://example.com/about"
        )
        expected_hash = (
            "main"
            if page_url is None
            else hashlib.sha256(page_url.encode("utf-8")).hexdigest()[:16]
        )

        resp = await _post_chunk(app, {
            "html": SKELETON,
            "scrollIndex": 0,
            "pageType": page_type,
            "pageUrl": page_url,
        })

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["chunk_count"] == 1
        assert body["deduplicated"] is False

        # Chunk file under the page-type-specific layout.
        chunk_path = os.path.join(
            storage_root, SESSION_ID, "chunks", page_type, expected_hash, "0.html"
        )
        assert os.path.isfile(chunk_path)

        # Chunk row persisted with the matching enum.
        async with factory() as db:
            row = (await db.execute(
                select(HtmlChunk).where(HtmlChunk.session_id == SESSION_ID)
            )).scalar_one()
        assert row.page_type == (
            PageType.MAIN if page_type == "main" else PageType.LINKED
        )
        assert row.page_url_hash == expected_hash

        # Merger job created for the validated literal.
        job = merger.get_job(SESSION_ID, expected_hash)
        assert job is not None
        assert job.page_type == page_type
        assert job.initialized is True


# ---------------------------------------------------------------------------
# Scenario: Normal chunk cleanup still works
#   After a successful main-page merge the session's chunks/main/main
#   directory is removed (safe_rmtree through _cleanup_chunk_files).
# ---------------------------------------------------------------------------


class TestNormalChunkCleanupAfterMerge:
    @pytest.mark.asyncio
    async def test_merge_removes_chunks_main_main_directory(self, html_env):
        factory, merger, storage_root, build_app = html_env
        app = build_app()

        # Skeleton (scroll 0) + one body chunk (scroll 1), both pageType
        # main — a normal main-page capture.
        assert (await _post_chunk(app, {
            "html": SKELETON, "scrollIndex": 0, "pageType": "main",
        })).status_code == 200
        assert (await _post_chunk(app, {
            "html": CHUNK, "scrollIndex": 1, "pageType": "main",
        })).status_code == 200

        main_dir = os.path.join(storage_root, SESSION_ID, "chunks", "main", "main")
        chunks_dir = os.path.join(storage_root, SESSION_ID, "chunks")
        assert os.path.isdir(main_dir), "precondition: chunks/main/main exists"
        assert os.path.isfile(os.path.join(main_dir, "0.html"))
        assert os.path.isfile(os.path.join(main_dir, "1.html"))

        results = merger.merge_session(SESSION_ID)
        assert "main" in results
        assert results["main"].success, results["main"].reason
        assert "SKELETON" in results["main"].html
        assert "CHUNK-CONTENT" in results["main"].html

        # The spec scenario: chunks/main/main is removed after the merge.
        assert not os.path.exists(main_dir), (
            "chunks/main/main must be removed after a successful main merge"
        )
        # No chunk files survive anywhere (empty parents are pruned too:
        # chunks/main and chunks itself when nothing else remains).
        assert not os.path.exists(chunks_dir)
