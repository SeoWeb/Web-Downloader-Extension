"""Concurrent session-creation race test (server-public-launch-hardening 6.6, D12).

Spec scenario (server-resource-guards › "Race-free session quota admission"
› "Concurrent creates at the boundary"): a client with 19 active sessions
(cap 20) sends 5 concurrent ``POST /api/v1/sessions`` — exactly one
succeeds, the other four receive 429 ``session_limit_exceeded``, and the
client has exactly 20 active sessions afterwards.

Why not SQLite: ``lock_client_for_session_admission`` (app/services/quota.py)
gates on the session bind's dialect and is a deliberate NO-OP on SQLite
(the suite's default dialect), so the count-then-insert race is not
reproducible there — with the lock missing the test would be flaky by
construction. The race therefore only runs against MySQL (InnoDB row
locks), which is what the migration CI job from ``server-runtime-reliability``
provides; in every other environment the tests below skip cleanly.

Gating: set ``TEST_MYSQL_DSN`` to a DISPOSABLE MySQL/MariaDB database::

    TEST_MYSQL_DSN="mysql://root:secret@db-host:3306/wd_race_test" \\
        python3 -m pytest server/tests/test_session_admission_race.py

A sync-driver DSN (``mysql://``, ``mysql+pymysql://``, …) is normalized to
``mysql+aiomysql://``. The two tables the admission path touches
(``clients``, ``sessions``) are created IF NOT EXISTS and never dropped —
point the DSN at a database whose only purpose is this test (the CI job
provisions one; an Alembic-migrated database works as-is).

Concurrency shape: the five "requests" run in five parallel OS THREADS,
each with its own event loop, engine, and AsyncSession (one connection /
one transaction per request — the same isolation the server's request
lifecycle provides), latched on a ``threading.Barrier`` for simultaneous
arrival. Threads, not shared-loop tasks, are required: a single event
loop wakes its tasks in ready-queue order, giving the first request a
persistent head start that can serialize the whole burst and mask the
race even with the lock removed (verified empirically). With threads and
the lock removed, the burst overshoots the cap (22-23 sessions), so the
test is a genuine regression detector for the lock itself. HTTPException
raised by the handler is mapped back to a ``(status_code, detail)`` pair
per request. The HTTP layer (routing/validation middleware) is bypassed:
it adds no admission logic and the rate limiter would inject unrelated
429s.

The class ``TestAdmissionLockDialectGate`` is logic-level validation that
runs EVERYWHERE (SQLite included): it proves the lock statement is only
issued under a MySQL bind and really compiles to ``SELECT … FOR UPDATE``.
It does NOT exercise the race — only ``TestSessionAdmissionRace`` does.
"""

from __future__ import annotations

import asyncio
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.dialects import mysql as sa_mysql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateTable

from app.config import settings
from app.models.client import Client
from app.models.session import Session, SessionStatus
from app.services import quota

# ---------------------------------------------------------------------------
# MySQL DSN gating (skip unless the migration CI job / developer provides one)
# ---------------------------------------------------------------------------

_MYSQL_DSN = os.environ.get("TEST_MYSQL_DSN", "").strip()

_MYSQL_SKIP_REASON = (
    "the D12 client-row admission lock is a NO-OP on SQLite (the suite's "
    "default dialect), so the creation race is not reproducible here; set "
    "TEST_MYSQL_DSN to a disposable MySQL/MariaDB database (the migration "
    "CI job from server-runtime-reliability does this) to run it"
)

#: Marker for the tests that REQUIRE a real MySQL — skip cleanly otherwise.
requires_mysql = pytest.mark.skipif(not _MYSQL_DSN, reason=_MYSQL_SKIP_REASON)

_SYNC_DRIVER_SCHEMES = {
    "mysql",
    "mysql+mysqldb",
    "mysql+pymysql",
    "mysql+mysqlconnector",
}


def _to_async_driver_dsn(dsn: str) -> str:
    """Force an async driver: the suite must not pull in a sync DBAPI."""
    scheme, sep, rest = dsn.partition("://")
    if sep and scheme in _SYNC_DRIVER_SCHEMES:
        return f"mysql+aiomysql://{rest}"
    return dsn


# ---------------------------------------------------------------------------
# Seeds / helpers
# ---------------------------------------------------------------------------

NOW = datetime.now(timezone.utc)

ACTIVE_STATUSES = (
    SessionStatus.SCRAPING,
    SessionStatus.UPLOADING,
    SessionStatus.ASSEMBLING,
)


def _body():
    from app.api.routes.sessions import CreateSessionRequest

    return CreateSessionRequest(url="https://example.com/race")


async def _seed_client(factory, client_id: str) -> Client:
    client = Client(id=client_id, api_key="key-" + client_id)
    async with factory() as db:
        db.add(client)
        await db.commit()
    return client


async def _seed_active_sessions(factory, client_id: str, n: int) -> None:
    prefix = "seed-" + uuid.uuid4().hex[:10]
    async with factory() as db:
        for i in range(n):
            db.add(Session(
                id=f"{prefix}-{i:02d}",
                client_id=client_id,
                url="https://example.com/seed",
                status=SessionStatus.SCRAPING,
                expires_at=NOW + timedelta(days=3),
            ))
        await db.commit()


async def _count_sessions(factory, client_id: str, *, active_only: bool) -> int:
    stmt = select(func.count()).select_from(Session).where(
        Session.client_id == client_id
    )
    if active_only:
        stmt = stmt.where(Session.status.in_(ACTIVE_STATUSES))
    async with factory() as db:
        return (await db.execute(stmt)).scalar() or 0


class _StartGate:
    """Single-use barrier: all N request threads wait until every thread
    has reached the gate, so the requests arrive at the admission path
    together (true OS-level parallelism, not loop-ordered staggering)."""

    def __init__(self, parties: int):
        self._barrier = threading.Barrier(parties)

    def wait(self) -> None:
        self._barrier.wait()


def _run_one_request(async_dsn: str, client: Client, gate: _StartGate):
    """One "request": its own event loop, engine and AsyncSession — the
    same isolation the server's request lifecycle provides.

    Runs in its own OS THREAD so the requests arrive genuinely in
    parallel: a single shared event loop wakes its tasks in ready-queue
    order, which gives the first task a persistent head start that can
    serialize the whole burst (verified empirically — with the lock
    patched out, loop-shared tasks still produced exactly one winner).
    Threads remove that artifact, so a missing lock reliably reproduces
    the race (multiple winners, >20 sessions).
    """
    from app.api.routes.sessions import create_session

    async def one_request():
        engine = create_async_engine(async_dsn)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as db:
                try:
                    resp = await create_session(_body(), client=client, db=db)
                except HTTPException as exc:
                    # Release the FOR UPDATE row lock promptly instead of
                    # waiting for the context manager's implicit rollback.
                    await db.rollback()
                    return exc.status_code, exc.detail
                return 201, {"id": resp.id}
        finally:
            await engine.dispose()

    gate.wait()  # OS-level simultaneous arrival
    return asyncio.run(one_request())


async def _run_concurrent_creates(async_dsn: str, client: Client, n: int):
    """Fire n concurrent create_session calls in parallel OS threads.

    Returns a list of ``(status_code, detail)`` pairs — 201 for created,
    otherwise the raised HTTPException's status and detail dict.
    """
    gate = _StartGate(n)
    return list(await asyncio.gather(*(
        asyncio.to_thread(_run_one_request, async_dsn, client, gate)
        for _ in range(n)
    )))


# ---------------------------------------------------------------------------
# Logic-level dialect-gate validation — runs everywhere (SQLite included)
# ---------------------------------------------------------------------------


class _RecordingSession:
    """Wraps a real AsyncSession, overriding get_bind() to a chosen dialect
    and recording the commit/execute order so the lock's discipline can be
    asserted (same idea as the spy in test_storage_quota_gates.py)."""

    def __init__(self, db, dialect_name: str):
        self._db = db
        self._dialect_name = dialect_name
        self.ops: list = []  # "commit" strings and ("execute", stmt) tuples

    def get_bind(self):
        class _Dialect:
            name = self._dialect_name

        class _Bind:
            dialect = _Dialect()

        return _Bind()

    async def commit(self):
        self.ops.append("commit")
        return await self._db.commit()

    async def execute(self, stmt, *args, **kwargs):
        self.ops.append(("execute", stmt))
        return await self._db.execute(stmt, *args, **kwargs)

    def __getattr__(self, item):
        return getattr(self._db, item)


class TestAdmissionLockDialectGate:
    """The lock statement is issued ONLY under a MySQL bind and compiles to
    SELECT … FOR UPDATE with the commit-first discipline. These tests are
    pure logic checks — NOT the race test (no MySQL required)."""

    @pytest.mark.asyncio
    async def test_sqlite_bind_is_a_no_op_but_still_commits(self, sqlite_db):
        _engine, factory = sqlite_db
        client = await _seed_client(factory, "gate-sqlite")
        async with factory() as db:
            spy = _RecordingSession(db, "sqlite")
            await quota.lock_client_for_session_admission(spy, client.id)
        assert [op for op in spy.ops if isinstance(op, tuple)] == [], (
            "SQLite must not run the FOR UPDATE lock"
        )
        assert "commit" in spy.ops, "the commit-first flush must still happen"

    @pytest.mark.asyncio
    async def test_mysql_bind_issues_for_update_after_commit(self, sqlite_db):
        _engine, factory = sqlite_db
        client = await _seed_client(factory, "gate-mysql")
        async with factory() as db:
            spy = _RecordingSession(db, "mysql")
            await quota.lock_client_for_session_admission(spy, client.id)

        executed = [op[1] for op in spy.ops if isinstance(op, tuple)]
        assert len(executed) == 1, "exactly one statement: the client row lock"
        compiled = str(executed[0].compile(
            dialect=sa_mysql.dialect(),
            compile_kwargs={"literal_binds": True},
        ))
        assert "FOR UPDATE" in compiled
        assert client.id in compiled
        # Commit-first discipline: the lock read must open a fresh
        # transaction (quota.py REPEATABLE READ read-view rationale).
        assert spy.ops.index("commit") < next(
            i for i, op in enumerate(spy.ops) if isinstance(op, tuple)
        )


# ---------------------------------------------------------------------------
# The race itself — MySQL only (skipif without TEST_MYSQL_DSN)
# ---------------------------------------------------------------------------


def _table_ddl(table) -> str:
    """CREATE TABLE IF NOT EXISTS DDL for ``table`` against MySQL.

    ``Base.metadata.create_all`` is unusable against MySQL here: the model
    metadata declares ``server_default="CURRENT_TIMESTAMP"`` as a plain
    string, which SQLAlchemy renders as the STRING literal
    ``DEFAULT 'CURRENT_TIMESTAMP'`` (MySQL error 1067). Production never
    hits this — ``init_db`` runs Alembic, which owns the schema
    (app/db/database.py); a migration CI job therefore normally provides a
    migrated database. This DDL path merely lets the test also run
    standalone against an EMPTY disposable database, compensating for the
    literal-quoting quirk at the DDL-string level. Nothing is dropped.
    """
    ddl = str(CreateTable(table).compile(dialect=sa_mysql.dialect()))
    ddl = ddl.replace(
        "DEFAULT 'CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'",
        "DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP",
    ).replace("DEFAULT 'CURRENT_TIMESTAMP'", "DEFAULT CURRENT_TIMESTAMP")
    return ddl.rstrip().rstrip(";").replace(
        "CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1
    ) + ";"


def _clients_ddl() -> str:
    from app.models.client import Client

    return _table_ddl(Client.__table__)


def _sessions_ddl() -> str:
    from app.models.session import Session

    return _table_ddl(Session.__table__)


@pytest_asyncio.fixture
async def mysql_race_db(tmp_path):
    """Engine + factory bound to TEST_MYSQL_DSN (disposable database).

    Creates the two tables the admission path touches (clients, sessions)
    if they do not exist yet; never drops anything.
    """
    engine = create_async_engine(_to_async_driver_dsn(_MYSQL_DSN))
    async with engine.begin() as conn:
        await conn.execute(text(_clients_ddl()))
        await conn.execute(text(_sessions_ddl()))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield engine, factory
    finally:
        await engine.dispose()


@pytest.fixture
def _race_settings(tmp_path, monkeypatch):
    """Deterministic admission settings: cap 20 (the spec cap), daily cap
    far away (only the ACTIVE cap may bind), storage quota off, dedicated
    storage root. The autouse conftest fixture already disabled the disk
    guards."""
    monkeypatch.setattr(settings, "storage_root", str(tmp_path / "storage"))
    monkeypatch.setattr(settings, "max_active_sessions_per_client", 20)
    monkeypatch.setattr(settings, "max_sessions_per_client_per_day", 200)
    monkeypatch.setattr(settings, "max_storage_per_client_mb", 0)


class TestSessionAdmissionRace:
    @requires_mysql
    @pytest.mark.asyncio
    async def test_boundary_5_concurrent_creates_exactly_one_succeeds(
        self, mysql_race_db, _race_settings
    ):
        """Spec scenario: 19 active sessions (cap 20) + 5 concurrent
        POST /api/v1/sessions → 1× 201, 4× 429 session_limit_exceeded,
        exactly 20 active sessions afterwards."""
        _engine, factory = mysql_race_db
        client_id = "race-boundary-" + uuid.uuid4().hex[:10]
        client = await _seed_client(factory, client_id)
        await _seed_active_sessions(factory, client_id, 19)

        results = await _run_concurrent_creates(
            _to_async_driver_dsn(_MYSQL_DSN), client, 5
        )

        successes = [r for r in results if r[0] == 201]
        rejected = [r for r in results if r[0] == 429]
        assert (len(successes), len(rejected)) == (1, 4), (
            f"expected 1× 201 + 4× 429, got {results}"
        )
        for status_code, detail in rejected:
            assert detail["error"] == "session_limit_exceeded"
            assert detail["limit_type"] == "active_sessions"
            assert detail["limit"] == 20
            assert detail["api_version"] == "v1"
        # The single winner created exactly one row.
        assert len({detail["id"] for _, detail in successes}) == 1

        # Exactly 20 active sessions afterwards (19 seeded + 1 winner);
        # the 4 refusals left no row at all.
        assert await _count_sessions(factory, client_id, active_only=True) == 20
        assert await _count_sessions(factory, client_id, active_only=False) == 20

    @requires_mysql
    @pytest.mark.asyncio
    async def test_harness_runs_truly_concurrent_below_the_cap(
        self, mysql_race_db, _race_settings, tmp_path, monkeypatch
    ):
        """Control for the harness itself: with the cap raised to 25, all
        five concurrent creates must succeed and land — proving the gate
        above achieves real concurrency (no fixture-side serialization)
        and that the boundary test's 4× 429 comes from the CAP, not from
        broken concurrency."""
        monkeypatch.setattr(settings, "max_active_sessions_per_client", 25)
        _engine, factory = mysql_race_db
        client_id = "race-control-" + uuid.uuid4().hex[:10]
        client = await _seed_client(factory, client_id)
        await _seed_active_sessions(factory, client_id, 19)

        results = await _run_concurrent_creates(
            _to_async_driver_dsn(_MYSQL_DSN), client, 5
        )

        successes = [r for r in results if r[0] == 201]
        assert len(successes) == 5, f"expected 5× 201, got {results}"
        assert len({detail["id"] for _, detail in successes}) == 5, (
            "each concurrent create must mint a distinct session id"
        )
        # 19 seeded + 5 winners, all active.
        assert await _count_sessions(factory, client_id, active_only=True) == 24

        # Only the 5 winners created a storage directory; refusals in the
        # boundary test must leave no directory either (checked there via
        # the row count; here we prove dirs map 1:1 to successful rows).
        storage = tmp_path / "storage"
        created_dirs = set(p.name for p in storage.iterdir()) if storage.exists() else set()
        assert created_dirs == {detail["id"] for _, detail in successes}
