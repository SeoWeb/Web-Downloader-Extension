"""Keep this suite's per-service modules authoritative during test runs.

The services name their modules identically (``models``, ``servicer``,
``config``, ``queries``, ``mailer``). Each suite registers its own copies
under a unique ``sys.modules`` alias when it is first collected (see the
test modules) and this hook re-points the shared names at this suite's
aliases before every test — without ever re-importing a module, which
would clash on module-level state. Combined multi-suite pytest runs
therefore run each suite against its own service code (``mailer`` here
is admin-service's own SMTP driver, NOT the shared/mailer.py module the
auth-service suite imports under the same name).

This suite also provisions the shared read-only DB fixture: an in-memory
SQLite engine with ``ATTACH``ed ``auth_db`` / ``archive_db`` /
``mail_db`` schemas so the service's fully qualified cross-schema
queries execute for real (see ``admin_engine``).
"""
import os
import sys

_ALIAS_PREFIX = "_ppsvc_" + os.path.basename(
    os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
) + "_"
_SERVICE_MODULES = ("config", "main", "queries", "mailer", "templates")


def pytest_runtest_setup(item):
    for _name in _SERVICE_MODULES:
        _mod = sys.modules.get(_ALIAS_PREFIX + _name)
        if _mod is not None:
            sys.modules[_name] = _mod


# ---------------------------------------------------------------------------
# Path setup + module aliasing (same pattern as test_auth.py) — conftest runs
# BEFORE the test modules import config/queries/main.
# ---------------------------------------------------------------------------
_SERVICE_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
_SHARED = os.path.normpath(os.path.join(_SERVICE_DIR, "..", "..", "shared"))

for _path in (_SHARED, os.path.join(_SHARED, "proto_generated"), _SERVICE_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# main.py's import-time fail-fast needs a DB_URL; tests always inject their
# own engine, so the value itself is irrelevant.
os.environ.setdefault("DB_URL", "sqlite://")

if _ALIAS_PREFIX + "config" not in sys.modules:
    for _name in _SERVICE_MODULES:
        sys.modules.pop(_name, None)

import config as _config_mod
import mailer as _mailer_mod
import main as _main_mod
import queries as _queries_mod

sys.modules[_ALIAS_PREFIX + "config"] = _config_mod
sys.modules[_ALIAS_PREFIX + "mailer"] = _mailer_mod
sys.modules[_ALIAS_PREFIX + "main"] = _main_mod
sys.modules[_ALIAS_PREFIX + "queries"] = _queries_mod


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------
import pytest
from sqlalchemy import text
from sqlalchemy.pool import StaticPool

# Mirror of the prod schema admin-service reads (and, for migration_tokens
# and mail_db.emails/mail_db.email_templates, writes) plus the in-flight
# ingest ledger it reads for pending-reservation visibility (fix-quota-meter-
# drift D3): auth_db.users, auth_db.migration_tokens, archive_db.pages,
# archive_db.user_quotas, archive_db.quota_reservations, mail_db.emails,
# mail_db.email_templates. Column order mirrors the
# respective ORM models in auth-/archive-service (migration_tokens =
# auth-service MigrationToken; emails = the admin-mail-inbox table
# contract provisioned by scripts/prod).
_DDL = (
    """
    CREATE TABLE auth_db.users (
        id VARCHAR(36) PRIMARY KEY,
        email VARCHAR(255) UNIQUE NOT NULL,
        password_hash VARCHAR(255),
        google_sub VARCHAR(255),
        created_via VARCHAR(20),
        name VARCHAR(255) NOT NULL,
        plan VARCHAR(50) NOT NULL,
        plan_expires_at DATETIME,
        is_verified BOOLEAN NOT NULL,
        created_at DATETIME NOT NULL,
        last_login_at DATETIME,
        token_version INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE auth_db.migration_tokens (
        id VARCHAR(36) PRIMARY KEY,
        user_id VARCHAR(36) NOT NULL,
        token_hash VARCHAR(64) UNIQUE NOT NULL,
        expires_at DATETIME NOT NULL,
        used_at DATETIME,
        created_at DATETIME NOT NULL
    )
    """,
    # auth_db.pro_grant_tokens (pro-admin) — mirror of the prod table the
    # admin-service writes (gift links) and the auth-service redeems: the
    # migration_tokens contract verbatim.
    """
    CREATE TABLE auth_db.pro_grant_tokens (
        id VARCHAR(36) PRIMARY KEY,
        user_id VARCHAR(36) NOT NULL,
        token_hash VARCHAR(64) UNIQUE NOT NULL,
        expires_at DATETIME NOT NULL,
        used_at DATETIME,
        created_at DATETIME NOT NULL
    )
    """,
    """
    CREATE TABLE archive_db.pages (
        id VARCHAR(36) PRIMARY KEY,
        user_id VARCHAR(36) NOT NULL,
        url TEXT NOT NULL,
        title VARCHAR(500) NOT NULL,
        size_bytes INTEGER NOT NULL DEFAULT 0,
        search_indexed BOOLEAN NOT NULL DEFAULT 0,
        archived_at DATETIME NOT NULL,
        extension_job_id VARCHAR(36)
    )
    """,
    """
    CREATE TABLE archive_db.user_quotas (
        user_id VARCHAR(36) PRIMARY KEY,
        pages_this_month INTEGER NOT NULL DEFAULT 0,
        total_bytes INTEGER NOT NULL DEFAULT 0,
        quota_reset_at DATETIME NOT NULL
    )
    """,
    # fix-quota-meter-drift D3: archive_db.quota_reservations — the in-flight
    # ingest ledger admin-service reads for pending-reservation visibility.
    """
    CREATE TABLE archive_db.quota_reservations (
        id VARCHAR(36) PRIMARY KEY,
        user_id VARCHAR(36) NOT NULL,
        extension_job_id VARCHAR(36),
        bytes INTEGER NOT NULL,
        pages INTEGER NOT NULL DEFAULT 1,
        quota_window_reset_at DATETIME NOT NULL,
        instance_id VARCHAR(36) NOT NULL,
        created_at DATETIME NOT NULL
    )
    """,
    # mail_db.emails (admin-mail-inbox) — column-for-column mirror of the
    # MySQL contract provisioned by scripts/prod/create-mail-db.sh. The
    # MySQL JSON column becomes TEXT affinity here: the query layer
    # json.dumps/loads around the value and uses no JSON_* SQL, so —
    # unlike UTC_TIMESTAMP() — it needs no custom sqlite function shim.
    # user_id/template_id/template_name are the template-send-from-user
    # attribution columns (NULL for ingest + plain compose sends).
    """
    CREATE TABLE mail_db.emails (
        id VARCHAR(36) PRIMARY KEY,
        direction VARCHAR(4) NOT NULL,
        from_addr VARCHAR(320) NOT NULL,
        to_addr VARCHAR(320) NOT NULL,
        subject VARCHAR(998),
        text_body TEXT,
        html_body TEXT,
        attachments TEXT,  -- MySQL JSON: stored/parsed as JSON text
        status VARCHAR(20),
        error TEXT,
        provider_message_id VARCHAR(255),
        user_id CHAR(36),
        template_id CHAR(36),
        template_name VARCHAR(255),
        read_at DATETIME,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # SQLite note: CREATE INDEX rejects schema-qualified TABLE names, so the
    # indexes qualify the INDEX name instead (the table resolves in the same
    # attached schema); MySQL provisions these as the contract's
    # uq_provider_message_id / idx_created / idx_from / idx_user /
    # idx_template keys.
    "CREATE UNIQUE INDEX mail_db.uq_provider_message_id ON emails (provider_message_id)",
    "CREATE INDEX mail_db.idx_created ON emails (created_at)",
    "CREATE INDEX mail_db.idx_from ON emails (from_addr)",
    "CREATE INDEX mail_db.idx_user ON emails (user_id)",
    "CREATE INDEX mail_db.idx_template ON emails (template_id)",
    # mail_db.email_templates (template-send-from-user) — column-for-column
    # mirror of the EXACT MySQL contract provisioned by
    # scripts/prod/create-mail-db.sh. One deliberate driver divergence,
    # MySQL-only syntax SQLite cannot parse: the contract's
    # ``updated_at ... ON UPDATE CURRENT_TIMESTAMP`` clause is dropped
    # here — the query layer writes updated_at explicitly (UTC_TIMESTAMP())
    # on every UPDATE, so behavior is identical on both drivers.
    # MEDIUMTEXT carries TEXT affinity in SQLite (contains "TEXT").
    """
    CREATE TABLE mail_db.email_templates (
        id CHAR(36) PRIMARY KEY,
        name VARCHAR(255) NOT NULL,
        subject_template VARCHAR(998) NOT NULL,
        body_template MEDIUMTEXT NOT NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
)


def _sqlite_utc_timestamp() -> str:
    """MySQL UTC_TIMESTAMP() stand-in for SQLite: naive-UTC 'YYYY-MM-DD HH:MM:SS'."""
    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def make_admin_engine():
    """In-memory SQLite with ATTACHed auth_db/archive_db/mail_db schemas.

    StaticPool pins ONE connection (ATTACH is per-connection, so a pooled
    engine would scatter the schemas across connections); the single
    connection is shared across TestClient's threads via
    check_same_thread=False. The connect-time hook registers the MySQL
    UTC_TIMESTAMP() function the migration-token and mail read-state SQL
    use, so prod statements run verbatim on the test driver.
    """
    from sqlalchemy import create_engine, event

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _register_mysql_functions(dbapi_conn, _record):
        dbapi_conn.create_function("UTC_TIMESTAMP", 0, _sqlite_utc_timestamp)

    with engine.connect() as conn:
        conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS auth_db")
        conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS archive_db")
        conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS mail_db")
        for ddl in _DDL:
            conn.exec_driver_sql(ddl)
        conn.commit()
    return engine


@pytest.fixture()
def admin_engine():
    return make_admin_engine()


@pytest.fixture()
def client_factory(admin_engine):
    """Build a TestClient over create_app with the injected test engine."""

    from fastapi.testclient import TestClient

    def _make(expected_token="test-admin-token"):
        app = _main_mod.create_app(engine=admin_engine, expected_token=expected_token)
        return TestClient(app), expected_token

    return _make


def sql(engine, statement, params=None):
    """Run one INSERT/UPDATE against the attached schemas (test helper)."""
    with engine.connect() as conn:
        conn.execute(text(statement), params or {})
        conn.commit()
