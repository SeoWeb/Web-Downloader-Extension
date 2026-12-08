"""Shared test fixtures for real-ORM (SQLite) route/service tests.

The suite historically tests route handlers with mock AsyncSessions. The
regression tests for harden-backend-security-and-ops (filename-map merge
persistence 3.3, finalize race 3.4, cloud binding 3.1, API-key hashing 7.5,
orphan-client cleanup 6.4) need actual SQLAlchemy change tracking, so they
run against an in-file SQLite database via aiosqlite.

aiosqlite is a test-only dependency (pip install aiosqlite).
"""

import os
import sys

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# Make the app package importable and avoid creating the production MySQL
# engine side effects when only model metadata is needed.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# app.config requires MYSQL_CONNECTION_STRING at import time — it has no
# credential default since server-public-launch-hardening D13 (an unset DSN
# must fail real startups). Point it at a dummy DSN so the suite bootstraps
# without a local .env or exported variable; no test connects to it (they
# use SQLite or stub app.db.database). setdefault keeps an explicitly
# exported value in charge.
os.environ.setdefault(
    "MYSQL_CONNECTION_STRING",
    "mysql+aiomysql://test-user:test-password@localhost:3306/website_downloader",
)


@pytest_asyncio.fixture
async def sqlite_db(tmp_path):
    """Yield (engine, session_factory) backed by a per-test SQLite database."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")

    # MySQL's GREATEST() (used by the cleanup last-activity expression) has
    # no SQLite builtin; scalar max() with NULL-propagation is equivalent.
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, "connect")
    def _register_greatest(dbapi_conn, _record):
        dbapi_conn.create_function(
            "greatest", -1,
            lambda *a: None if any(x is None for x in a) else max(a),
        )

    from app.models import Base

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def _disable_disk_guard(monkeypatch):
    """The global 507 disk guards read the REAL volume usage of the test
    machine (often nearly full); disable BOTH tiers by default so suites
    are deterministic. The soft tier is decoupled from the hard guard's
    kill-switch (server-public-launch-hardening 2.3), so it needs its own
    zero here. Tests of a guard itself re-enable it explicitly."""
    from app.config import settings
    from app.services import quota

    monkeypatch.setattr(settings, "disk_reject_uploads_threshold_pct", 0)
    monkeypatch.setattr(settings, "disk_soft_limit_new_sessions_pct", 0)
    quota.reset_disk_cache()
    yield
    quota.reset_disk_cache()


@pytest.fixture(autouse=True)
def _reset_storage_probe_cache():
    """Health's storage write probe caches its result for 30 s (D2 of
    server-runtime-reliability). Reset around every test so a failure
    cached by one suite cannot leak a "degraded" status into another
    suite's expectations (e.g. the real /health handler call in
    test_streaming_gzip.py)."""
    from app.services import storage_probe

    storage_probe.reset_probe_cache()
    yield
    storage_probe.reset_probe_cache()
