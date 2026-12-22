"""Admin service unit tests — middleware + the three /api/admin routes.

The suite follows test_auth.py's conventions: per-service modules are
imported once under unique aliases (see tests/conftest.py), and the SQL
runs for real — here against an in-memory SQLite engine with ATTACHed
auth_db/archive_db schemas, so the service's fully qualified cross-schema
aggregation queries execute as written (they are portable SQL; MySQL runs
the same statements in prod via the SELECT-only pagepocket_admin user).
"""

import hashlib
import hmac
import unittest
import unittest.mock
import urllib.parse
from datetime import UTC, datetime

import main as _main_mod
import queries as _queries_mod
from conftest import make_admin_engine, sql
from fastapi.testclient import TestClient

_TOKEN = "test-admin-token"

# A user with three pages and a quota row, and a bare user with neither.
_USER_A = {
    "id": "11111111-1111-1111-1111-111111111111",
    "email": "alice@example.com",
    "name": "Alice",
    "plan": "pro",
    "is_verified": 1,
    "password_hash": "hash",
    "google_sub": None,
    "created_via": "password",
    "created_at": "2026-01-05T08:00:00",
    "last_login_at": "2026-12-14T09:30:00",
}
_USER_B = {
    "id": "22222222-2222-2222-2222-222222222222",
    "email": "bob@example.com",
    "name": "Bob",
    "plan": "free",
    "is_verified": 0,
    "password_hash": None,
    "google_sub": "google-sub-bob",
    "created_via": "google",
    "created_at": "2026-06-01T10:00:00",
    "last_login_at": None,
}
_PAGES_A = [
    {
        "id": "p-a3",
        "user_id": _USER_A["id"],
        "url": "https://example.com/oldest",
        "title": "Oldest",
        "size_bytes": 1048576,
        "search_indexed": 1,
        "archived_at": "2026-12-01T10:00:00",
        "extension_job_id": "job-a3",
    },
    {
        "id": "p-a1",
        "user_id": _USER_A["id"],
        "url": "https://example.com/newest",
        "title": "Newest",
        "size_bytes": 5242880,
        "search_indexed": 0,
        "archived_at": "2026-12-10T12:00:00",
        "extension_job_id": None,
    },
    {
        "id": "p-a2",
        "user_id": _USER_A["id"],
        "url": "https://example.com/middle",
        "title": "Middle",
        "size_bytes": 1000000,
        "search_indexed": 1,
        "archived_at": "2026-12-05T09:00:00",
        "extension_job_id": "job-a2",
    },
]
_QUOTA_A = {
    "user_id": _USER_A["id"],
    "pages_this_month": 7,
    "total_bytes": 10 * 1048576,
    "quota_reset_at": "2027-01-01T00:00:00",
}


def _seed(engine):
    for row in (_USER_A, _USER_B):
        cols = ", ".join(row)
        binds = ", ".join(f":{k}" for k in row)
        sql(engine, f"INSERT INTO auth_db.users ({cols}) VALUES ({binds})", row)
    for page in _PAGES_A:
        cols = ", ".join(page)
        binds = ", ".join(f":{k}" for k in page)
        sql(engine, f"INSERT INTO archive_db.pages ({cols}) VALUES ({binds})", page)
    q = _QUOTA_A
    sql(
        engine,
        "INSERT INTO archive_db.user_quotas (user_id, pages_this_month, total_bytes, quota_reset_at) "
        "VALUES (:user_id, :pages_this_month, :total_bytes, :quota_reset_at)",
        q,
    )


class TestAdminTokenMiddleware(unittest.TestCase):
    """X-Admin-Token required on every /api/admin/* route, nowhere else."""

    @classmethod
    def setUpClass(cls):
        cls.engine = make_admin_engine()
        _seed(cls.engine)
        cls.app = _main_mod.create_app(engine=cls.engine, expected_token=_TOKEN)
        cls.client = TestClient(cls.app)

    def test_missing_token_is_unauthorized(self):
        for path in ("/api/admin/users", f"/api/admin/users/{_USER_A['id']}", f"/api/admin/users/{_USER_A['id']}/pages"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 401, path)
            self.assertEqual(resp.json(), {"detail": "unauthorized"})

    def test_wrong_token_is_unauthorized(self):
        resp = self.client.get("/api/admin/users", headers={"X-Admin-Token": "nope"})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {"detail": "unauthorized"})

    def test_empty_header_is_unauthorized(self):
        resp = self.client.get("/api/admin/users", headers={"X-Admin-Token": ""})
        self.assertEqual(resp.status_code, 401)

    def test_case_insensitive_header_name_reaches_the_middleware(self):
        # HTTP header NAMES are case-insensitive (the secret VALUE is not —
        # that is covered by test_wrong_token_is_unauthorized).
        resp = self.client.get("/api/admin/users", headers={"x-admin-token": _TOKEN})
        self.assertEqual(resp.status_code, 200)

    def test_comparison_is_constant_time_compare_digest(self):
        """The middleware must never `==` secrets: assert compare_digest is
        the primitive actually consulted for admin requests."""
        with unittest.mock.patch.object(
            _main_mod.hmac, "compare_digest", wraps=hmac.compare_digest
        ) as compare:
            resp = self.client.get("/api/admin/users", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 200)
        compare.assert_called_once_with(_TOKEN.encode(), _TOKEN.encode())

    def test_healthz_is_public(self):
        """/healthz stays unauthenticated (compose healthcheck probes it)."""
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "ok")

    def test_unset_expected_token_fails_closed(self):
        """With no ADMIN_API_TOKEN configured, even a non-empty provided
        header is rejected — the middleware never compares against empty."""
        app = _main_mod.create_app(engine=self.engine, expected_token="")
        client = TestClient(app)
        resp = client.get("/api/admin/users", headers={"X-Admin-Token": "anything"})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {"detail": "unauthorized"})

    def test_token_resolved_from_env_when_not_injected(self):
        """Production resolution path: create_app() without an injected
        token reads ADMIN_API_TOKEN from the environment."""
        env = {"ADMIN_API_TOKEN": _TOKEN}
        with unittest.mock.patch.dict(_main_mod.os.environ, env):
            app = _main_mod.create_app(engine=self.engine)
            client = TestClient(app)
            ok = client.get("/api/admin/users", headers={"X-Admin-Token": _TOKEN})
            bad = client.get("/api/admin/users", headers={"X-Admin-Token": "wrong"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(bad.status_code, 401)


class TestUsersOverview(unittest.TestCase):
    """GET /api/admin/users — aggregation SQL correctness against the test DB."""

    @classmethod
    def setUpClass(cls):
        cls.engine = make_admin_engine()
        _seed(cls.engine)
        cls.client = TestClient(_main_mod.create_app(engine=cls.engine, expected_token=_TOKEN))
        resp = cls.client.get("/api/admin/users", headers={"X-Admin-Token": _TOKEN})
        assert resp.status_code == 200, resp.text
        cls.body = resp.json()

    def test_shape_contract(self):
        self.assertEqual(set(self.body.keys()), {"users", "generated_at"})
        self.assertTrue(self.body["generated_at"].endswith("Z"))
        user_keys = {
            "id", "email", "name", "plan", "is_verified", "created_at",
            "last_login_at", "created_via", "needs_migration",
            "last_download_at",
            "total_downloads", "total_bytes", "total_mb", "stored_bytes",
            "stored_mb",
            # Pending reservation ledger (fix-quota-meter-drift 4.5) —
            # additive fields only; older dashboards ignore unknown keys.
            "pending_reservations", "pending_reservation_bytes",
        }
        for user in self.body["users"]:
            self.assertEqual(set(user.keys()), user_keys)

    def test_includes_all_users_in_created_order(self):
        users = self.body["users"]
        self.assertEqual([u["id"] for u in users], [_USER_A["id"], _USER_B["id"]])
        self.assertEqual(users[0]["email"], "alice@example.com")
        self.assertEqual(users[1]["email"], "bob@example.com")

    def test_aggregates_for_user_with_pages_and_quota(self):
        alice = self.body["users"][0]
        self.assertEqual(alice["total_downloads"], 3)
        # 1048576 + 5242880 + 1000000 = 7291456 bytes -> 6.95 MB
        self.assertEqual(alice["stored_bytes"], 7291456)
        self.assertEqual(alice["stored_mb"], 6.95)
        self.assertEqual(alice["total_bytes"], 10 * 1048576)
        self.assertEqual(alice["total_mb"], 10.0)
        self.assertEqual(alice["last_download_at"], "2026-12-10T12:00:00Z")
        self.assertEqual(alice["last_login_at"], "2026-12-14T09:30:00Z")
        self.assertEqual(alice["created_at"], "2026-01-05T08:00:00Z")
        self.assertEqual(alice["created_via"], "password")
        self.assertTrue(alice["is_verified"])
        self.assertEqual(alice["plan"], "pro")

    def test_aggregates_for_user_without_pages_or_quota(self):
        """LEFT JOINs keep the bare user: zeros, NULLs, all-or-nothing."""
        bob = self.body["users"][1]
        self.assertEqual(bob["total_downloads"], 0)
        self.assertIsNone(bob["last_download_at"])
        self.assertEqual(bob["stored_bytes"], 0)
        self.assertEqual(bob["stored_mb"], 0.0)
        self.assertEqual(bob["total_bytes"], 0)
        self.assertEqual(bob["total_mb"], 0.0)
        self.assertIsNone(bob["last_login_at"])
        self.assertEqual(bob["created_via"], "google")
        self.assertFalse(bob["is_verified"])

    def test_empty_db_returns_empty_list_not_error(self):
        client = TestClient(_main_mod.create_app(engine=make_admin_engine(), expected_token=_TOKEN))
        resp = client.get("/api/admin/users", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"users": [], "generated_at": resp.json()["generated_at"]})
        self.assertTrue(resp.json()["generated_at"].endswith("Z"))


class TestUserDetail(unittest.TestCase):
    """GET /api/admin/users/{user_id} — profile + stats, 404 for unknown."""

    @classmethod
    def setUpClass(cls):
        cls.engine = make_admin_engine()
        _seed(cls.engine)
        cls.client = TestClient(_main_mod.create_app(engine=cls.engine, expected_token=_TOKEN))

    def test_detail_shape_and_values(self):
        resp = self.client.get(f"/api/admin/users/{_USER_A['id']}", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(set(body.keys()), {"user", "stats"})
        self.assertEqual(
            set(body["user"].keys()),
            {
                "id", "email", "name", "plan", "plan_expires_at", "is_verified",
                "created_at", "last_login_at", "token_version", "has_password",
                "has_google", "needs_migration", "created_via",
            },
        )
        user = body["user"]
        self.assertEqual(user["id"], _USER_A["id"])
        self.assertTrue(user["has_password"])
        self.assertFalse(user["has_google"])
        self.assertEqual(user["created_via"], "password")
        self.assertEqual(user["token_version"], 1)
        self.assertIsNone(user["plan_expires_at"])  # seed sets no expiry
        self.assertEqual(body["stats"]["total_downloads"], 3)
        self.assertEqual(body["stats"]["stored_bytes"], 7291456)
        self.assertEqual(body["stats"]["total_mb"], 10.0)
        self.assertEqual(body["stats"]["pages_this_month"], 7)
        self.assertEqual(body["stats"]["quota_reset_at"], "2027-01-01T00:00:00Z")
        self.assertEqual(body["stats"]["last_download_at"], "2026-12-10T12:00:00Z")

    def test_plan_expires_at_serializes_as_utc_z(self):
        """A granted Pro window (plan_expires_at set) reaches the payload
        as a UTC Z timestamp — the dashboard's "Pro until" row feeds on it;
        NULL (no active grant) stays JSON null."""
        row = {
            "id": "55555555-5555-5555-5555-555555555555",
            "email": "gifted@example.com",
            "name": "Gifted",
            "plan": "pro",
            "plan_expires_at": "2027-01-13T10:00:00",
            "is_verified": 1,
            "password_hash": "hash",
            "google_sub": None,
            "created_via": "password",
            "created_at": "2026-12-14T00:00:00",
            "last_login_at": None,
        }
        cols = ", ".join(row)
        binds = ", ".join(f":{k}" for k in row)
        sql(self.engine, f"INSERT INTO auth_db.users ({cols}) VALUES ({binds})", row)
        resp = self.client.get(f"/api/admin/users/{row['id']}", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["user"]["plan_expires_at"], "2027-01-13T10:00:00Z")

    def test_google_only_user_flags_and_null_quota_columns(self):
        """No user_quotas row -> pages_this_month/quota_reset_at are null;
        NULL password_hash + set google_sub -> has_password/has_google flip."""
        resp = self.client.get(f"/api/admin/users/{_USER_B['id']}", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 200)
        user = resp.json()["user"]
        self.assertFalse(user["has_password"])
        self.assertTrue(user["has_google"])
        self.assertEqual(user["created_via"], "google")
        self.assertIsNone(user["last_login_at"])
        stats = resp.json()["stats"]
        self.assertIsNone(stats["pages_this_month"])
        self.assertIsNone(stats["quota_reset_at"])
        self.assertIsNone(stats["last_download_at"])
        self.assertEqual(stats["stored_bytes"], 0)

    def test_legacy_user_created_via_serializes_as_null(self):
        """Accounts created before origin tracking keep created_via NULL —
        it must reach both payloads as JSON null, never a string."""
        row = {
            "id": "33333333-3333-3333-3333-333333333333",
            "email": "legacy@example.com",
            "name": "Legacy",
            "plan": "free",
            "is_verified": 1,
            "password_hash": "hash",
            "google_sub": None,
            "created_at": "2020-01-01T00:00:00",
            "last_login_at": None,
        }
        cols = ", ".join(row)
        binds = ", ".join(f":{k}" for k in row)
        sql(self.engine, f"INSERT INTO auth_db.users ({cols}) VALUES ({binds})", row)
        client = TestClient(_main_mod.create_app(engine=self.engine, expected_token=_TOKEN))
        listed = client.get("/api/admin/users", headers={"X-Admin-Token": _TOKEN}).json()["users"]
        legacy = next(u for u in listed if u["id"] == row["id"])
        self.assertIsNone(legacy["created_via"])
        detail = client.get(f"/api/admin/users/{row['id']}", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(detail.status_code, 200)
        self.assertIsNone(detail.json()["user"]["created_via"])

    def test_unknown_user_is_404_not_found(self):
        resp = self.client.get("/api/admin/users/ghost", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"detail": "not found"})


class TestNeedsMigrationField(unittest.TestCase):
    """Derived needs_migration = password_hash IS NOT NULL AND google_sub IS NULL
    (password-only accounts are the migration-link targets)."""

    @classmethod
    def setUpClass(cls):
        cls.engine = make_admin_engine()
        _seed(cls.engine)
        cls.client = TestClient(_main_mod.create_app(engine=cls.engine, expected_token=_TOKEN))

    def test_serialized_in_list_and_detail_as_booleans(self):
        users = self.client.get("/api/admin/users", headers={"X-Admin-Token": _TOKEN}).json()["users"]
        by_id = {u["id"]: u for u in users}
        # Alice: password_hash set, no google_sub -> needs migration.
        self.assertIs(by_id[_USER_A["id"]]["needs_migration"], True)
        # Bob: google_sub set (password_hash NULL) -> does NOT.
        self.assertIs(by_id[_USER_B["id"]]["needs_migration"], False)
        for uid, expected in ((_USER_A["id"], True), (_USER_B["id"], False)):
            detail = self.client.get(f"/api/admin/users/{uid}", headers={"X-Admin-Token": _TOKEN})
            self.assertEqual(detail.status_code, 200)
            self.assertIs(detail.json()["user"]["needs_migration"], expected)

    def test_google_linked_password_account_needs_no_migration(self):
        """has_password AND has_google (auto-linked account) -> false, even
        though the password hash is still present."""
        row = {
            "id": "44444444-4444-4444-4444-444444444444",
            "email": "linked@example.com",
            "name": "Linked",
            "plan": "free",
            "is_verified": 1,
            "password_hash": "hash",
            "google_sub": "google-sub-linked",
            "created_via": "password",
            "created_at": "2026-03-03T00:00:00",
            "last_login_at": None,
        }
        cols = ", ".join(row)
        binds = ", ".join(f":{k}" for k in row)
        sql(self.engine, f"INSERT INTO auth_db.users ({cols}) VALUES ({binds})", row)
        detail = self.client.get(f"/api/admin/users/{row['id']}", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(detail.status_code, 200)
        user = detail.json()["user"]
        self.assertTrue(user["has_password"])
        self.assertTrue(user["has_google"])
        self.assertIs(user["needs_migration"], False)


class TestMigrationLink(unittest.TestCase):
    """POST /api/admin/users/{user_id}/migration-link — the admin API's only
    write: sha256 of a raw token stored, raw value returned in the URL only.

    These tests WRITE, so unlike the read-only suites above each test gets
    its own engine (no cross-test row leakage).
    """

    def setUp(self):
        self.engine = make_admin_engine()
        _seed(self.engine)
        self.client = TestClient(_main_mod.create_app(engine=self.engine, expected_token=_TOKEN))

    def _tokens(self):
        with self.engine.connect() as conn:
            rows = conn.execute(_queries_mod.text(
                "SELECT id, user_id, token_hash, expires_at, used_at, created_at "
                "FROM auth_db.migration_tokens ORDER BY created_at ASC, id ASC"
            )).all()
        return [dict(r._mapping) for r in rows]

    def test_shape_url_expiry_email(self):
        before = datetime.now(UTC)
        resp = self.client.post(
            f"/api/admin/users/{_USER_A['id']}/migration-link",
            headers={"X-Admin-Token": _TOKEN},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(set(body.keys()), {"url", "expires_at", "user_email"})
        self.assertEqual(body["user_email"], _USER_A["email"])
        # URL: default MIGRATION_URL_BASE + raw token in the query string.
        self.assertTrue(body["url"].startswith("https://app.pagepocket.app/migrate?token="), body["url"])
        parsed = urllib.parse.urlparse(body["url"])
        raw = urllib.parse.parse_qs(parsed.query)["token"][0]
        self.assertGreaterEqual(len(raw), 32)
        # Only the sha256 hexdigest is stored — never the raw value.
        rows = self._tokens()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["token_hash"], hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(len(rows[0]["token_hash"]), 64)
        self.assertNotEqual(rows[0]["token_hash"], raw)
        self.assertIsNone(rows[0]["used_at"])
        # expires_at ~30 days out (clock taken around the request).
        exp = datetime.fromisoformat(body["expires_at"].replace("Z", ""))
        delta = exp.replace(tzinfo=UTC) - before
        self.assertAlmostEqual(delta.total_seconds(), 30 * 86400, delta=5)
        self.assertTrue(body["expires_at"].endswith("Z"))

    def test_unknown_user_is_404(self):
        resp = self.client.post(
            "/api/admin/users/ghost/migration-link", headers={"X-Admin-Token": _TOKEN}
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"detail": "user not found"})
        self.assertEqual(self._tokens(), [])

    def test_missing_token_is_unauthorized(self):
        resp = self.client.post(f"/api/admin/users/{_USER_A['id']}/migration-link")
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {"detail": "unauthorized"})
        self.assertEqual(self._tokens(), [])

    def test_non_post_is_405(self):
        resp = self.client.get(
            f"/api/admin/users/{_USER_A['id']}/migration-link",
            headers={"X-Admin-Token": _TOKEN},
        )
        self.assertEqual(resp.status_code, 405)

    def test_regeneration_invalidates_the_previous_token(self):
        """Single-active-token policy: the old unclaimed link dies by expiry
        (expires_at <= now, used_at still NULL), only the new one stays live."""
        first = self.client.post(
            f"/api/admin/users/{_USER_A['id']}/migration-link", headers={"X-Admin-Token": _TOKEN}
        ).json()
        first_raw = urllib.parse.parse_qs(urllib.parse.urlparse(first["url"]).query)["token"][0]
        second = self.client.post(
            f"/api/admin/users/{_USER_A['id']}/migration-link", headers={"X-Admin-Token": _TOKEN}
        )
        self.assertEqual(second.status_code, 200)
        second_raw = urllib.parse.parse_qs(urllib.parse.urlparse(second.json()["url"]).query)["token"][0]
        self.assertNotEqual(first_raw, second_raw)
        now = datetime.now(UTC)
        rows = self._tokens()
        self.assertEqual(len(rows), 2)
        by_hash = {r["token_hash"]: r for r in rows}
        old = by_hash[hashlib.sha256(first_raw.encode()).hexdigest()]
        new = by_hash[hashlib.sha256(second_raw.encode()).hexdigest()]
        self.assertIsNotNone(old["expires_at"])
        old_exp = old["expires_at"] if not isinstance(old["expires_at"], str) \
            else datetime.fromisoformat(old["expires_at"])
        self.assertLessEqual(old_exp.replace(tzinfo=UTC), now)  # invalidated
        self.assertIsNone(old["used_at"])  # expiry, never a redemption
        new_exp = new["expires_at"] if not isinstance(new["expires_at"], str) \
            else datetime.fromisoformat(new["expires_at"])
        self.assertGreater(new_exp.replace(tzinfo=UTC), now)  # still live
        self.assertIsNone(new["used_at"])

    def test_migration_url_base_env_override(self):
        """MIGRATION_URL_BASE replaces the default prefix (slash-normalized)."""
        env = {"MIGRATION_URL_BASE": "https://admin.pagepocket.app///"}
        with unittest.mock.patch.dict(_main_mod.os.environ, env):
            resp = self.client.post(
                f"/api/admin/users/{_USER_A['id']}/migration-link",
                headers={"X-Admin-Token": _TOKEN},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["url"].startswith("https://admin.pagepocket.app/migrate?token="))


class TestPendingReservations(unittest.TestCase):
    """Pending quota reservations per user (fix-quota-meter-drift task 4.5):
    COUNT + SUM(bytes) from archive_db.quota_reservations exposed additively
    on the users overview and the detail stats, so "meter > stored" can be
    read as in-flight vs leaked. The aggregates MUST NOT fan out the pages
    join (a second one-to-many LEFT JOIN would inflate downloads/stored)."""

    @classmethod
    def setUpClass(cls):
        cls.engine = make_admin_engine()
        _seed(cls.engine)
        # Alice has two in-flight reservations (an upload running now);
        # Bob has none. One reservation carries pages=2 for the SUM test.
        for res in (
            {
                "id": "res-1",
                "user_id": _USER_A["id"],
                "extension_job_id": "job-res-1",
                "bytes": 300000,
                "pages": 1,
                "quota_window_reset_at": "2027-01-01T00:00:00",
                "instance_id": "instance-a",
                "created_at": "2026-12-20T10:00:00",
            },
            {
                "id": "res-2",
                "user_id": _USER_A["id"],
                "extension_job_id": None,
                "bytes": 200000,
                "pages": 2,
                "quota_window_reset_at": "2027-01-01T00:00:00",
                "instance_id": "instance-a",
                "created_at": "2026-12-20T11:00:00",
            },
        ):
            cols = ", ".join(res)
            binds = ", ".join(f":{k}" for k in res)
            sql(
                cls.engine,
                f"INSERT INTO archive_db.quota_reservations ({cols}) VALUES ({binds})",
                res,
            )
        cls.client = TestClient(_main_mod.create_app(engine=cls.engine, expected_token=_TOKEN))

    def test_overview_counts_pending_reservations_and_bytes(self):
        users = self.client.get(
            "/api/admin/users", headers={"X-Admin-Token": _TOKEN}
        ).json()["users"]
        alice = next(u for u in users if u["id"] == _USER_A["id"])
        bob = next(u for u in users if u["id"] == _USER_B["id"])
        self.assertEqual(alice["pending_reservations"], 2)
        self.assertEqual(alice["pending_reservation_bytes"], 500000)
        self.assertEqual(bob["pending_reservations"], 0)
        self.assertEqual(bob["pending_reservation_bytes"], 0)

    def test_detail_stats_count_pending_reservations_and_bytes(self):
        stats = self.client.get(
            f"/api/admin/users/{_USER_A['id']}", headers={"X-Admin-Token": _TOKEN}
        ).json()["stats"]
        self.assertEqual(stats["pending_reservations"], 2)
        self.assertEqual(stats["pending_reservation_bytes"], 500000)

    def test_user_without_reservations_gets_zeros(self):
        stats = self.client.get(
            f"/api/admin/users/{_USER_B['id']}", headers={"X-Admin-Token": _TOKEN}
        ).json()["stats"]
        self.assertEqual(stats["pending_reservations"], 0)
        self.assertEqual(stats["pending_reservation_bytes"], 0)

    def test_reservation_rows_do_not_fan_out_page_aggregates(self):
        """Scalar subqueries, not a second LEFT JOIN: 2 reservations × 3 pages
        would multiply total_downloads/stored_bytes by 3."""
        alice = self.client.get(
            "/api/admin/users", headers={"X-Admin-Token": _TOKEN}
        ).json()["users"][0]
        self.assertEqual(alice["total_downloads"], 3)
        self.assertEqual(alice["stored_bytes"], 7291456)
        stats = self.client.get(
            f"/api/admin/users/{_USER_A['id']}", headers={"X-Admin-Token": _TOKEN}
        ).json()["stats"]
        self.assertEqual(stats["total_downloads"], 3)
        self.assertEqual(stats["stored_bytes"], 7291456)


class TestUserPages(unittest.TestCase):
    """GET /api/admin/users/{user_id}/pages — newest-first page listing."""

    @classmethod
    def setUpClass(cls):
        cls.engine = make_admin_engine()
        _seed(cls.engine)
        cls.client = TestClient(_main_mod.create_app(engine=cls.engine, expected_token=_TOKEN))

    def test_pages_ordered_newest_first_with_count(self):
        resp = self.client.get(f"/api/admin/users/{_USER_A['id']}/pages", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(set(body.keys()), {"pages", "count"})
        self.assertEqual(body["count"], 3)
        self.assertEqual([p["id"] for p in body["pages"]], ["p-a1", "p-a2", "p-a3"])
        page_keys = {
            "id", "url", "title", "size_bytes", "size_mb",
            "search_indexed", "archived_at", "extension_job_id",
        }
        for page in body["pages"]:
            self.assertEqual(set(page.keys()), page_keys)
        newest = body["pages"][0]
        self.assertEqual(newest["size_bytes"], 5242880)
        self.assertEqual(newest["size_mb"], 5.0)
        self.assertEqual(newest["archived_at"], "2026-12-10T12:00:00Z")
        self.assertIsNone(newest["extension_job_id"])
        self.assertFalse(newest["search_indexed"])

    def test_user_without_pages_gets_empty_list(self):
        resp = self.client.get(f"/api/admin/users/{_USER_B['id']}/pages", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"pages": [], "count": 0})

    def test_unknown_user_is_404_not_found(self):
        resp = self.client.get("/api/admin/users/ghost/pages", headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"detail": "not found"})


class TestMixedNaiveAwareDatetimes(unittest.TestCase):
    """Driver-reality defense: values that arrive as aware datetimes (or
    offset-bearing strings from the sqlite test driver) must serialize as
    correct UTC Z timestamps through the full HTTP path."""

    def test_aware_offset_values_are_normalized_to_utc(self):
        engine = make_admin_engine()
        row = {
            "id": "p-tz",
            "user_id": _USER_A["id"],
            "url": "https://example.com/tz",
            "title": "TZ",
            "size_bytes": 0,
            "search_indexed": 1,
            # 10:00+02:00 == 08:00Z — sqlite hands this back as a STRING.
            "archived_at": "2026-12-10T10:00:00+02:00",
            "extension_job_id": None,
        }
        cols = ", ".join(row)
        binds = ", ".join(f":{k}" for k in row)
        sql(engine, f"INSERT INTO archive_db.pages ({cols}) VALUES ({binds})", row)
        sql(
            engine,
            "INSERT INTO auth_db.users (id, email, name, plan, is_verified, created_at, last_login_at) "
            "VALUES (:id, :email, :name, :plan, :verified, :created_at, :login)",
            {
                "id": _USER_A["id"],
                "email": _USER_A["email"],
                "name": _USER_A["name"],
                "plan": _USER_A["plan"],
                "verified": 1,
                "created_at": "2026-01-05T08:00:00Z",
                "login": "2026-12-14T11:30:00+01:00",
            },
        )
        client = TestClient(_main_mod.create_app(engine=engine, expected_token=_TOKEN))
        users = client.get("/api/admin/users", headers={"X-Admin-Token": _TOKEN}).json()["users"]
        self.assertEqual(users[0]["last_download_at"], "2026-12-10T08:00:00Z")
        self.assertEqual(users[0]["last_login_at"], "2026-12-14T10:30:00Z")
        pages = client.get(
            f"/api/admin/users/{_USER_A['id']}/pages", headers={"X-Admin-Token": _TOKEN}
        ).json()["pages"]
        self.assertEqual(pages[0]["archived_at"], "2026-12-10T08:00:00Z")


class TestGetAdminEngine(unittest.TestCase):
    """get_admin_engine resolves DB_URL from the environment (compose)."""

    def test_reads_db_url_from_env(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            url = f"sqlite:///{tmp}/admin-engine-test.db"
            with unittest.mock.patch.dict(_queries_mod.os.environ, {"DB_URL": url}):
                engine = _queries_mod.get_admin_engine()
            self.assertEqual(str(engine.url), url)
            engine.dispose()

    def test_explicit_url_wins(self):
        engine = _queries_mod.get_admin_engine("sqlite://")
        self.assertEqual(str(engine.url), "sqlite://")
        engine.dispose()


if __name__ == "__main__":
    unittest.main()


# -- Self-diagnosing grant failures (harden-admin-grants D5) -----------------


def _pymysql_error(errno, message):
    import pymysql

    return pymysql.err.OperationalError(errno, message)


def _wrapped(errno, message, statement="SELECT t.id FROM mail_db.email_templates t"):
    """The same pymysql error the way SQLAlchemy surfaces it in prod."""
    import sqlalchemy.exc

    return sqlalchemy.exc.OperationalError(statement, {}, _pymysql_error(errno, message))


_MSG_1142 = (
    "SELECT command denied to user 'pagepocket_admin'@'172.18.0.5' "
    "for table 'email_templates'"
)
_MSG_1143 = (
    "SELECT command denied to user 'pagepocket_admin'@'172.18.0.5' "
    "for column 'password_hash' in table 'users'"
)
_MSG_1044 = "Access denied for user 'pagepocket_admin'@'%' to database 'mail_db'"
_HINT = (
    "admin DB user missing grants — run scripts/prod/create-admin-db-user.sh "
    "--yes on the host"
)


class TestGrantFailureDiagnosis(unittest.TestCase):
    """MySQL 1142/1143/1044 -> JSON admin_grant_missing 500 + marker log line;
    1141 and every other exception keep the bare plain-text 500."""

    def setUp(self):
        app = _main_mod.create_app(engine=make_admin_engine(), expected_token=_TOKEN)
        # raise_server_exceptions=False: assert the response the CLIENT sees
        # (ServerErrorMiddleware re-raises after the handler answered).
        self.client = TestClient(app, raise_server_exceptions=False)

    def _get_templates_raising(self, exc):
        with unittest.mock.patch.object(_main_mod, "list_templates", side_effect=exc):
            return self.client.get(
                "/api/admin/mail/templates", headers={"X-Admin-Token": _TOKEN}
            )

    def _assert_diagnosed(self, exc, table, privilege):
        with self.assertLogs(_main_mod.logger, level="ERROR") as logs:
            resp = self._get_templates_raising(exc)
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(
            resp.json(),
            {
                "error": "admin_grant_missing",
                "table": table,
                "privilege": privilege,
                "hint": _HINT,
            },
        )
        self.assertIn("create-admin-db-user.sh --yes", resp.json()["hint"])
        marker = [m for m in logs.records if m.getMessage().startswith("admin_grant_missing")]
        self.assertEqual(len(marker), 1, [r.getMessage() for r in logs.records])
        line = marker[0].getMessage()
        self.assertEqual(marker[0].levelname, "ERROR")
        self.assertIn(f"table={table}", line)
        self.assertIn("route=GET /api/admin/mail/templates", line)
        self.assertIn('fix="run scripts/prod/create-admin-db-user.sh --yes on the host"', line)
        return line

    def _assert_bare(self, exc):
        with self.assertNoLogs(_main_mod.logger, level="ERROR"):
            resp = self._get_templates_raising(exc)
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.text, "Internal Server Error")
        self.assertNotIn("admin_grant_missing", resp.text)

    # (a) 1142, raw and SQLAlchemy-wrapped
    def test_1142_raw(self):
        line = self._assert_diagnosed(_pymysql_error(1142, _MSG_1142), "email_templates", "SELECT")
        self.assertIn("errno=1142", line)
        self.assertIn("privilege=SELECT", line)

    def test_1142_wrapped_resolves_schema_from_statement(self):
        self._assert_diagnosed(_wrapped(1142, _MSG_1142), "mail_db.email_templates", "SELECT")

    def test_1142_chained_via_cause(self):
        try:
            try:
                raise _pymysql_error(1142, _MSG_1142)
            except Exception as inner:
                raise RuntimeError("query helper failed") from inner
        except RuntimeError as outer:
            exc = outer
        self._assert_diagnosed(exc, "email_templates", "SELECT")

    # (b) 1143 and 1044 — same diagnosis
    def test_1143_raw_and_wrapped(self):
        self._assert_diagnosed(_pymysql_error(1143, _MSG_1143), "users", "SELECT")
        self._assert_diagnosed(
            _wrapped(1143, _MSG_1143, "SELECT u.password_hash FROM auth_db.users u"),
            "auth_db.users",
            "SELECT",
        )

    def test_1044_raw_and_wrapped(self):
        self._assert_diagnosed(_pymysql_error(1044, _MSG_1044), "mail_db.*", "unknown")
        self._assert_diagnosed(_wrapped(1044, _MSG_1044), "mail_db.*", "unknown")

    # (c) 1141, 1045 and unrelated errors keep the bare 500
    def test_1141_is_not_a_grant_failure(self):
        msg = "There is no such grant defined for user 'pagepocket_admin' on host '%'"
        self._assert_bare(_pymysql_error(1141, msg))
        self._assert_bare(_wrapped(1141, msg))

    def test_1045_login_failure_is_not_a_grant_failure(self):
        self._assert_bare(
            _wrapped(1045, "Access denied for user 'pagepocket_admin'@'x' (using password: YES)")
        )

    def test_unrelated_operational_error_is_bare(self):
        self._assert_bare(_wrapped(2013, "Lost connection to MySQL server during query"))

    def test_non_db_exception_is_bare(self):
        self._assert_bare(ValueError("boom"))

    # (d) extraction from the incident's exact error text
    def test_parse_incident_message(self):
        self.assertEqual(
            _main_mod.parse_grant_error(1142, _MSG_1142),
            ("SELECT", "email_templates"),
        )
        self.assertEqual(
            _main_mod.parse_grant_error(
                1142, _MSG_1142, "SELECT t.id FROM mail_db.email_templates t"
            ),
            ("SELECT", "mail_db.email_templates"),
        )
        self.assertEqual(
            _main_mod.parse_grant_error(
                1142,
                "DELETE command denied to user 'a'@'b' for table 'mail_db.email_templates'",
            ),
            ("DELETE", "mail_db.email_templates"),
        )
        self.assertEqual(_main_mod.parse_grant_error(1142, "garbled"), ("unknown", "unknown"))
