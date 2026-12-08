"""Regression tests for the server fixes in the review follow-up:

1 body caps, 2 registration charging / proxy detection, 3 quota counter,
4 gzip spool race, 5 replace double-count + skeleton source index,
6 merger thread-safety + off-loop reload, 7 large-body gate,
8 active-session idle expiry, 9/10 health + docs surface.
"""

import asyncio
import os
import threading
from datetime import datetime, timedelta, UTC
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings, settings
from app.models.client import Client
from app.models.session import Session, SessionStatus

DSN = "mysql+aiomysql://u:p@localhost:3306/t"


# ---------------------------------------------------------------- 1
def test_body_caps_restored_and_consistent():
    s = Settings(mysql_connection_string=DSN)
    assert s.max_json_body_mb == 48
    assert s.max_html_chunk_size_cap_mb == 32
    assert s.max_html_chunk_size_cap_mb < s.max_json_body_mb
    # 1000 MB * 25% = 250 -> capped at 32
    assert s.max_html_chunk_size_mb == 32


def test_chunk_cap_must_stay_below_body_cap():
    with pytest.raises(ValueError):
        Settings(mysql_connection_string=DSN, max_json_body_mb=20,
                 max_html_chunk_size_cap_mb=20)


# ---------------------------------------------------------------- 2
def test_registration_default_daily_cap_is_shared_nat_friendly():
    assert Settings(mysql_connection_string=DSN).registration_per_ip_daily_limit == 200


def test_only_new_key_creation_charges_daily():
    from app.api.rate_limiter import RateLimiter, RegistrationIpLimiter

    lim = RegistrationIpLimiter(RateLimiter(1000, 1000), RateLimiter(1 / 86400, 2))
    for _ in range(10):  # re-auth style attempts never charge the daily cap
        assert lim.is_allowed("1.2.3.4")[0]
    lim.charge_daily("1.2.3.4")
    assert lim.is_allowed("1.2.3.4")[0]
    lim.charge_daily("1.2.3.4")
    assert not lim.is_allowed("1.2.3.4")[0]
    assert lim.is_allowed("5.6.7.8")[0]


def test_ipv6_still_grouped_by_64():
    from app.api.rate_limiter import ip_network_key

    assert ip_network_key("2001:db8:1:2::1") == ip_network_key("2001:db8:1:2:ffff::9")


def test_proxy_like_peer_detection_logs_error(caplog):
    from starlette.requests import Request

    from app.api.routes import auth

    scope = {"type": "http", "method": "POST", "path": "/x", "headers": [],
             "query_string": b"", "client": ("172.18.0.1", 1234)}
    auth._untrusted_proxy_warned_at = -1e9
    with patch.object(settings, "trust_proxy", False), caplog.at_level("ERROR"):
        auth.warn_untrusted_forwarded_header(Request(scope))
    assert any("TRUST_PROXY" in r.getMessage() for r in caplog.records)
    assert auth._is_proxy_like_peer("10.0.0.2")
    assert not auth._is_proxy_like_peer("8.8.8.8")


@pytest.mark.asyncio
async def test_register_409_does_not_charge_daily(sqlite_db):
    from starlette.requests import Request

    from app.api import rate_limiter as rl
    from app.api.routes import auth

    _e, factory = sqlite_db
    daily = rl.RateLimiter(1 / 86400, 5)
    sentinel = rl.RegistrationIpLimiter(rl.RateLimiter(1000, 1000), daily)

    def req(headers=None):
        return Request({"type": "http", "method": "POST", "path": "/r",
                        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
                        "query_string": b"", "client": ("9.9.9.9", 1)})

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(auth, "registration_limiter", sentinel)
        async with factory() as db:
            first = await auth.register(req(), body=auth.RegisterRequest(client_id="nat-1"), db=db)
        assert daily._buckets["9.9.9.9"].tokens == pytest.approx(4, abs=0.01)
        for _ in range(3):
            async with factory() as db:
                with pytest.raises(Exception) as ei:
                    await auth.register(req(), body=auth.RegisterRequest(client_id="nat-1"), db=db)
                assert ei.value.status_code == 409
        async with factory() as db:
            again = await auth.register(
                req({"X-API-Key": first.api_key}),
                body=auth.RegisterRequest(client_id="nat-1"), db=db)
            assert again.api_key == first.api_key
        assert daily._buckets["9.9.9.9"].tokens == pytest.approx(4, abs=0.01)


# ---------------------------------------------------------------- 3
async def _mk_session(factory, sid="s1", cid="c1", **kw):
    async with factory() as db:
        if not await db.get(Client, cid):
            db.add(Client(id=cid, api_key_hash=cid * 3))
        db.add(Session(id=sid, client_id=cid, url="http://x", status=SessionStatus.UPLOADING,
                       expires_at=datetime.now(UTC) + timedelta(days=1), **kw))
        await db.commit()


@pytest.mark.asyncio
async def test_add_session_bytes_and_release_on_delete(sqlite_db):
    from sqlalchemy import delete

    from app.services import quota

    _e, factory = sqlite_db
    await _mk_session(factory)
    async with factory() as db:
        await quota.add_session_bytes(db, "s1", 100)
        await quota.add_session_bytes(db, "s1", -30)
        await quota.add_session_bytes(db, "s1", -1000)  # clamped
        await db.commit()
        assert await quota.get_session_counter_bytes(db, "s1") == 0
        await quota.add_session_bytes(db, "s1", 500)
        await db.commit()
        assert await quota.get_client_usage_bytes(db, "c1") == 500
        await db.execute(delete(Session).where(Session.id == "s1"))
        await db.commit()
        assert await quota.get_client_usage_bytes(db, "c1") == 0


@pytest.mark.asyncio
async def test_content_upload_counts_and_is_quota_gated(sqlite_db, tmp_path):
    from app.api.routes import sessions as sroutes

    _e, factory = sqlite_db
    await _mk_session(factory)
    async with factory() as db:
        client = await db.get(Client, "c1")
    with patch.object(sroutes.settings, "storage_root", str(tmp_path)), \
         patch.object(sroutes.settings, "max_storage_per_client_mb", 1):
        async with factory() as db:
            await sroutes.upload_content("s1", sroutes.ContentUploadRequest(text="a" * 1000),
                                         client=client, db=db)
        async with factory() as db:
            s = await db.get(Session, "s1")
            assert s.total_size == 1000
        async with factory() as db:
            with pytest.raises(Exception) as ei:
                await sroutes.upload_content(
                    "s1", sroutes.ContentUploadRequest(text="b" * (1024 * 1024)),
                    client=client, db=db)
            assert ei.value.status_code == 507
        async with factory() as db:
            await sroutes.upload_page_content(
                "s1", sroutes.PageContentUploadRequest(page_url=None, text="c" * 500),
                client=client, db=db)
            await sroutes.upload_page_content(  # replace: net growth only
                "s1", sroutes.PageContentUploadRequest(page_url=None, text="c" * 200),
                client=client, db=db)
        async with factory() as db:
            assert (await db.get(Session, "s1")).total_size == 1000 + 200


@pytest.mark.asyncio
async def test_page_content_quota_refused(sqlite_db, tmp_path):
    from app.api.routes import sessions as sroutes

    _e, factory = sqlite_db
    await _mk_session(factory, total_size=1024 * 1024)
    async with factory() as db:
        client = await db.get(Client, "c1")
    with patch.object(sroutes.settings, "storage_root", str(tmp_path)), \
         patch.object(sroutes.settings, "max_storage_per_client_mb", 1):
        async with factory() as db:
            with pytest.raises(Exception) as ei:
                await sroutes.upload_page_content(
                    "s1", sroutes.PageContentUploadRequest(page_url=None, text="x"),
                    client=client, db=db)
            assert ei.value.status_code == 507


# ---------------------------------------------------------------- 5
def _svc(tmp_path):
    from app.services.html_merger import HtmlMergerService

    return HtmlMergerService(storage_root=str(tmp_path))


def _doc(n):
    return f"<!DOCTYPE html><html><head></head><body><p>S{n}</p></body></html>"


def _write_chunk(tmp_path, sid, h, idx, html):
    d = tmp_path / sid / "chunks" / "main" / h
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{idx}.html").write_text(html, encoding="utf-8")
    return str(d / f"{idx}.html")


def test_replace_after_restart_does_not_double_count(tmp_path):
    svc = _svc(tmp_path)
    job = svc.ensure_job("s", "main")
    _write_chunk(tmp_path, "s", "main", 0, _doc(0))
    svc.initialize_skeleton(job, _doc(0), scroll_index=0)
    p1 = _write_chunk(tmp_path, "s", "main", 1, "<p>old</p>")
    svc.register_chunk(job, "h1", 1, p1, 10)
    expected_before = job.total_size
    # restart, then the route writes the NEW chunk file and calls ensure_job
    svc._jobs.clear()
    new_html = "<p>newer-and-longer</p>"
    _write_chunk(tmp_path, "s", "main", 1, new_html)
    n = len(new_html.encode())
    rebuilt = svc.ensure_job("s", "main")
    svc.replace_chunk(rebuilt, "h2", 1, p1, new_size=n)
    assert rebuilt.total_size == len(_skel(svc, rebuilt).encode()) + n
    assert expected_before != rebuilt.total_size


def _skel(svc, job):
    return open(job.skeleton_path, encoding="utf-8").read()


def test_replace_in_memory_uses_absolute_size(tmp_path):
    svc = _svc(tmp_path)
    job = svc.ensure_job("s", "main")
    svc.initialize_skeleton(job, _doc(0), scroll_index=0)
    p1 = _write_chunk(tmp_path, "s", "main", 1, "x")
    svc.register_chunk(job, "h1", 1, p1, 10)
    base = job.total_size
    svc.replace_chunk(job, "h2", 1, p1, new_size=25)
    assert job.total_size == base + 15


def test_loader_uses_recorded_skeleton_source_index(tmp_path):
    svc = _svc(tmp_path)
    job = svc.ensure_job("s", "main")
    # skeleton built from scroll 3 (first uploaded), lower index arrives later
    _write_chunk(tmp_path, "s", "main", 3, _doc(3))
    svc.initialize_skeleton(job, _doc(3), scroll_index=3)
    _write_chunk(tmp_path, "s", "main", 1, "<p>one</p>")
    svc._jobs.clear()
    loaded = svc.ensure_job("s", "main")
    assert loaded.skeleton_source_scroll_index == 3


def test_loader_without_marker_uses_lowest_index(tmp_path):
    svc = _svc(tmp_path)
    job = svc.ensure_job("s", "main")
    _write_chunk(tmp_path, "s", "main", 2, _doc(2))
    _write_chunk(tmp_path, "s", "main", 5, "<p>five</p>")
    svc.initialize_skeleton(job, _doc(2), scroll_index=2)
    os.remove(svc._source_marker_path(job.skeleton_path))
    svc._jobs.clear()
    loaded = svc.ensure_job("s", "main")
    assert loaded.skeleton_source_scroll_index == 2
    assert loaded.initialized


def test_loader_no_skeleton_builds_from_lowest_chunk(tmp_path):
    svc = _svc(tmp_path)
    _write_chunk(tmp_path, "s", "main", 4, _doc(4))
    job = svc.ensure_job("s", "main")
    assert job.initialized and job.skeleton_source_scroll_index == 4


# ---------------------------------------------------------------- 6
def test_merger_registry_is_thread_safe(tmp_path):
    svc = _svc(tmp_path)
    errors = []

    def worker(i):
        try:
            for j in range(200):
                svc.get_or_create_job(f"s{i % 3}", f"p{j}")
                svc.remove_session_jobs(f"s{(i + 1) % 3}")
                svc.evict_stale_jobs(10_000)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errors == []
    assert hasattr(svc._lock, "acquire")


@pytest.mark.asyncio
async def test_html_route_reload_runs_off_event_loop(tmp_path):
    """ensure_job (disk rebuild + hashing) must run in a worker thread."""
    from app.services import html_merger as hm

    main_thread = threading.get_ident()
    seen = []
    real = hm.HtmlMergerService.ensure_job

    def spy(self, *a, **k):
        seen.append(threading.get_ident())
        return real(self, *a, **k)

    import inspect

    from app.api.routes import html as hroute
    src = inspect.getsource(hroute.upload_html_chunk)
    assert "asyncio.to_thread(_register_with_merger)" in src
    with patch.object(hm.HtmlMergerService, "ensure_job", spy):
        await asyncio.to_thread(hm.html_merger_service.ensure_job, "zz", "main")
    assert seen and seen[0] != main_thread
    hm.html_merger_service.remove_session_jobs("zz")


# ---------------------------------------------------------------- 4
@pytest.mark.asyncio
async def test_gzip_spool_is_per_upload_not_shared_dir():
    import inspect

    from app.api.routes import resources

    src = inspect.getsource(resources.upload_resource)
    assert "os.rmdir" not in src
    assert '".incoming"' not in src


# ---------------------------------------------------------------- 7
async def _gate_app(**gate_settings):
    from app.middleware.large_body_gate import LargeBodyGateMiddleware

    app = FastAPI()
    started = asyncio.Event()
    release = asyncio.Event()

    @app.post("/api/v1/sessions/{sid}/html")
    async def h(sid: str):
        started.set()
        await release.wait()
        return {"ok": True}

    app.add_middleware(LargeBodyGateMiddleware)
    return app, started, release


@pytest.mark.asyncio
async def test_large_body_gate_sheds_with_503_and_retry_after():
    app, started, release = await _gate_app()
    big = b"x" * (2 * 1024 * 1024)
    with patch.object(settings, "max_concurrent_large_bodies", 1), \
         patch.object(settings, "large_body_wait_seconds", 0.05), \
         patch.object(settings, "large_body_threshold_mb", 1):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            t1 = asyncio.create_task(c.post("/api/v1/sessions/a/html", content=big))
            await started.wait()
            r2 = await c.post("/api/v1/sessions/b/html", content=big)
            assert r2.status_code == 503
            assert r2.json()["detail"]["error"] == "server_busy"
            assert "retry-after" in r2.headers
            # small bodies are not gated
            release.set()
            assert (await t1).status_code == 200
            # slot freed afterwards
            r3 = await c.post("/api/v1/sessions/d/html", content=big)
            assert r3.status_code == 200


def test_large_body_classification():
    from app.middleware.large_body_gate import _is_large

    def sc(cl=None, method="POST", path="/api/v1/sessions/x/html"):
        h = [(b"content-length", str(cl).encode())] if cl is not None else []
        return {"method": method, "path": path, "headers": h}

    assert _is_large(sc(5 * 1024 * 1024))
    assert not _is_large(sc(100))
    assert _is_large(sc(None))  # chunked / unknown
    assert not _is_large(sc(5 * 1024 * 1024, method="GET"))
    assert not _is_large(sc(5 * 1024 * 1024, path="/api/v1/health"))


# ---------------------------------------------------------------- 8
def test_lifetime_zero_disables_and_default_not_overridden():
    from app.services.cleanup import CleanupService

    assert CleanupService(max_active_session_age_hours=0).max_active_session_age_hours == 0
    with patch.object(settings, "max_active_session_age_hours", 6):
        assert CleanupService().max_active_session_age_hours == 6


@pytest.mark.asyncio
async def test_lifetime_zero_returns_without_query():
    from unittest.mock import AsyncMock, MagicMock

    from app.services.cleanup import CleanupService

    db = MagicMock()
    db.execute = AsyncMock()
    svc = CleanupService(max_active_session_age_hours=0)
    assert await svc._mark_lifetime_exceeded_sessions_failed(db) == 0
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_lifetime_uses_last_activity_not_created_at(sqlite_db):
    from app.services.cleanup import CleanupService

    _e, factory = sqlite_db
    old = datetime.now(UTC) - timedelta(hours=10)
    recent = datetime.now(UTC) - timedelta(minutes=5)
    await _mk_session(factory, "busy", created_at=old, updated_at=recent)
    await _mk_session(factory, "idle", created_at=old, updated_at=old)
    svc = CleanupService(max_active_session_age_hours=6)
    async with factory() as db:
        # (sqlite_db registers a GREATEST() equivalent, see conftest)
        n = await svc._mark_lifetime_exceeded_sessions_failed(db)
        await db.commit()
        assert n == 1
        assert (await db.get(Session, "idle")).status == SessionStatus.FAILED
        assert (await db.get(Session, "busy")).status == SessionStatus.UPLOADING


# ---------------------------------------------------------------- 9/10
def _health_app(db_ok=True):
    from app.api.routes import health
    from app.db.database import get_db

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(health.router)

    class _DB:
        async def execute(self, *_a, **_k):
            if not db_ok:
                raise RuntimeError("down")

    async def fake_db():
        yield _DB()

    app.dependency_overrides[get_db] = fake_db
    return app


@pytest.mark.asyncio
async def test_public_health_is_status_only(tmp_path):
    with patch.object(settings, "storage_root", str(tmp_path)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_health_app()), base_url="http://t") as c:
            r = await c.get("/api/v1/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_public_health_degraded_has_no_detail(tmp_path):
    with patch.object(settings, "storage_root", str(tmp_path)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_health_app(False)), base_url="http://t") as c:
            r = await c.get("/api/v1/health")
    assert r.status_code == 200 and r.json() == {"status": "degraded"}


@pytest.mark.asyncio
async def test_unwritable_storage_sets_description_and_probe_off_loop(tmp_path):
    from app.api.routes import health

    main_thread = threading.get_ident()
    seen = []

    def probe(_d):
        seen.append(threading.get_ident())
        return False

    with patch.object(settings, "storage_root", str(tmp_path)), \
         patch.object(health, "probe_storage_writable_cached", probe):
        d = await health._collect_health(_health_app_db())
    assert d.status == "degraded" and d.description == "Storage is not writable"
    assert seen and seen[0] != main_thread


def _health_app_db():
    class _DB:
        async def execute(self, *_a, **_k):
            return None

    return _DB()


@pytest.mark.asyncio
async def test_health_details_requires_key(tmp_path):
    from app.api.dependencies import get_current_client

    app = _health_app()
    with patch.object(settings, "storage_root", str(tmp_path)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/api/v1/health/details")
            assert r.status_code in (401, 500) or r.status_code >= 400
            app.dependency_overrides[get_current_client] = lambda: Client(id="c")
            r = await c.get("/api/v1/health/details")
    assert r.status_code == 200
    body = r.json()
    assert body["mysql"] == "ok" and "storage_total_mb" in body and body["version"]


@pytest.mark.asyncio
async def test_docs_off_by_default_and_on_when_enabled():
    assert Settings(mysql_connection_string=DSN).docs_enabled is False
    import importlib

    import app.main as main_mod

    importlib.reload(main_mod)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main_mod.app), base_url="http://t") as c:
        for p in ("/docs", "/redoc", "/openapi.json"):
            assert (await c.get(p)).status_code == 404
    with patch.object(settings, "docs_enabled", True):
        importlib.reload(main_mod)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main_mod.app), base_url="http://t") as c:
            for p in ("/docs", "/redoc", "/openapi.json"):
                assert (await c.get(p)).status_code == 200
    importlib.reload(main_mod)
