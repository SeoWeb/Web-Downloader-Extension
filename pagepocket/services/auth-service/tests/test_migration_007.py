"""Migration 007 head-check (pro-gift-links).

Runs the auth-service alembic chain FROM 006 (the revision every prod DB
sits at) → head against a scratch SQLite DB and asserts what 007 must have
produced. The prod path is MySQL; SQLite stands in here because the unit
suite is hermetic — and the pre-007 schema is built from the CURRENT
models, then rolled back to its 006 shape (drop pro_grant_tokens + drop
users.plan_expires_at), so 007 is exercised exactly like deploy applies it:
`alembic upgrade head` on a 006-stamped DB.

(Alembic itself is the single authoritative schema mechanism — 5.6 — so a
broken 007 must fail loudly here, not on a prod deploy. The full
empty→head chain cannot run on SQLite: 002 carries a MySQL-only
ALTER COLUMN ... DROP NOT NULL, which is why this test starts at 006.)

Run standalone: PYTHONPATH=../../shared:../../shared/proto_generated python3
    -m pytest tests/test_migration_007.py -q
(the alembic env.py imports models via __file__-relative paths, so cwd does
not matter).
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

_SHARED = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared"))

if "db" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("db", os.path.join(_SHARED, "db.py"))
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["db"] = _mod
    _spec.loader.exec_module(_mod)

sys.path.insert(0, _SHARED)
sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..")))

_SERVICE_DIR = Path(__file__).resolve().parent.parent

# The revision 007 revises — what every production auth_db is stamped with
# before the deploy runs `alembic upgrade head`.
BASELINE_REVISION = "006"


class TestMigration007(unittest.TestCase):
    """006-stamped DB → alembic head: 007's table + users column exist."""

    @classmethod
    def setUpClass(cls):
        import sqlalchemy
        from alembic import command
        from alembic.config import Config

        fd, cls._db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        cls._db_url = f"sqlite:///{cls._db_path}"
        cls._sa = sqlalchemy
        cls._engine = sqlalchemy.create_engine(cls._db_url)

        # 006-state from the CURRENT models: create everything, then undo
        # exactly what 007 contributes.
        from db import Base

        # Import models so the metadata is populated (relative to this dir).
        sys.path.insert(0, str(_SERVICE_DIR))
        import models  # noqa: F401

        Base.metadata.create_all(cls._engine)
        with cls._engine.begin() as conn:
            conn.execute(cls._sa.text("DROP TABLE pro_grant_tokens"))
            conn.execute(cls._sa.text("ALTER TABLE users DROP COLUMN plan_expires_at"))
            conn.execute(
                cls._sa.text(
                    "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL, "
                    "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
                )
            )
            conn.execute(
                cls._sa.text(
                    f"INSERT INTO alembic_version (version_num) VALUES ('{BASELINE_REVISION}')"
                )
            )

        cfg = Config(str(_SERVICE_DIR / "alembic.ini"))
        cfg.set_main_option("script_location", str(_SERVICE_DIR / "alembic"))
        os.environ["DB_URL"] = cls._db_url
        command.upgrade(cfg, "head")
        # alembic ran the DDL on ITS OWN engine; pooled connections created
        # during the build phase above hold stale SQLite snapshots, so drop
        # them before any reflection (get_indexes otherwise sees the
        # pre-007 world forever).
        cls._engine.dispose()

    @classmethod
    def tearDownClass(cls):
        cls._engine.dispose()
        os.unlink(cls._db_path)

    def test_upgrade_reached_007(self):
        with self._engine.begin() as conn:
            version = conn.execute(
                self._sa.text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        self.assertEqual(version, "007")

    def test_single_head_is_007(self):
        from alembic.script import ScriptDirectory

        heads = ScriptDirectory(str(_SERVICE_DIR / "alembic")).get_heads()
        self.assertEqual(heads, ["007"])

    def test_pro_grant_tokens_table_shape(self):
        insp = self._sa.inspect(self._engine)
        self.assertIn("pro_grant_tokens", insp.get_table_names())
        cols = {c["name"]: c for c in insp.get_columns("pro_grant_tokens")}
        for name in ("id", "user_id", "token_hash", "expires_at", "used_at", "created_at"):
            self.assertIn(name, cols, name)
        self.assertEqual(cols["id"]["type"].length, 36)
        self.assertEqual(cols["token_hash"]["type"].length, 64)
        self.assertTrue(cols["used_at"]["nullable"])  # NULL = unclaimed
        self.assertFalse(cols["expires_at"]["nullable"])
        self.assertFalse(cols["user_id"]["nullable"])

    def test_pro_grant_tokens_indexes(self):
        insp = self._sa.inspect(self._engine)
        ix = {i["name"] for i in insp.get_indexes("pro_grant_tokens")}
        self.assertIn("ix_pro_grant_tokens_user_id", ix)

    def test_token_hash_unique(self):
        # Inline UNIQUE (contract: token_hash VARCHAR(64) UNIQUE NOT NULL).
        # SQLite manifests it as a sqlite_autoindex, which SQLAlchemy's
        # inspector hides — assert against the stored DDL instead.
        with self._engine.begin() as conn:
            ddl = conn.execute(
                self._sa.text(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='pro_grant_tokens'"
                )
            ).scalar_one()
        self.assertIn("token_hash", ddl)
        flat = " ".join(ddl.upper().split())
        self.assertRegex(flat, r"UNIQUE\s*\(\s*TOKEN_HASH\s*\)|TOKEN_HASH[^,]*UNIQUE")
        self.assertRegex(flat, r"TOKEN_HASH VARCHAR\(64\) NOT NULL")

    def test_users_plan_expires_at_column(self):
        cols = {c["name"]: c for c in self._sa.inspect(self._engine).get_columns("users")}
        self.assertIn("plan_expires_at", cols)
        self.assertTrue(cols["plan_expires_at"]["nullable"])

    def test_round_trip_insert_and_redeem_semantics(self):
        """The redemption claim UPDATE works against the migrated schema:
        exactly the unclaimed, unexpired row wins."""
        with self._engine.begin() as conn:
            conn.execute(
                self._sa.text(
                    "INSERT INTO users (id, email, password_hash, name, plan, is_verified, created_at) "
                    "VALUES ('u-1', 'm7@example.com', NULL, 'M7', 'free', 1, CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                self._sa.text(
                    "INSERT INTO pro_grant_tokens (id, user_id, token_hash, expires_at, used_at, created_at) "
                    "VALUES ('t-1', 'u-1', 'h-live', "
                    "datetime('now', '+30 days'), NULL, CURRENT_TIMESTAMP)"
                )
            )
        claim_sql = (
            "UPDATE pro_grant_tokens SET used_at = CURRENT_TIMESTAMP "
            "WHERE token_hash = 'h-live' AND used_at IS NULL "
            "AND expires_at > CURRENT_TIMESTAMP"
        )
        with self._engine.begin() as conn:
            self.assertEqual(conn.execute(self._sa.text(claim_sql)).rowcount, 1)
            # Replay loses (single-use).
            self.assertEqual(conn.execute(self._sa.text(claim_sql)).rowcount, 0)


if __name__ == "__main__":
    unittest.main()
