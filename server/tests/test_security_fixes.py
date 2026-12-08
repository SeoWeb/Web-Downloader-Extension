"""Regression tests for the 2026-12 server security/correctness audit fixes.

Covers: arbitrary file read via filename-map values / HTML references
(ZIP inline-CSS and single-file modes), merged filename-map caps, backslash
ZIP entry names, delete commit-before-rmtree, atomic session quota,
HTML-chunk slot uniqueness + post-commit merger mutation, Range suffix
handling + download CSP, the request body-size middleware, the 507 disk
guard, and mandatory gRPC mTLS.
"""

import base64
import os
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

sys.modules.setdefault("app.db.database", MagicMock())

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.client import Client
from app.models.html_chunk import HtmlChunk, PageType
from app.models.resource import Resource
from app.models.session import Session, SessionStatus

SECRET = "TOP-SECRET-OUTSIDE-SESSION"


class _AsyncUploadFile:
    def __init__(self, content: bytes, filename: str = "f.bin"):
        self._buf, self._pos, self.filename = content, 0, filename

    async def read(self, size: int = -1) -> bytes:
        if size == -1:
            size = len(self._buf) - self._pos
        chunk = self._buf[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk


async def _seed(factory, session_id="sess-sec", client_id="client-sec",
                status=SessionStatus.SCRAPING, filename_map=None):
    async with factory() as db:
        db.add(Client(id=client_id, api_key_hash=Client.hash_key(f"k-{client_id}")))
        db.add(Session(
            id=session_id, client_id=client_id, url="https://example.com",
            status=status, filename_map=filename_map,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        ))
        await db.commit()


async def _client(db, client_id="client-sec"):
    return (await db.execute(select(Client).where(Client.id == client_id))).scalar_one()


def _make_secret(tmp_path):
    """A secret file OUTSIDE the session dir + a session with one legit file."""
    storage_root = tmp_path / "storage"
    sid = "sess-read"
    res_dir = storage_root / sid / "resources"
    (res_dir / "styles").mkdir(parents=True)
    (res_dir / "styles" / "ok.css").write_text("body{color:green}")
    secret = tmp_path / "secret.css"
    secret.write_text(SECRET)
    return str(storage_root), sid, secret


# ---------------------------------------------------------------------------
# 1. Arbitrary file read — read-site confinement (both modes)
# ---------------------------------------------------------------------------


class TestReadSiteConfinement:
    def _bad_refs(self, secret):
        rel_up = "../../../" + secret.name  # resources/ → sid/ → storage/ → tmp
        return [
            str(secret),                      # absolute
            rel_up,                           # ../ traversal
            rel_up.replace("/", "\\"),        # backslash variant
        ]

    def test_zip_mode_inline_css_never_reads_outside_session(self, tmp_path):
        from app.services.html_converter import inline_css_into_html

        storage_root, sid, secret = _make_secret(tmp_path)
        for ref in self._bad_refs(secret):
            html = f'<html><head><link rel="stylesheet" href="{ref}"></head><body></body></html>'
            out = inline_css_into_html(html, storage_root, sid, {}, "./")
            assert SECRET not in out, f"read outside session via {ref!r}"
            # Same reference smuggled through a filename-map VALUE.
            out = inline_css_into_html(
                '<html><head><link rel="stylesheet" href="./x/secret.css"></head></html>',
                storage_root, sid, {"https://evil/x.css": ref}, "./",
            )
            assert SECRET not in out, f"read outside session via map value {ref!r}"

        # Sanity: a legit in-session stylesheet is still inlined.
        ok = inline_css_into_html(
            '<html><head><link rel="stylesheet" href="./styles/ok.css"></head></html>',
            storage_root, sid, {}, "./",
        )
        assert "color:green" in ok

    def test_single_file_mode_never_reads_outside_session(self, tmp_path):
        from app.services.html_converter import convert_html_to_single_file

        storage_root, sid, secret = _make_secret(tmp_path)
        secret_b64 = base64.b64encode(SECRET.encode()).decode()
        for ref in self._bad_refs(secret):
            html = (
                f'<html><head><link rel="stylesheet" href="{ref}"></head>'
                f'<body><img src="{ref}"><script src="{ref}"></script></body></html>'
            )
            out = convert_html_to_single_file(
                html, "https://example.com/", storage_root, sid,
                filename_map={"https://evil/a.png": ref},
            )
            assert SECRET not in out and secret_b64 not in out, ref

    def test_symlink_escape_is_not_followed(self, tmp_path):
        from app.services.html_converter import inline_css_into_html

        storage_root, sid, secret = _make_secret(tmp_path)
        link = os.path.join(storage_root, sid, "resources", "styles", "link.css")
        os.symlink(str(secret), link)
        out = inline_css_into_html(
            '<html><head><link rel="stylesheet" href="./styles/link.css"></head></html>',
            storage_root, sid, {}, "./",
        )
        assert SECRET not in out

    def test_storage_map_value_outside_session_is_ignored(self, tmp_path):
        from app.services.html_converter import inline_css_into_html

        storage_root, sid, secret = _make_secret(tmp_path)
        out = inline_css_into_html(
            '<html><head><link rel="stylesheet" href="./styles/a.css"></head></html>',
            storage_root, sid, {}, "./",
            local_path_to_storage={"styles/a.css": str(secret)},
        )
        assert SECRET not in out


# ---------------------------------------------------------------------------
# 1 + 2. Filename-map route: value validation and MERGED caps
# ---------------------------------------------------------------------------


class TestFilenameMapRoute:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", [
        "/etc/passwd", "../../etc/passwd", "images/../../x", "images\\..\\x",
        "C:/Windows/win.ini", "images/a\x00.png", "",
    ])
    async def test_unsafe_values_rejected_422_and_map_untouched(self, sqlite_db, bad):
        from app.api.routes.resources import FilenameMapRequest, upload_filename_map

        _e, factory = sqlite_db
        await _seed(factory, filename_map={"https://e/k.png": "images/k.png"})
        async with factory() as db:
            with pytest.raises(HTTPException) as exc:
                await upload_filename_map(
                    "sess-sec",
                    body=FilenameMapRequest(map={"https://e/a.png": "images/a.png",
                                                 "https://e/b.png": bad}),
                    client=await _client(db), db=db,
                )
        assert exc.value.status_code == 422
        assert exc.value.detail["error"] == "invalid_filename_map"
        async with factory() as db:
            sess = (await db.execute(select(Session))).scalar_one()
        assert sess.filename_map == {"https://e/k.png": "images/k.png"}

    @pytest.mark.asyncio
    async def test_cap_enforced_on_merged_map(self, sqlite_db):
        from app.api.routes.resources import FilenameMapRequest, upload_filename_map
        from app.config import settings

        _e, factory = sqlite_db
        existing = {f"https://e/{i}.png": f"images/{i}.png" for i in range(4)}
        await _seed(factory, filename_map=existing)
        with patch.object(settings, "max_filename_map_entries", 5):
            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await upload_filename_map(
                        "sess-sec",
                        body=FilenameMapRequest(map={
                            "https://e/new1.png": "images/new1.png",
                            "https://e/new2.png": "images/new2.png",
                        }),
                        client=await _client(db), db=db,
                    )
        assert exc.value.status_code == 413
        assert exc.value.detail["map_entries"] == 6
        async with factory() as db:
            sess = (await db.execute(select(Session))).scalar_one()
        assert sess.filename_map == existing

    @pytest.mark.asyncio
    async def test_safe_values_merge(self, sqlite_db):
        from app.api.routes.resources import FilenameMapRequest, upload_filename_map

        _e, factory = sqlite_db
        await _seed(factory)
        async with factory() as db:
            resp = await upload_filename_map(
                "sess-sec",
                body=FilenameMapRequest(map={"https://e/a.png": "./images/a b.png"}),
                client=await _client(db), db=db,
            )
        assert resp.mappings_count == 1


# ---------------------------------------------------------------------------
# 3. Backslash ZIP entry names
# ---------------------------------------------------------------------------


class TestBackslashZipPaths:
    @pytest.mark.parametrize("raw,expected", [
        ("..\\..\\evil.txt", "evil.txt"),
        ("images\\photo.jpg", "images/photo.jpg"),
        ("images\\..\\..\\..\\x.js", "x.js"),
        ("C:\\Windows\\x.dll", "Windows/x.dll"),
        ("/abs/path.css", "abs/path.css"),
        ("a/\x00b", None),
    ])
    def test_sanitize_zip_path(self, raw, expected):
        from app.services.zip_assembler import sanitize_zip_path

        result = sanitize_zip_path(raw)
        assert result == expected
        if result:
            assert "\\" not in result and ".." not in result.split("/")

    @pytest.mark.asyncio
    async def test_resource_upload_normalizes_backslash_local_path(self, sqlite_db, tmp_path):
        from app.api.routes.resources import upload_resource
        from app.config import settings

        _e, factory = sqlite_db
        await _seed(factory)
        with patch.object(settings, "storage_root", str(tmp_path)), \
             patch("app.api.routes.resources.resource_upload_limiter") as lim:
            lim.is_allowed.return_value = (True, 0)
            async with factory() as db:
                resp = await upload_resource(
                    session_id="sess-sec", request=MagicMock(),
                    file=_AsyncUploadFile(b"abc"), path="..\\..\\evil\\x.js",
                    originalUrl="https://e/x.js", contentType="text/javascript",
                    x_content_gzipped=False, client=await _client(db), db=db,
                )
        assert "\\" not in resp.local_path
        assert ".." not in resp.local_path.split("/")

    def test_zip_entries_never_contain_backslash_or_traversal(self, tmp_path):
        import types
        import zipfile

        from app.services.zip_assembler import ZipAssemblerService

        storage_root = tmp_path / "s"
        sid = "zip-bs"
        (storage_root / sid / "resources").mkdir(parents=True)
        blob = storage_root / sid / "resources" / "u1"
        blob.write_bytes(b"x")
        svc = ZipAssemblerService(storage_root=str(storage_root))
        svc._update_progress = AsyncMock()
        svc._mark_failed = AsyncMock()
        res = types.SimpleNamespace(id="r1", local_path="..\\..\\evil.js",
                                    storage_path=str(blob))
        session = types.SimpleNamespace(url="https://e/", id=sid)

        import asyncio
        zip_path = asyncio.run(svc._assemble_zip(
            sid, MagicMock(), session, "<html></html>", {}, {}, {}, {}, None,
            all_resources=[res],
        ))
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
        assert "evil.js" in names
        assert all("\\" not in n and ".." not in n.split("/") for n in names)


# ---------------------------------------------------------------------------
# 5. Delete: DB commit BEFORE files are removed
# ---------------------------------------------------------------------------


class TestDeleteCommitOrdering:
    @pytest.mark.asyncio
    async def test_commit_failure_keeps_files_and_row(self, sqlite_db, tmp_path):
        from app.api.routes.sessions import delete_session
        from app.config import settings

        _e, factory = sqlite_db
        await _seed(factory, status=SessionStatus.READY)
        sdir = tmp_path / "sess-sec"
        sdir.mkdir()
        (sdir / "out.zip").write_bytes(b"zip")
        with patch.object(settings, "storage_root", str(tmp_path)):
            async with factory() as db:
                client = await _client(db)
                db.commit = AsyncMock(side_effect=RuntimeError("commit failed"))
                with pytest.raises(RuntimeError):
                    await delete_session("sess-sec", delete_cloud=False,
                                         client=client, db=db)
        assert (sdir / "out.zip").exists(), "files must survive a failed delete commit"
        async with factory() as db:
            assert (await db.execute(select(Session))).scalar_one_or_none() is not None

    @pytest.mark.asyncio
    async def test_success_commits_before_response(self, sqlite_db, tmp_path):
        from app.api.routes.sessions import delete_session
        from app.config import settings

        _e, factory = sqlite_db
        await _seed(factory, status=SessionStatus.READY)
        (tmp_path / "sess-sec").mkdir()
        with patch.object(settings, "storage_root", str(tmp_path)):
            async with factory() as db:
                resp = await delete_session("sess-sec", delete_cloud=False,
                                            client=await _client(db), db=db)
        assert resp["deleted"] is True
        async with factory() as db:  # fresh session — no caller commit
            assert (await db.execute(select(Session))).scalar_one_or_none() is None
        assert not (tmp_path / "sess-sec").exists()


# ---------------------------------------------------------------------------
# 10. Atomic session quota: re-measured under the session row lock
# ---------------------------------------------------------------------------


class TestAtomicQuota:
    @pytest.mark.asyncio
    async def test_resource_upload_remeasures_after_lock(self, sqlite_db, tmp_path):
        """A concurrent upload that commits between the fast pre-check and
        the lock must be seen by the locked re-measurement → 413, no row,
        no file."""
        from app.api.routes import resources as route
        from app.config import settings

        _e, factory = sqlite_db
        await _seed(factory)
        real_lock = route.lock_session_for_quota

        async def _lock_after_concurrent_commit(db, sid):
            async with factory() as other:  # the concurrent winner
                other.add(Resource(
                    session_id=sid, original_url="https://e/other.bin",
                    url_hash="h-other", local_path="other.bin",
                    storage_path=str(tmp_path / "o"), content_type="x/y",
                    size=900 * 1024,
                ))
                await other.commit()
            await real_lock(db, sid)

        with patch.object(settings, "storage_root", str(tmp_path)), \
             patch.object(settings, "max_session_size_mb", 1), \
             patch.object(route, "lock_session_for_quota", _lock_after_concurrent_commit), \
             patch.object(route, "resource_upload_limiter") as lim:
            lim.is_allowed.return_value = (True, 0)
            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await route.upload_resource(
                        session_id="sess-sec", request=MagicMock(),
                        file=_AsyncUploadFile(b"z" * (200 * 1024)), path="a.bin",
                        originalUrl="https://e/a.bin", contentType="x/y",
                        x_content_gzipped=False, client=await _client(db), db=db,
                    )
        assert exc.value.status_code == 413
        assert exc.value.detail["error"] == "session_size_exceeded"
        async with factory() as db:
            rows = (await db.execute(select(Resource))).scalars().all()
        assert [r.url_hash for r in rows] == ["h-other"]
        res_dir = tmp_path / "sess-sec" / "resources"
        assert not res_dir.exists() or os.listdir(res_dir) == []

    @pytest.mark.asyncio
    async def test_html_chunk_measured_under_lock(self, sqlite_db, tmp_path):
        from app.api.routes import html as route
        from app.api.routes.html import HtmlChunkRequest
        from app.config import settings

        _e, factory = sqlite_db
        await _seed(factory)
        real_lock = route.lock_session_for_quota

        async def _lock_after_concurrent_commit(db, sid):
            async with factory() as other:
                other.add(Resource(
                    session_id=sid, original_url="https://e/o", url_hash="h-o",
                    local_path="o", storage_path="o", content_type="x/y",
                    size=1024 * 1024,
                ))
                await other.commit()
            await real_lock(db, sid)

        with patch.object(settings, "storage_root", str(tmp_path)), \
             patch.object(settings, "max_session_size_mb", 1), \
             patch.object(route, "lock_session_for_quota", _lock_after_concurrent_commit):
            async with factory() as db:
                with pytest.raises(HTTPException) as exc:
                    await route.upload_html_chunk(
                        "sess-sec",
                        body=HtmlChunkRequest(html="<html>x</html>", scrollIndex=0),
                        client=await _client(db), db=db,
                    )
        assert exc.value.status_code == 413
        async with factory() as db:
            assert (await db.execute(select(HtmlChunk))).scalars().all() == []


# ---------------------------------------------------------------------------
# 9. HTML chunk slot uniqueness + merger mutated only after commit
# ---------------------------------------------------------------------------


class TestHtmlChunkSlot:
    @pytest.mark.asyncio
    async def test_db_rejects_second_row_for_same_slot(self, sqlite_db):
        _e, factory = sqlite_db
        await _seed(factory)
        async with factory() as db:
            for h in ("a", "b"):
                db.add(HtmlChunk(
                    session_id="sess-sec", page_type=PageType.MAIN,
                    page_url_hash="main", scroll_index=0, content_hash=h,
                    storage_path="p", size=1,
                ))
            with pytest.raises(IntegrityError):
                await db.flush()

    @pytest.mark.asyncio
    async def test_integrity_error_maps_to_409_without_file_or_merger_state(
        self, sqlite_db, tmp_path
    ):
        from app.api.routes import html as route
        from app.api.routes.html import HtmlChunkRequest
        from app.config import settings
        from app.services.html_merger import html_merger_service

        _e, factory = sqlite_db
        await _seed(factory)
        with patch.object(settings, "storage_root", str(tmp_path)):
            async with factory() as db:
                client = await _client(db)
                db.flush = AsyncMock(side_effect=IntegrityError("x", {}, Exception()))
                with pytest.raises(HTTPException) as exc:
                    await route.upload_html_chunk(
                        "sess-sec",
                        body=HtmlChunkRequest(html="<html>y</html>", scrollIndex=3),
                        client=client, db=db,
                    )
        assert exc.value.status_code == 409
        assert exc.value.detail["error"] == "chunk_conflict"
        assert not (tmp_path / "sess-sec" / "chunks").exists()
        assert html_merger_service.get_job("sess-sec", "main") is None

    @pytest.mark.asyncio
    async def test_commit_failure_leaves_no_merger_job(self, sqlite_db, tmp_path):
        from app.api.routes import html as route
        from app.api.routes.html import HtmlChunkRequest
        from app.config import settings
        from app.services.html_merger import html_merger_service

        _e, factory = sqlite_db
        await _seed(factory, session_id="sess-mrg")
        with patch.object(settings, "storage_root", str(tmp_path)):
            async with factory() as db:
                client = await _client(db)
                real_rollback = db.rollback
                db.commit = AsyncMock(side_effect=[None, RuntimeError("boom")])
                db.rollback = AsyncMock(side_effect=real_rollback)
                with pytest.raises(RuntimeError):
                    await route.upload_html_chunk(
                        "sess-mrg",
                        body=HtmlChunkRequest(html="<html>z</html>", scrollIndex=0),
                        client=client, db=db,
                    )
        assert html_merger_service.get_job("sess-mrg", "main") is None


# ---------------------------------------------------------------------------
# 11 + 13. Range handling and download CSP
# ---------------------------------------------------------------------------


class TestRangeRequests:
    @pytest.fixture
    def zip_file(self, tmp_path):
        p = tmp_path / "f.zip"
        p.write_bytes(bytes(range(100)))
        return str(p)

    async def _body(self, resp):
        out = b""
        async for chunk in resp.body_iterator:
            out += chunk
        return out

    @pytest.mark.asyncio
    async def test_suffix_range_returns_last_n_bytes(self, zip_file):
        from app.api.routes.download import _serve_range

        resp = _serve_range(zip_file, 100, "bytes=-10", "application/zip", "f.zip")
        assert resp.status_code == 206
        assert resp.headers["content-range"] == "bytes 90-99/100"
        assert await self._body(resp) == bytes(range(90, 100))
        assert resp.headers["content-security-policy"] == "sandbox"

    @pytest.mark.asyncio
    async def test_suffix_larger_than_file_returns_whole_file(self, zip_file):
        from app.api.routes.download import _serve_range

        resp = _serve_range(zip_file, 100, "bytes=-500", "application/zip", "f.zip")
        assert resp.status_code == 206
        assert resp.headers["content-range"] == "bytes 0-99/100"

    @pytest.mark.asyncio
    async def test_open_ended_and_explicit_ranges(self, zip_file):
        from app.api.routes.download import _serve_range

        resp = _serve_range(zip_file, 100, "bytes=95-", "application/zip", "f.zip")
        assert await self._body(resp) == bytes(range(95, 100))
        resp = _serve_range(zip_file, 100, "bytes=10-19", "application/zip", "f.zip")
        assert await self._body(resp) == bytes(range(10, 20))

    @pytest.mark.parametrize("header", [
        "bytes=-0", "bytes=-", "bytes=100-", "bytes=50-10", "bytes=abc",
        "bytes=0-1,5-6", "items=0-5", "bytes=--5",
    ])
    def test_invalid_ranges_are_416(self, zip_file, header):
        from app.api.routes.download import _serve_range

        resp = _serve_range(zip_file, 100, header, "application/zip", "f.zip")
        assert resp.status_code == 416
        assert resp.headers["content-range"] == "bytes */100"

    @pytest.mark.asyncio
    async def test_full_download_carries_csp_sandbox(self, sqlite_db, tmp_path):
        from fastapi import Request

        from app.api.routes.download import download_session

        _e, factory = sqlite_db
        await _seed(factory, status=SessionStatus.READY)
        out = tmp_path / "o.html"
        out.write_text("<script>alert(1)</script>")
        async with factory() as db:
            sess = (await db.execute(select(Session))).scalar_one()
            sess.zip_path = str(out)
            sess.options = {"singleFile": True}
            await db.commit()
        req = Request({"type": "http", "method": "GET", "headers": [], "path": "/"})
        async with factory() as db:
            resp = await download_session("sess-sec", req, client=None, db=db)
        assert resp.headers["content-security-policy"] == "sandbox"


# ---------------------------------------------------------------------------
# 4. Request body size middleware
# ---------------------------------------------------------------------------


class TestBodySizeLimit:
    def _app(self):
        from fastapi import FastAPI
        from pydantic import BaseModel

        from app.middleware.body_limit import BodySizeLimitMiddleware

        app = FastAPI()

        class Body(BaseModel):
            html: str

        @app.post("/api/v1/sessions/s/html")
        async def html(body: Body):
            return {"n": len(body.html)}

        app.add_middleware(BodySizeLimitMiddleware)
        return app

    @pytest.mark.asyncio
    async def test_content_length_over_limit_rejected_413(self):
        import httpx

        from app.config import settings

        with patch.object(settings, "max_json_body_mb", 1):
            transport = httpx.ASGITransport(app=self._app())
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                r = await c.post("/api/v1/sessions/s/html",
                                 json={"html": "x" * (2 * 1024 * 1024)})
                ok = await c.post("/api/v1/sessions/s/html", json={"html": "small"})
        assert r.status_code == 413
        assert r.json()["detail"]["error"] == "request_too_large"
        assert ok.status_code == 200

    @pytest.mark.asyncio
    async def test_chunked_body_over_limit_rejected_413(self):
        import httpx

        from app.config import settings

        async def gen():
            yield b'{"html": "'
            for _ in range(3):
                yield b"x" * (512 * 1024)
            yield b'"}'

        with patch.object(settings, "max_json_body_mb", 1):
            transport = httpx.ASGITransport(app=self._app())
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                r = await c.post("/api/v1/sessions/s/html", content=gen(),
                                 headers={"content-type": "application/json"})
        assert r.status_code == 413

    def test_html_chunk_cap_is_bounded(self):
        from app.config import Settings

        # mysql_connection_string is required (no credential default, D13);
        # pass a dummy DSN so the test does not depend on the environment.
        s = Settings(
            mysql_connection_string="mysql+aiomysql://test-user:test-password@localhost:3306/test",
            max_session_size_mb=1000,
        )
        assert s.max_html_chunk_size_mb <= s.max_html_chunk_size_cap_mb
        assert s.max_html_chunk_size_cap_mb < s.max_json_body_mb


# ---------------------------------------------------------------------------
# 8. Disk guard (507)
# ---------------------------------------------------------------------------


class TestDiskGuard:
    def test_rejects_with_507_above_threshold(self, monkeypatch):
        from app.config import settings
        from app.services import quota

        monkeypatch.setattr(settings, "disk_reject_uploads_threshold_pct", 90)
        monkeypatch.setattr(quota.psutil, "disk_usage",
                            lambda p: MagicMock(percent=93.0))
        quota.reset_disk_cache()
        with pytest.raises(HTTPException) as exc:
            quota.ensure_disk_capacity()
        assert exc.value.status_code == 507

        monkeypatch.setattr(quota.psutil, "disk_usage",
                            lambda p: MagicMock(percent=50.0))
        quota.reset_disk_cache()
        quota.ensure_disk_capacity()  # no raise

    @pytest.mark.asyncio
    async def test_aggressive_cleanup_spares_small_tenant(self, sqlite_db, tmp_path):
        """Above the threshold, the small tenant's near-expiry ready session
        goes first; the heavy client — the largest consumer but within the
        default per-client quota — is NOT singled out for its size (fair
        eviction order, server-public-launch-hardening D5; replaces the old
        largest-consumer-first ranking)."""
        from app.services.cleanup import CleanupService

        mb = 1024 * 1024
        _e, factory = sqlite_db
        now = datetime.now(UTC)
        async with factory() as db:
            db.add(Client(id="big", api_key_hash="hb"))
            db.add(Client(id="small", api_key_hash="hs"))
            # Small tenant: session expires in 2 days.
            db.add(Session(id="small-1", client_id="small", url="u",
                           status=SessionStatus.READY, total_size=100 * mb,
                           expires_at=now + timedelta(days=2),
                           created_at=now - timedelta(days=6)))
            # Heavy tenant: 3 x 1.4 GB = 4.2 GB total — below the default
            # 5120 MB quota — expiring in 20 days; big-0 is the oldest
            # READY session in the DB.
            for i in range(3):
                db.add(Session(id=f"big-{i}", client_id="big", url="u",
                               status=SessionStatus.READY, total_size=1400 * mb,
                               expires_at=now + timedelta(days=20),
                               created_at=now - timedelta(hours=3 - i)))
            await db.commit()

        svc = CleanupService(storage_root=str(tmp_path))
        usage = iter([90.0, 90.0, 85.0, 70.0] + [70.0] * 10)
        svc._get_disk_usage_pct = lambda: next(usage)
        async with factory() as db:
            await svc._aggressive_cleanup(db)
        async with factory() as db:
            left = {s.id for s in (await db.execute(select(Session))).scalars()}
        assert "small-1" not in left  # nearest expiry went first
        assert left == {"big-0", "big-1", "big-2"}  # in-quota heavy client untouched


# ---------------------------------------------------------------------------
# 7. Mandatory mTLS
# ---------------------------------------------------------------------------


class TestMandatoryMtls:
    def test_missing_certs_with_addr_is_startup_error(self, monkeypatch):
        from app.config import settings
        from app.services import archive_client, auth_client

        monkeypatch.setattr(settings, "grpc_allow_insecure", False)
        monkeypatch.setattr(settings, "archive_service_addr", "archive:50052")
        monkeypatch.setattr(settings, "archive_ca_cert", "")
        monkeypatch.setattr(settings, "archive_client_key", "")
        monkeypatch.setattr(settings, "archive_client_cert", "")
        monkeypatch.setattr(settings, "auth_service_addr", "auth:50051")
        monkeypatch.setattr(settings, "auth_ca_cert", "/nonexistent/ca.pem")
        monkeypatch.setattr(settings, "auth_client_key", "")
        monkeypatch.setattr(settings, "auth_client_cert", "")
        assert archive_client.validate_config()
        assert auth_client.validate_config()

    def test_explicit_dev_opt_in_allows_plaintext(self, monkeypatch):
        from app.config import settings
        from app.services import archive_client

        monkeypatch.setattr(settings, "grpc_allow_insecure", True)
        monkeypatch.setattr(settings, "archive_service_addr", "archive:50052")
        for k in ("archive_ca_cert", "archive_client_key", "archive_client_cert"):
            monkeypatch.setattr(settings, k, "")
        assert archive_client.validate_config() == []

    def test_no_channel_without_certs_or_opt_in(self, monkeypatch):
        from app.config import settings
        from app.services.grpc_tls import make_channel

        monkeypatch.setattr(settings, "grpc_allow_insecure", False)
        assert make_channel("svc", "h:1", "", "", "", []) is None

    def test_unconfigured_service_is_fine(self, monkeypatch):
        from app.config import settings
        from app.services import auth_client

        monkeypatch.setattr(settings, "auth_service_addr", "")
        assert auth_client.validate_config() == []
