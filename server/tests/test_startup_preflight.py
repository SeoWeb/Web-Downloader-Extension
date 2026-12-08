"""Regression tests for the startup/health preflight (D1/D2 of the
``server-runtime-reliability`` change, tasks 1.1–1.4):

  * Storage write probe: unwritable storage aborts startup with an
    actionable RuntimeError (path, effective uid/gid, directory
    owner/mode, remedy, checklist pointer).
  * ``validate_tls_config`` reads a byte from each configured mTLS file
    so an existing-but-unreadable key fails startup with the setting
    name, path, runtime uid and file mode.
  * ``/api/v1/health`` degrades on probe failure (cause logged at
    WARNING, not disclosed in the public body) and caches the probe for
    30 s (two calls perform at most one probe).

Root-proofing: the suite runs as root in CI, where chmod cannot make a
file unreadable. Unwritable storage is simulated with a path whose
parent is a regular file (genuine ``NotADirectoryError``) or by
monkeypatching the probe's ``os.open``; the unreadable key is simulated
by denying ``builtins.open`` for that one path.

Implementation note: the module-level ``engine`` in app/db/database.py
requires aiomysql (not installed in the test environment), so the module
is stubbed via sys.modules before importing the routes — same convention
as test_resource_upload.py / test_streaming_gzip.py.
"""

import sys
from unittest.mock import AsyncMock, MagicMock

# Stub the database module before any route import triggers engine creation
sys.modules.setdefault("app.db.database", MagicMock())

import builtins  # noqa: E402  (must come after sys.modules patch)
import logging  # noqa: E402
import os  # noqa: E402
import stat  # noqa: E402

import pytest  # noqa: E402

from app.api.routes.health import health_check  # noqa: E402
from app.config import settings  # noqa: E402
from app.services import storage_probe  # noqa: E402
from app.services.grpc_tls import validate_tls_config  # noqa: E402


# ---------------------------------------------------------------------------
# Task 1.1 — storage write probe / startup preflight
# ---------------------------------------------------------------------------


class TestStorageWriteProbePreflight:
    def test_uncreatable_storage_aborts_with_actionable_error(self, tmp_path):
        # Root-proof genuine OS failure: the parent of the storage root
        # is a regular file, so creating the probe file must fail.
        blocker = tmp_path / "blocker"
        blocker.write_text("x")
        storage_root = blocker / "storage"

        with pytest.raises(RuntimeError) as excinfo:
            storage_probe.probe_storage_writable(str(storage_root))

        msg = str(excinfo.value)
        assert str(storage_root) in msg
        assert f"uid {os.geteuid()}" in msg
        assert f"gid {os.getegid()}" in msg
        assert "chown -R 10001:10001 server/storage" in msg
        assert "deploy-pipeline-hardening" in msg

    def test_error_names_uid_gid_owner_and_mode(self, tmp_path, monkeypatch):
        directory = tmp_path / "storage"
        directory.mkdir()
        st = directory.stat()
        owner_mode = oct(stat.S_IMODE(st.st_mode))

        def denied_open(path, *args, **kwargs):
            raise PermissionError(13, "Permission denied", str(path))

        # The probe calls os.open — deny it so the failure path runs even
        # as root (where chmod cannot make a directory unwritable).
        monkeypatch.setattr(storage_probe.os, "open", denied_open)

        with pytest.raises(RuntimeError) as excinfo:
            storage_probe.probe_storage_writable(str(directory))

        msg = str(excinfo.value)
        assert str(directory) in msg
        assert f"uid {os.geteuid()}" in msg
        assert f"gid {os.getegid()}" in msg
        assert f"owned by uid {st.st_uid} (gid {st.st_gid})" in msg
        assert f"mode {owner_mode}" in msg
        assert "chown -R 10001:10001 server/storage" in msg

    def test_writable_storage_passes_and_cleans_up(self, tmp_path):
        storage_probe.probe_storage_writable(str(tmp_path))
        # The probe file was created AND removed.
        assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# Task 1.2 — mTLS material readability preflight
# ---------------------------------------------------------------------------


class TestTlsReadabilityPreflight:
    @staticmethod
    def _cert_set(tmp_path):
        def make(name):
            p = tmp_path / name
            p.write_bytes(b"-----BEGIN PLACEHOLDER-----\n")
            return str(p)

        return make("ca.pem"), make("client.key"), make("client.pem")

    def test_missing_file_is_still_reported(self, tmp_path):
        _, key, cert = self._cert_set(tmp_path)
        errors = validate_tls_config(
            "archive", "archive:50052", "/nonexistent/ca.pem", key, cert, "ARCHIVE"
        )
        assert len(errors) == 1
        assert "ARCHIVE_CA_CERT=/nonexistent/ca.pem" in errors[0]

    def test_unreadable_key_fails_with_setting_path_uid_and_mode(
        self, tmp_path, monkeypatch
    ):
        ca, key, cert = self._cert_set(tmp_path)
        key_mode = oct(stat.S_IMODE(os.stat(key).st_mode))
        real_open = builtins.open

        def denying_open(file, mode="r", *args, **kwargs):
            # Simulate a mode-0600 key owned by another uid: root can
            # read any real file, so deny opens of exactly this path.
            if os.fspath(file) == key:
                raise PermissionError(13, "Permission denied", key)
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", denying_open)

        errors = validate_tls_config(
            "archive", "archive:50052", ca, key, cert, "ARCHIVE"
        )

        assert len(errors) == 1
        err = errors[0]
        assert "ARCHIVE_CLIENT_KEY" in err
        assert key in err
        assert f"uid {os.geteuid()}" in err
        assert f"mode {key_mode}" in err

    def test_readable_material_passes(self, tmp_path):
        ca, key, cert = self._cert_set(tmp_path)
        assert (
            validate_tls_config(
                "archive", "archive:50052", ca, key, cert, "ARCHIVE"
            )
            == []
        )


# ---------------------------------------------------------------------------
# Task 1.3 — /health reflects storage writability (cached probe)
# ---------------------------------------------------------------------------


class TestHealthStorageProbe:
    @pytest.fixture(autouse=True)
    def _storage_root(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "storage_root", str(tmp_path))

    @pytest.mark.asyncio
    async def test_health_degraded_on_probe_failure_with_warning_logged(
        self, monkeypatch, tmp_path, caplog
    ):
        def failing_probe(directory):
            raise RuntimeError(f"boom in {directory}")

        monkeypatch.setattr(storage_probe, "probe_storage_writable", failing_probe)

        with caplog.at_level(
            logging.WARNING, logger="app.services.storage_probe"
        ):
            resp = await health_check(db=AsyncMock())

        assert resp.status == "degraded"
        # The cause must not leak into the public response body.
        assert resp.model_dump() == {"status": "degraded"}
        assert "boom" not in resp.model_dump_json()
        # The authenticated details payload carries a description.
        from app.api.routes.health import _collect_health

        details = await _collect_health(AsyncMock())
        assert details.description == "Storage is not writable"
        assert "boom" not in details.model_dump_json()
        # ... but it IS logged at WARNING.
        assert "Storage write probe failed" in caplog.text
        assert "boom" in caplog.text

    @pytest.mark.asyncio
    async def test_health_ok_when_storage_writable(self):
        resp = await health_check(db=AsyncMock())
        assert resp.status == "ok"

    @pytest.mark.asyncio
    async def test_probe_is_cached_within_ttl(self, monkeypatch, tmp_path):
        calls = []
        real_probe = storage_probe.probe_storage_writable

        def counting_probe(directory):
            calls.append(directory)
            return real_probe(directory)

        monkeypatch.setattr(storage_probe, "probe_storage_writable", counting_probe)

        first = await health_check(db=AsyncMock())
        second = await health_check(db=AsyncMock())

        # Two calls within the 30 s TTL perform at most one real probe.
        assert len(calls) == 1
        assert calls[0] == str(tmp_path)
        assert first.status == "ok"
        assert second.status == "ok"
