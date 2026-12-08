"""PagePocket storage-full handling (server side).

Covers:
  * archive_client classification: ``exhausted:size|`` -> storage_full,
    ``exhausted:quota|`` -> page_quota, both fail immediately (no retry);
    message-size and generic failures keep their behaviour;
  * the ``cloud_error_code`` column + migration 011 (reversible);
  * the /status response fields (cloud_error_code, fallback_zip);
  * the cloud-failure ZIP fallback for single-file and multi-page sessions,
    on a classified storage_full failure and on a generic/unexpected one.
"""

import asyncio
import importlib.util
import os
import sys
import types
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.services.zip_assembler import ZipAssemblerService

_PROTO_DIR = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "pagepocket", "shared", "proto_generated",
))
if os.path.isdir(_PROTO_DIR) and _PROTO_DIR not in sys.path:
    sys.path.insert(0, _PROTO_DIR)


class FakeRpcError(Exception):
    def __init__(self, code, details):
        super().__init__(details)
        self._code = code
        self._details = details

    def code(self):
        return self._code

    def details(self):
        return self._details


def _push(monkeypatch, stub, **kw):
    pytest.importorskip("archive_pb2", reason="proto stubs not available")
    from app.services import archive_client

    monkeypatch.setattr(archive_client, "_get_stub", lambda: stub)
    return archive_client.push_to_archive(
        user_id="u", session_id=kw.pop("session_id", "s"),
        url="https://example.com", title="T", html_content=b"x", assets=[],
    )


class TestQuotaClassification:
    @pytest.mark.parametrize(
        "details,code,message",
        [
            ("exhausted:size|Storage limit reached", "storage_full",
             "PagePocket storage is full"),
            ("exhausted:quota|Monthly page limit reached", "page_quota",
             "Monthly PagePocket page limit reached"),
        ],
    )
    def test_quota_failures_fail_immediately(
        self, monkeypatch, details, code, message,
    ):
        from app.services import archive_client

        def _no_sleep(_s):
            raise AssertionError("quota failures must not sleep/retry")

        monkeypatch.setattr(archive_client.time, "sleep", _no_sleep)
        stub = MagicMock()
        stub.IngestPage.side_effect = FakeRpcError("RESOURCE_EXHAUSTED", details)

        result = _push(monkeypatch, stub, session_id=f"s-{code}")

        assert result.page_id is None
        assert result.error_code == code
        assert result.error == message
        assert "exhausted" not in result.error  # no internals leaked
        assert stub.IngestPage.call_count == 1

    def test_grpc_statuscode_enum_form(self, monkeypatch):
        grpc = pytest.importorskip("grpc")
        from app.services import archive_client

        monkeypatch.setattr(archive_client.time, "sleep", lambda _s: None)
        stub = MagicMock()
        stub.IngestPage.side_effect = FakeRpcError(
            grpc.StatusCode.RESOURCE_EXHAUSTED, "exhausted:size|Storage limit reached",
        )
        result = _push(monkeypatch, stub, session_id="s-enum")
        assert result.error_code == "storage_full"
        assert stub.IngestPage.call_count == 1

    def test_message_size_keeps_existing_behaviour(self, monkeypatch):
        from app.services import archive_client

        monkeypatch.setattr(archive_client.time, "sleep", lambda _s: None)
        stub = MagicMock()
        stub.IngestPage.side_effect = FakeRpcError(
            "RESOURCE_EXHAUSTED", "Sent message larger than max (5 vs. 4)",
        )
        result = _push(monkeypatch, stub, session_id="s-size")
        assert "cloud limit" in result.error
        assert result.error_code == "upload_failed"
        assert stub.IngestPage.call_count == 1

    def test_generic_failure_retries_and_is_upload_failed(self, monkeypatch):
        from app.services import archive_client

        monkeypatch.setattr(archive_client.time, "sleep", lambda _s: None)
        stub = MagicMock()
        stub.IngestPage.side_effect = FakeRpcError("UNAVAILABLE", "boom internal")
        result = _push(monkeypatch, stub, session_id="s-generic")
        assert stub.IngestPage.call_count == 3
        assert result.error_code == "upload_failed"
        assert result.error.startswith("Cloud upload failed")
        assert "boom internal" not in result.error

    @pytest.mark.parametrize(
        "details,code",
        [
            ("Storage limit reached", "storage_full"),
            ("Monthly page limit reached", "page_quota"),
        ],
    )
    def test_legacy_unprefixed_prose_classified_without_retry(
        self, monkeypatch, details, code,
    ):
        from app.services import archive_client

        def _no_sleep(_s):
            raise AssertionError("quota failures must not sleep/retry")

        monkeypatch.setattr(archive_client.time, "sleep", _no_sleep)
        stub = MagicMock()
        stub.IngestPage.side_effect = FakeRpcError("RESOURCE_EXHAUSTED", details)
        result = _push(monkeypatch, stub, session_id=f"s-legacy-{code}")
        assert result.error_code == code
        assert stub.IngestPage.call_count == 1

    def test_legacy_prose_requires_resource_exhausted(self, monkeypatch):
        from app.services import archive_client

        monkeypatch.setattr(archive_client.time, "sleep", lambda _s: None)
        stub = MagicMock()
        stub.IngestPage.side_effect = FakeRpcError("UNAVAILABLE", "Storage limit reached")
        result = _push(monkeypatch, stub, session_id="s-legacy-other")
        assert stub.IngestPage.call_count == 3
        assert result.error_code == "upload_failed"

    def test_generic_resource_exhausted_retried_upload_failed(self, monkeypatch):
        from app.services import archive_client

        monkeypatch.setattr(archive_client.time, "sleep", lambda _s: None)
        stub = MagicMock()
        stub.IngestPage.side_effect = FakeRpcError("RESOURCE_EXHAUSTED", "Server busy")
        result = _push(monkeypatch, stub, session_id="s-busy")
        assert stub.IngestPage.call_count == 3
        assert result.error_code == "upload_failed"


class TestMigration011:
    def _load(self):
        path = (
            Path(__file__).resolve().parents[1] / "app" / "db" / "migrations"
            / "versions" / "011_session_cloud_error_code.py"
        )
        spec = importlib.util.spec_from_file_location("mig011", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_chain_and_head(self):
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        mod = self._load()
        assert (mod.revision, mod.down_revision) == ("011", "010")
        server_dir = Path(__file__).resolve().parents[1]
        cfg = Config(str(server_dir / "alembic.ini"))
        cfg.set_main_option(
            "script_location", str(server_dir / "app" / "db" / "migrations"),
        )
        assert ScriptDirectory.from_config(cfg).get_current_head() == "011"

    def test_upgrade_and_downgrade_round_trip(self):
        import sqlalchemy as sa
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        mod = self._load()
        engine = sa.create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE sessions (id VARCHAR(36))"))
            with patch.object(mod, "op", Operations(MigrationContext.configure(conn))):
                mod.upgrade()
                cols = {c["name"]: c for c in sa.inspect(conn).get_columns("sessions")}
                assert "cloud_error_code" in cols
                assert cols["cloud_error_code"]["nullable"] is True
                mod.downgrade()
                assert "cloud_error_code" not in {
                    c["name"] for c in sa.inspect(conn).get_columns("sessions")
                }

    def test_model_has_column(self):
        from app.models.session import Session

        col = Session.__table__.c.cloud_error_code
        assert col.nullable is True
        assert col.type.length == 32


class TestStatusResponse:
    def test_schema_defaults(self):
        from app.api.routes.sessions import SessionStatusResponse

        resp = SessionStatusResponse(id="x", status="ready", url="https://e.com")
        assert resp.cloud_error_code is None
        assert resp.fallback_zip is False

    @pytest.mark.asyncio
    async def test_status_exposes_code_and_fallback_flag(self, sqlite_db, tmp_path):
        from sqlalchemy import select

        from app.api.routes.sessions import get_session_status
        from app.models.client import Client
        from app.models.session import Session, SessionStatus

        zip_file = tmp_path / "out.zip"
        zip_file.write_bytes(b"PK")
        _engine, factory = sqlite_db
        async with factory() as db:
            db.add(Client(id="c1", api_key="k", api_key_hash=Client.hash_key("k")))
            expires = datetime.now(UTC) + timedelta(days=1)
            db.add(Session(
                id="fb", client_id="c1", url="https://e.com",
                status=SessionStatus.READY, zip_path=str(zip_file),
                pagepocket_user_id="u1", cloud_status="failed",
                cloud_error="PagePocket storage is full",
                cloud_error_code="storage_full", expires_at=expires,
            ))
            db.add(Session(
                id="ok", client_id="c1", url="https://e.com",
                status=SessionStatus.READY, zip_path=None,
                pagepocket_user_id="u1", cloud_status="success",
                cloud_page_id="p1", expires_at=expires,
            ))
            db.add(Session(
                id="local", client_id="c1", url="https://e.com",
                status=SessionStatus.READY, zip_path=str(zip_file),
                cloud_status="failed", cloud_error="x",
                cloud_error_code="upload_failed", expires_at=expires,
            ))
            await db.commit()
            client = (await db.execute(
                select(Client).where(Client.id == "c1")
            )).scalar_one()
            req = types.SimpleNamespace(base_url="http://test/")

            fb = await get_session_status("fb", request=req, client=client, db=db)
            ok = await get_session_status("ok", request=req, client=client, db=db)
            local = await get_session_status("local", request=req, client=client, db=db)

        assert fb.status == "ready"
        assert fb.cloud_status == "failed"
        assert fb.cloud_error == "PagePocket storage is full"
        assert fb.cloud_error_code == "storage_full"
        assert fb.fallback_zip is True
        assert fb.output_type == "zip"
        assert fb.download_url.endswith("/api/v1/sessions/fb/download")
        assert ok.cloud_error_code is None and ok.fallback_zip is False
        # Same visibility rule as cloud_error: hidden without a cloud identity.
        assert local.cloud_error is None
        assert local.cloud_error_code is None and local.fallback_zip is False


# ---------------------------------------------------------------------------
# Fallback ZIP — real assemble_session pipeline with a stubbed push
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value

    def all(self):
        return []


class _DB:
    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, _stmt):
        return _Result(self._session)

    async def flush(self):
        pass


def _cloud_session(session_id, options):
    return types.SimpleNamespace(
        id=session_id, url="https://example.com/page", status="assembling",
        assembly_phase="assembling_zip", assembly_progress_pct=0,
        options=options, pagepocket_user_id="user-1", pagepocket_plan="free",
        cloud_status=None, cloud_page_id=None, cloud_error=None,
        cloud_error_code=None, zip_path=None, error_message=None, filename_map={},
    )


def _run(assembler, session, linked=None, push=None):
    from app.services import zip_assembler as za
    from app.services.html_converter import html_converter_service
    from app.services.html_merger import MergeResult

    main_html = (
        "<!DOCTYPE html><html><head><title>Cloud Page</title></head>"
        "<body><p>hello</p></body></html>"
    )
    merge = {"main": MergeResult(success=True, html=main_html)}
    for h, (html, url) in (linked or {}).items():
        merge[h] = MergeResult(success=True, html=html, page_url=url)

    async def _none(*a, **k):
        return []

    async def _noop(*a, **k):
        pass

    ident = lambda html, *a, **k: html

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(za.html_merger_service, "merge_session", lambda sid: merge)
        mp.setattr(assembler, "_get_all_resources", _none)
        mp.setattr(assembler, "_get_resources_by_prefix", _none)
        mp.setattr(assembler, "_update_progress", _noop)
        mp.setattr(assembler, "_build_cloud_assets", _none)
        mp.setattr(html_converter_service, "convert_html", ident)
        mp.setattr(html_converter_service, "convert_linked_page_html", ident)
        mp.setattr(html_converter_service, "inline_css_into_html", ident)
        mp.setattr("app.services.archive_client.push_to_archive", push)
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(
                assembler.assemble_session(session.id, lambda: _DB(session))
            )
        finally:
            loop.close()


def _storage_full(**_kw):
    from app.services.archive_client import CloudPushResult

    return CloudPushResult(
        error="PagePocket storage is full", error_code="storage_full",
    )


def _generic_fail(**_kw):
    from app.services.archive_client import CloudPushResult

    return CloudPushResult(error="Cloud upload failed (UNAVAILABLE)")


def _raises(**_kw):
    raise RuntimeError("unexpected internal detail")


@pytest.fixture
def assembler(tmp_path):
    return ZipAssemblerService(storage_root=str(tmp_path))


def _prepare(tmp_path, sid):
    os.makedirs(os.path.join(str(tmp_path), sid), exist_ok=True)


class TestFallbackZip:
    @pytest.mark.parametrize(
        "push,code,error",
        [
            (_storage_full, "storage_full", "PagePocket storage is full"),
            (_generic_fail, "upload_failed", "Cloud upload failed (UNAVAILABLE)"),
            (_raises, "upload_failed", "Cloud upload failed due to an internal error"),
        ],
    )
    def test_multipage_builds_zip(self, assembler, tmp_path, push, code, error):
        sid = f"mp-{code}-{push.__name__}"
        _prepare(tmp_path, sid)
        session = _cloud_session(sid, {})
        _run(
            assembler, session, push=push,
            linked={"abc1": ("<html><body>About</body></html>",
                             "https://example.com/about")},
        )

        assert session.status == "ready"
        assert session.cloud_status == "failed"
        assert session.cloud_error_code == code
        assert session.cloud_error == error
        assert "unexpected internal detail" not in session.cloud_error
        assert session.cloud_page_id is None
        assert session.zip_path and os.path.exists(session.zip_path)
        with zipfile.ZipFile(session.zip_path) as zf:
            names = zf.namelist()
            assert "index.html" in names
            assert any(n.startswith("pages/") for n in names)

    @pytest.mark.parametrize(
        "push,code",
        [(_storage_full, "storage_full"), (_generic_fail, "upload_failed"),
         (_raises, "upload_failed")],
    )
    def test_single_file_builds_html_output(self, assembler, tmp_path, push, code):
        sid = f"sf-{code}-{push.__name__}"
        _prepare(tmp_path, sid)
        session = _cloud_session(sid, {"singleFile": True})
        _run(assembler, session, push=push)

        assert session.status == "ready"
        assert session.cloud_status == "failed"
        assert session.cloud_error_code == code
        assert session.zip_path and os.path.exists(session.zip_path)
        assert session.zip_path.endswith(".html")
        with open(session.zip_path, encoding="utf-8") as f:
            assert "hello" in f.read()

    def test_success_does_not_build_zip(self, assembler, tmp_path):
        from app.services.archive_client import CloudPushResult

        sid = "ok-no-zip"
        _prepare(tmp_path, sid)
        session = _cloud_session(sid, {})
        _run(assembler, session, push=lambda **k: CloudPushResult(page_id="p-1"))
        assert session.status == "ready"
        assert session.cloud_status == "success"
        assert session.cloud_error_code is None
        assert session.zip_path is None

    def test_not_ready_while_fallback_zip_is_built(self, assembler, tmp_path):
        """The session must never be 'ready' without a zip_path mid-fallback."""
        sid = "mid-fallback"
        _prepare(tmp_path, sid)
        session = _cloud_session(sid, {})
        seen = []
        real = assembler._assemble_zip

        async def _spy(*a, **k):
            seen.append((session.status, session.zip_path, session.cloud_status))
            return await real(*a, **k)

        assembler._assemble_zip = _spy
        _run(assembler, session, push=_storage_full)
        assert seen == [("assembling", None, "failed")]
        assert session.status == "ready" and session.zip_path

    def test_zip_build_failure_ends_in_error_state(self, assembler, tmp_path):
        sid = "zip-fails"
        _prepare(tmp_path, sid)
        session = _cloud_session(sid, {})

        async def _boom(*a, **k):
            raise OSError("disk full")

        assembler._assemble_zip = _boom
        _run(assembler, session, push=_storage_full)
        assert session.status.value == "failed" if hasattr(
            session.status, "value") else session.status == "failed"
        assert session.zip_path is None
        assert session.cloud_error_code == "storage_full"
