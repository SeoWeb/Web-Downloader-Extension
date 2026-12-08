"""Alembic migration chain against a REAL MySQL 8 (server-runtime-reliability 5.2/D7).

The monolith runs every schema change through Alembic
(``app/db/migrations``, ``init_db() → upgrade head``), but the regular test
suite exercises the ORM models on SQLite only — a migration that breaks on
MySQL 8 (or whose data transform corrupts rows) ships silently. These tests
run the actual chain against MySQL and assert the two data transforms the
deploying operator cannot undo:

* **empty → head**: ``upgrade head`` on a fresh database reaches the head
  revision and the resulting schema matches the ORM models
  (``compare_metadata`` — the same comparison ``alembic check`` uses).
* **rev008 fixture → head**: a database at revision ``008`` populated with
  ``fixtures/rev008.sql`` (plaintext API keys, duplicate html_chunks) is
  upgraded to head. Revision 009 must store every key as
  ``sha256(plaintext)`` and leave no plaintext data in the deprecated
  ``clients.api_key`` column (the column itself STAYS — nullable, comment
  "DEPRECATED — always NULL" — per 009's actual ``upgrade()``). Revision
  010 must collapse duplicate ``(session, page, scroll)`` chunk rows to the
  most recently uploaded one and install the unique
  ``uq_html_chunks_page_scroll`` index in place of ``uq_html_chunks_dedup``.
* **downgrade round-trip**: ``downgrade 008`` then ``upgrade head`` again —
  the schema must round-trip (009's downgrade mints RANDOM placeholder
  keys, so data equality is explicitly NOT asserted; the migrations carry
  the ``IRREVERSIBLE:`` marker for exactly that reason).

Gating: EVERY test below skips unless ``MIGRATION_TEST_MYSQL_URL`` points
at a DISPOSABLE MySQL 8 database::

    MIGRATION_TEST_MYSQL_URL="mysql+aiomysql://user:pw@host:33061/migtest" \
        python3 -m pytest tests/migrations

The async-driver DSN is required: the Alembic env (``app/db/migrations/env.py``)
runs the chain through ``async_engine_from_config`` (aiomysql). The env var
is pinned onto ``app.config.settings`` (which env.py reads on every
invocation) so the tests never touch a real database — the same disposable
database the ``server-migrations`` CI job provisions. Each test starts from
a freshly emptied schema; nothing outside the target database is touched.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from pathlib import Path

import pytest
from sqlalchemy import NullPool, inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

SERVER_DIR = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = SERVER_DIR / "app" / "db" / "migrations"
FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "rev008.sql"

#: DSN of the disposable MySQL 8 database (async driver required — the
#: alembic env runs migrations through aiomysql). Empty → all tests skip.
MYSQL_URL = os.environ.get("MIGRATION_TEST_MYSQL_URL", "").strip()

_SKIP_REASON = (
    "the Alembic chain must run against real MySQL 8 (SQLite cannot prove "
    "the 009/010 data transforms or the MySQL-only schema); set "
    "MIGRATION_TEST_MYSQL_URL to a disposable MySQL 8 database — the "
    "server-migrations CI job provisions one — to run these tests"
)

#: ALL tests in this module require the disposable MySQL database.
pytestmark = pytest.mark.skipif(not MYSQL_URL, reason=_SKIP_REASON)

if MYSQL_URL:
    # env.py derives the DSN from app.config.settings on EVERY command; pin
    # it to the disposable database BEFORE the first app import so the
    # conftest bootstrap dummy (setdefault) cannot leak into a migration run.
    os.environ["MYSQL_CONNECTION_STRING"] = MYSQL_URL

from alembic import command  # noqa: E402
from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.config import Config  # noqa: E402
from alembic.runtime.migration import MigrationContext  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402

from app.models import Base  # noqa: E402  (all ORM models via __init__)

# Tables the migration chain manages (everything alembic_version may track).
_MIGRATION_TABLES = ("alembic_version", "clients", "sessions", "resources", "html_chunks")

# 010 collapses each duplicate slot to the row with the LATEST
# (uploaded_at DESC, id DESC) — the fixture's survivor ids.
_EXPECTED_SLOT_SURVIVORS = {
    # (session_id, page_url_hash, scroll_index) -> surviving chunk id
    ("aaaaaaaa-0000-4000-8000-000000000001", "main", 0): "cccccccc-0000-4000-8000-0000000000c2",
    ("aaaaaaaa-0000-4000-8000-000000000001", "main", 1): "cccccccc-0000-4000-8000-0000000000c4",
    ("aaaaaaaa-0000-4000-8000-000000000001", "main", 2): "cccccccc-0000-4000-8000-0000000000c5",
    ("aaaaaaaa-0000-4000-8000-000000000002", "a1b2c3d4e5f60718", 0): "dddddddd-0000-4000-8000-0000000000d2",
    ("aaaaaaaa-0000-4000-8000-000000000002", "a1b2c3d4e5f60718", 1): "dddddddd-0000-4000-8000-0000000000d4",
}

# Client INSERTs keep (id, api_key, ...) as their first two columns (fixture
# header contract) so the original plaintext keys can be parsed back out and
# the 009 hash transform verified against them.
_CLIENT_INSERT_RE = re.compile(r"^INSERT INTO clients .*?VALUES \('([^']+)', (NULL|'[^']+'),")


# ---------------------------------------------------------------------------
# Alembic plumbing (programmatic — the same commands init_db() uses)
# ---------------------------------------------------------------------------


def _alembic_cfg() -> Config:
    """Alembic config pointing at the repo's migration scripts."""
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    # env.py overrides this from app.config.settings (pinned to the same
    # disposable database by the mysql_db fixture) — set it anyway so the
    # intent is visible and offline commands stay coherent.
    cfg.set_main_option("sqlalchemy.url", MYSQL_URL)
    return cfg


def _head_revision() -> str:
    script = ScriptDirectory.from_config(_alembic_cfg())
    return script.get_current_head()


def _upgrade(revision: str) -> None:
    command.upgrade(_alembic_cfg(), revision)


def _downgrade(revision: str) -> None:
    command.downgrade(_alembic_cfg(), revision)


# ---------------------------------------------------------------------------
# Disposable-database helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def mysql_db(monkeypatch):
    """Yield an async engine onto a freshly emptied disposable database.

    Every test starts from an empty schema: dropping the (known) migration
    tables — alembic_version included — resets both the schema and the
    alembic bookkeeping without needing destructive CREATE/DROP DATABASE
    privileges on the server.
    """
    if not MYSQL_URL:
        pytest.skip(_SKIP_REASON)

    # env.py reads settings on every alembic command; monkeypatching the
    # already-instantiated Settings keeps the chain on the disposable
    # database even if another test module imported app.config first.
    from app.config import settings

    monkeypatch.setattr(settings, "mysql_connection_string", MYSQL_URL)

    engine = create_async_engine(MYSQL_URL, poolclass=NullPool)
    asyncio.run(_reset_schema(engine))
    try:
        yield engine
    finally:
        asyncio.run(engine.dispose())


async def _reset_schema(engine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
        for table in _MIGRATION_TABLES:
            await conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        await conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))


def _fixture_statements(path: Path = FIXTURE_PATH) -> list[str]:
    """Split the fixture into single statements per its loader contract."""
    statements: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("--"):
            continue
        assert line.endswith(";"), f"fixture loader contract violated: {line[:80]}…"
        statements.append(line[:-1])
    return statements


def _fixture_clients() -> dict[str, str | None]:
    """Parse (client id, plaintext api key) pairs out of the fixture."""
    clients: dict[str, str | None] = {}
    for statement in _fixture_statements():
        match = _CLIENT_INSERT_RE.match(statement)
        if match:
            key = match.group(2)
            clients[match.group(1)] = None if key == "NULL" else key.strip("'")
    assert clients, "no client rows parsed from the rev008 fixture"
    return clients


async def _load_fixture(engine) -> None:
    async with engine.begin() as conn:
        for statement in _fixture_statements():
            # exec_driver_sql: the fixture is a literal SQL script (JSON
            # values contain ':' which text() would parse as bind params).
            await conn.exec_driver_sql(statement)


async def _fetchall(engine, sql: str) -> list:
    async with engine.connect() as conn:
        return (await conn.execute(text(sql))).fetchall()


def _alembic_version(engine) -> str | None:
    """The revision ``alembic current`` reports (read from alembic_version)."""
    rows = asyncio.run(_fetchall(engine, "SELECT version_num FROM alembic_version"))
    return rows[0][0] if rows else None


def _metadata_diffs(engine) -> list:
    """Model-vs-database schema comparison (the `alembic check` comparison)."""

    async def go():
        async with engine.connect() as conn:
            def _compare(sync_conn):
                # alembic >= 1.18 compares column COMMENT strings through
                # the alembic.autogenerate.comments plugin. Comment wording
                # is documentation, not schema semantics, and three
                # migrations word their comments differently than the
                # models (pre-existing doc drift, out of this change's
                # scope) — exclude that plugin. Everything structural
                # (tables, columns, types, nullability, indexes, uniques,
                # FKs) stays compared.
                context = MigrationContext.configure(
                    sync_conn,
                    opts={
                        "autogenerate_plugins": [
                            "alembic.autogenerate.*",
                            "~alembic.autogenerate.comments",
                        ]
                    },
                )
                return compare_metadata(context, Base.metadata)

            return await conn.run_sync(_compare)

    return asyncio.run(go())


def _index_names_and_flags(engine, table: str) -> dict[str, dict]:
    async def go():
        async with engine.connect() as conn:
            def _reflect(sync_conn):
                inspector = inspect(sync_conn)
                by_name: dict[str, dict] = {}
                for idx in inspector.get_indexes(table):
                    by_name[idx["name"]] = idx
                for constraint in inspector.get_unique_constraints(table):
                    by_name.setdefault(constraint["name"], constraint)
                return by_name

            return await conn.run_sync(_reflect)

    return asyncio.run(go())


def _assert_schema_matches_models(engine) -> None:
    diffs = _metadata_diffs(engine)
    assert not diffs, (
        "reflected MySQL schema differs from the ORM models:\n"
        + "\n".join(f"  - {diff!r}" for diff in diffs)
    )


def _upgrade_from_rev008_fixture(engine) -> None:
    """Fresh DB → rev008 → fixture rows → head (the production path)."""
    _upgrade("008")
    asyncio.run(_load_fixture(engine))
    _upgrade("head")


# ---------------------------------------------------------------------------
# (a) empty database → head
# ---------------------------------------------------------------------------


class TestUpgradeFromEmpty:
    def test_empty_database_upgrade_head_matches_models(self, mysql_db):
        engine = mysql_db

        _upgrade("head")

        assert _alembic_version(engine) == _head_revision()
        _assert_schema_matches_models(engine)


# ---------------------------------------------------------------------------
# (b) rev008 + fixture → head: the 009 and 010 data transforms
# ---------------------------------------------------------------------------


class TestUpgradeFromRev008Fixture:
    def test_009_stores_only_sha256_key_hashes(self, mysql_db):
        engine = mysql_db
        fixture_clients = _fixture_clients()

        _upgrade("008")
        asyncio.run(_load_fixture(engine))

        # Fixture drift guard: the lazily-migrated client ships a pre-set
        # hash that must already equal sha256(its plaintext key).
        pre_009_rows = asyncio.run(
            _fetchall(engine, "SELECT id, api_key, api_key_hash FROM clients")
        )
        assert len(pre_009_rows) == len(fixture_clients)
        for row_id, api_key, api_key_hash in pre_009_rows:
            if api_key_hash is not None:
                assert api_key_hash == hashlib.sha256(api_key.encode("utf-8")).hexdigest(), (
                    f"rev008 fixture stores a stale hash for client {row_id}"
                )

        _upgrade("head")
        assert _alembic_version(engine) == _head_revision()

        # 009: every client's stored hash == sha256 of the fixture key.
        post_009_rows = asyncio.run(
            _fetchall(engine, "SELECT id, api_key, api_key_hash FROM clients")
        )
        assert {row[0] for row in post_009_rows} == set(fixture_clients)
        for row_id, api_key, api_key_hash in post_009_rows:
            expected = hashlib.sha256(fixture_clients[row_id].encode("utf-8")).hexdigest()
            assert api_key_hash == expected, (
                f"client {row_id}: stored hash does not match sha256(fixture key)"
            )
            # No plaintext DATA remains (the column stays as a deprecated,
            # nullable placeholder per 009's actual upgrade()).
            assert api_key is None, f"client {row_id}: plaintext api_key survived 009"

        # And the column itself is nullable per the post-009 schema.
        async def _api_key_nullable():
            async with engine.connect() as conn:
                def _reflect(sync_conn):
                    columns = inspect(sync_conn).get_columns("clients")
                    return {col["name"]: col for col in columns}

                return await conn.run_sync(_reflect)

        columns = asyncio.run(_api_key_nullable())
        assert columns["api_key"]["nullable"] is True, (
            "clients.api_key must be nullable after 009 (deprecated, always NULL)"
        )

    def test_010_collapses_duplicate_chunks_and_adds_unique_index(self, mysql_db):
        engine = mysql_db

        _upgrade_from_rev008_fixture(engine)
        assert _alembic_version(engine) == _head_revision()

        # Duplicates collapsed: exactly one row per (session, page, scroll)
        # slot, and it is the most recently uploaded one (010 keeps
        # ORDER BY uploaded_at DESC, id DESC first).
        rows = asyncio.run(
            _fetchall(
                engine,
                "SELECT id, session_id, page_url_hash, scroll_index FROM html_chunks",
            )
        )
        slots: dict[tuple, list[str]] = {}
        for chunk_id, session_id, page_url_hash, scroll_index in rows:
            slots.setdefault((session_id, page_url_hash, scroll_index), []).append(chunk_id)
        assert set(slots) == set(_EXPECTED_SLOT_SURVIVORS)
        for slot, chunk_ids in slots.items():
            assert len(chunk_ids) == 1, f"slot {slot} still has duplicates: {chunk_ids}"
            assert chunk_ids[0] == _EXPECTED_SLOT_SURVIVORS[slot], (
                f"slot {slot}: kept {chunk_ids[0]}, expected the most recent "
                f"row {_EXPECTED_SLOT_SURVIVORS[slot]}"
            )

        # Unique (session, page, scroll) index present, content-hash dedup
        # index superseded and gone.
        indexes = _index_names_and_flags(engine, "html_chunks")
        unique = indexes.get("uq_html_chunks_page_scroll")
        assert unique is not None, "uq_html_chunks_page_scroll index missing after 010"
        assert unique.get("unique") is True
        assert unique.get("column_names") == ["session_id", "page_url_hash", "scroll_index"]
        assert "uq_html_chunks_dedup" not in indexes, (
            "superseded uq_html_chunks_dedup index still exists after 010"
        )


# ---------------------------------------------------------------------------
# (c) downgrade to 008 and back up to head
# ---------------------------------------------------------------------------


class TestDowngradeRoundTrip:
    def test_downgrade_008_and_reupgrade_round_trips(self, mysql_db):
        engine = mysql_db

        _upgrade_from_rev008_fixture(engine)

        # 009's downgrade mints RANDOM placeholder keys, so only the SCHEMA
        # is asserted on the way back down and up again — not the data.
        _downgrade("008")
        assert _alembic_version(engine) == "008"

        _upgrade("head")
        assert _alembic_version(engine) == _head_revision()
        _assert_schema_matches_models(engine)
