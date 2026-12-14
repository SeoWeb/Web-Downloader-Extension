"""Admin service config + serialization unit tests — no HTTP, no DB.

Covers the production fail-fast contract (config.py mirrors the
api-gateway's hygiene) and utc_iso's defensive datetime handling (the
naive-UTC storage convention, aware datetimes from drivers, ISO strings
from the sqlite test driver, garbage in -> null out, never a raise).
"""

import importlib.util
import os
import sys
import unittest
from datetime import UTC, datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# Path setup — identical to test_admin_service.py / test_auth.py.
# ---------------------------------------------------------------------------
_shared = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared"))

_spec = importlib.util.spec_from_file_location("db", os.path.join(_shared, "db.py"))
_mod = importlib.util.module_from_spec(_spec)
sys.modules["db"] = _mod
_spec.loader.exec_module(_mod)

sys.path.insert(0, _shared)
sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..")))

os.environ.setdefault("DB_URL", "sqlite://")

# Per-service module aliases (see tests/conftest.py): register this suite's
# copies of the shared names exactly like the other suites do, regardless of
# which suite is collected first.
_PP_ALIAS = "_ppsvc_admin-service_"
if _PP_ALIAS + "config" not in sys.modules:
    for _name in ("config", "queries", "main"):
        sys.modules.pop(_name, None)

import config
import queries
from config import (
    ADMIN_API_TOKEN,
    DEV_ADMIN_TOKEN_DEFAULT,
    ConfigError,
    admin_api_token,
    validate_db_url,
    validate_prod_config,
)

sys.modules[_PP_ALIAS + "config"] = config
sys.modules[_PP_ALIAS + "queries"] = sys.modules["queries"]
sys.modules[_PP_ALIAS + "main"] = sys.modules.get("main")

_MB = 1048576


class TestValidateProdConfig(unittest.TestCase):
    def test_production_requires_token(self):
        with self.assertRaises(ConfigError):
            validate_prod_config(environment="production", admin_api_token=None)
        with self.assertRaises(ConfigError):
            validate_prod_config(environment="production", admin_api_token="   ")

    def test_production_refuses_dev_default(self):
        """A committed default must never survive into prod (the same rule
        shared/jwt_utils applies to the dev JWT secret)."""
        with self.assertRaises(ConfigError):
            validate_prod_config(environment="production", admin_api_token=DEV_ADMIN_TOKEN_DEFAULT)

    def test_production_accepts_real_token(self):
        validate_prod_config(environment="production", admin_api_token="real-secret")

    def test_non_production_passes_unvalidated(self):
        """Dev keeps working with compose defaults (fail closed at the
        middleware instead — every admin route 401s)."""
        validate_prod_config(environment="development", admin_api_token=None)
        validate_prod_config(environment="development", admin_api_token=DEV_ADMIN_TOKEN_DEFAULT)
        validate_prod_config(environment="", admin_api_token=None)
        validate_prod_config(environment="PRODUCTION".lower(), admin_api_token="ok")

    def test_environment_is_normalized(self):
        validate_prod_config(environment="dev", admin_api_token=None)
        # strip().lower() normalization: "Production " IS armed.
        with self.assertRaises(ConfigError):
            validate_prod_config(environment="Production ", admin_api_token=None)


class TestValidateDbUrl(unittest.TestCase):
    def test_missing_db_url_is_config_error(self):
        with self.assertRaises(ConfigError):
            validate_db_url(None)
        with self.assertRaises(ConfigError):
            validate_db_url("   ")

    def test_any_url_passes(self):
        validate_db_url("mysql+pymysql://pagepocket_admin:pw@mysql:3306/auth_db")


class TestEnforceStartupConfig(unittest.TestCase):
    def test_missing_db_url_exits_cleanly(self):
        env = {"DB_URL": ""}
        with (
            unittest.mock.patch.dict(os.environ, env),
            self.assertRaises(SystemExit) as ctx,
        ):
            config.enforce_startup_config()
        self.assertIn("admin-service configuration error", str(ctx.exception))

    def test_production_missing_token_exits_cleanly(self):
        env = {
            "DB_URL": "mysql+pymysql://pagepocket_admin:pw@mysql:3306/auth_db",
            "ENVIRONMENT": "production",
            ADMIN_API_TOKEN: "",
        }
        with (
            unittest.mock.patch.dict(os.environ, env),
            self.assertRaises(SystemExit),
        ):
            config.enforce_startup_config()

    def test_valid_production_boots(self):
        env = {
            "DB_URL": "mysql+pymysql://pagepocket_admin:pw@mysql:3306/auth_db",
            "ENVIRONMENT": "production",
            ADMIN_API_TOKEN: "real-secret",
        }
        with unittest.mock.patch.dict(os.environ, env):
            config.enforce_startup_config()  # must not raise


class TestAdminApiToken(unittest.TestCase):
    def test_unset_is_empty(self):
        with unittest.mock.patch.dict(os.environ, {ADMIN_API_TOKEN: ""}):
            self.assertEqual(admin_api_token(), "")

    def test_value_is_stripped(self):
        with unittest.mock.patch.dict(os.environ, {ADMIN_API_TOKEN: "  secret  "}):
            self.assertEqual(admin_api_token(), "secret")

    def test_exp_raw_arg_overrides_env(self):
        self.assertEqual(admin_api_token(" raw "), "raw")


class TestMigrationUrlBase(unittest.TestCase):
    def test_unset_falls_back_to_production_default(self):
        with unittest.mock.patch.dict(os.environ, {config.MIGRATION_URL_BASE: ""}):
            self.assertEqual(config.migration_url_base(), "https://app.pagepocket.app")

    def test_value_is_stripped_and_trailing_slash_removed(self):
        self.assertEqual(config.migration_url_base(" https://x.example.com/ "), "https://x.example.com")

    def test_blank_env_falls_back_but_explicit_empty_wins_fallback(self):
        with unittest.mock.patch.dict(os.environ, {config.MIGRATION_URL_BASE: "   "}):
            self.assertEqual(config.migration_url_base(), "https://app.pagepocket.app")
        self.assertEqual(config.migration_url_base(""), "https://app.pagepocket.app")


class TestProUrlBase(unittest.TestCase):
    """pro_url_base — the free-Pro-month gift links' mirror of
    TestMigrationUrlBase (same default, same strip/slash normalization)."""

    def test_unset_falls_back_to_production_default(self):
        with unittest.mock.patch.dict(os.environ, {config.PRO_URL_BASE: ""}):
            self.assertEqual(config.pro_url_base(), "https://app.pagepocket.app")

    def test_value_is_stripped_and_trailing_slash_removed(self):
        self.assertEqual(config.pro_url_base(" https://x.example.com/ "), "https://x.example.com")

    def test_blank_env_falls_back_but_explicit_empty_wins_fallback(self):
        with unittest.mock.patch.dict(os.environ, {config.PRO_URL_BASE: "   "}):
            self.assertEqual(config.pro_url_base(), "https://app.pagepocket.app")
        self.assertEqual(config.pro_url_base(""), "https://app.pagepocket.app")

    def test_env_override_and_raw_arg_overrides_env(self):
        with unittest.mock.patch.dict(os.environ, {config.PRO_URL_BASE: "https://pro.example.com//"}):
            self.assertEqual(config.pro_url_base(), "https://pro.example.com")
            self.assertEqual(config.pro_url_base(" https://raw.example.com/ "), "https://raw.example.com")


class TestMailConfigGetters(unittest.TestCase):
    """Mail inbox getters (admin-mail-inbox): same strip/empty-means-off
    conventions as admin_api_token. The SMTP driver keys beyond SMTP_HOST
    (port/user/password/timeout/starttls) are read by the service-local
    mailer module straight from the environment (asserted in
    test_mailer.py)."""

    def test_ingest_token_unset_is_empty(self):
        with unittest.mock.patch.dict(os.environ, {config.MAIL_INGEST_TOKEN: ""}):
            self.assertEqual(config.mail_ingest_token(), "")

    def test_ingest_token_is_stripped_and_raw_arg_overrides_env(self):
        self.assertEqual(config.mail_ingest_token("  tok  "), "tok")
        with unittest.mock.patch.dict(os.environ, {config.MAIL_INGEST_TOKEN: " env "}):
            self.assertEqual(config.mail_ingest_token(" raw "), "raw")

    def test_smtp_host_unset_is_empty_and_stripped(self):
        with unittest.mock.patch.dict(os.environ, {config.SMTP_HOST: ""}):
            self.assertEqual(config.smtp_host(), "")
        self.assertEqual(config.smtp_host(" smtp.example.test "), "smtp.example.test")

    def test_mail_from_unset_falls_back_to_inbox_address(self):
        with unittest.mock.patch.dict(os.environ, {config.MAIL_FROM: ""}):
            self.assertEqual(config.mail_from(), config.MAIL_FROM_DEFAULT)
        self.assertEqual(config.MAIL_FROM_DEFAULT, "hello@pagepocket.app")

    def test_mail_from_env_override(self):
        with unittest.mock.patch.dict(os.environ, {config.MAIL_FROM: " desk@pagepocket.app "}):
            self.assertEqual(config.mail_from(), "desk@pagepocket.app")
        self.assertEqual(config.mail_from("raw@example.com"), "raw@example.com")


class TestUtcIso(unittest.TestCase):
    def test_none_stays_none(self):
        self.assertIsNone(queries.utc_iso(None))

    def test_naive_datetime_treated_as_utc(self):
        # The storage convention: naive values ARE UTC.
        self.assertEqual(queries.utc_iso(datetime(2026, 12, 14, 9, 30, 0)), "2026-12-14T09:30:00Z")

    def test_naive_datetime_keeps_microseconds(self):
        self.assertEqual(
            queries.utc_iso(datetime(2026, 12, 14, 9, 30, 0, 123456)),
            "2026-12-14T09:30:00.123456Z",
        )

    def test_aware_utc_datetime_normalized(self):
        self.assertEqual(
            queries.utc_iso(datetime(2026, 12, 14, 9, 30, 0, tzinfo=UTC)),
            "2026-12-14T09:30:00Z",
        )

    def test_aware_non_utc_datetime_converted(self):
        """Drivers may hand back aware values — never assume the offset."""
        plus_two = timezone(timedelta(hours=2))
        self.assertEqual(
            queries.utc_iso(datetime(2026, 12, 14, 10, 0, 0, tzinfo=plus_two)),
            "2026-12-14T08:00:00Z",
        )

    def test_iso_string_from_sqlite_driver(self):
        self.assertEqual(queries.utc_iso("2026-12-14 09:30:00.000000"), "2026-12-14T09:30:00Z")

    def test_iso_string_with_z_suffix(self):
        self.assertEqual(queries.utc_iso("2026-12-14T09:30:00Z"), "2026-12-14T09:30:00Z")

    def test_iso_string_with_offset(self):
        self.assertEqual(queries.utc_iso("2026-12-14T10:00:00+02:00"), "2026-12-14T08:00:00Z")

    def test_garbage_string_becomes_null_never_raises(self):
        with self.assertLogs(queries.logger, level="WARNING"):
            self.assertIsNone(queries.utc_iso("not-a-date"))

    def test_unexpected_type_becomes_null_never_raises(self):
        with self.assertLogs(queries.logger, level="WARNING"):
            self.assertIsNone(queries.utc_iso(12345))


class TestMbRounding(unittest.TestCase):
    def test_zero_and_none_are_zero(self):
        self.assertEqual(queries._mb(0), 0.0)
        self.assertEqual(queries._mb(None), 0.0)

    def test_exact_mebibyte(self):
        self.assertEqual(queries._mb(_MB), 1.0)
        self.assertEqual(queries._mb(5 * _MB), 5.0)

    def test_rounds_to_two_decimals(self):
        self.assertEqual(queries._mb(7291456), 6.95)
        self.assertEqual(queries._mb(1_500_000), 1.43)
        self.assertEqual(queries._mb(500_000), 0.48)

    def test_byte_divisor_is_the_contract_constant(self):
        """The contract fixes MB at bytes/1048576 (MiB, not 10^6)."""
        self.assertEqual(queries.BYTES_PER_MB, _MB)


if __name__ == "__main__":
    unittest.main()
