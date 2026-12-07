"""Archive-service config unit tests (deploy-pipeline-hardening 3.3/D7).

archive-service receives JWT_SECRET from compose just like the gateway and
auth-service, but had no config module at all — the shared fail-fast
(shared/jwt_utils.validate_jwt_secret, "Production Secrets Have No Committed
Defaults") was unreachable here. Covers the service's delegation wrapper:

- production + dev default JWT_SECRET -> ConfigError / clean SystemExit;
- production + a real random secret   -> configures fine;
- development + dev default           -> fine.
"""

import os
import sys
import unittest
import unittest.mock

# ---------------------------------------------------------------------------
# Path setup — same pattern as test_archive.py: shared/ plus this service's
# dir (for its config module).
# ---------------------------------------------------------------------------
_shared = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared"))
_service = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))

sys.path.insert(0, _shared)
sys.path.insert(0, os.path.join(_shared, "proto_generated"))
sys.path.insert(0, _service)

# jwt_utils reads JWT_SECRET at import time when the delegation first pulls it
# in; keep this process's env a valid development one (the prod cases below
# pass explicit values / mocked env dicts, not the process env).
os.environ.setdefault("JWT_SECRET", "test-secret-key")
os.environ.pop("ENVIRONMENT", None)

import config as archive_config  # this service's config module (lazy jwt_utils)
from jwt_utils import DEV_JWT_SECRET_DEFAULT


class TestArchiveJwtSecretFailFast(unittest.TestCase):
    def test_production_with_dev_default_refused(self):
        with self.assertRaises(archive_config.ConfigError) as ctx:
            archive_config.validate_prod_config(
                environment="production", jwt_secret=DEV_JWT_SECRET_DEFAULT
            )
        self.assertIn("development default", str(ctx.exception))

    def test_production_with_missing_secret_refused(self):
        for bad in (None, "", "   "):
            with self.assertRaises(archive_config.ConfigError):
                archive_config.validate_prod_config(environment="production", jwt_secret=bad)

    def test_production_with_real_random_secret_accepted(self):
        import secrets

        archive_config.validate_prod_config(
            environment="production", jwt_secret=secrets.token_urlsafe(48)
        )

    def test_development_with_dev_default_accepted(self):
        archive_config.validate_prod_config(environment="development", jwt_secret=DEV_JWT_SECRET_DEFAULT)
        archive_config.validate_prod_config(environment="", jwt_secret=None)

    def test_enforce_startup_config_exits_cleanly_on_prod_dev_default(self):
        env = {"ENVIRONMENT": "production", "JWT_SECRET": DEV_JWT_SECRET_DEFAULT}
        with (
            unittest.mock.patch.dict("os.environ", env),
            self.assertRaises(SystemExit) as ctx,
        ):
            archive_config.enforce_startup_config()
        # Service-specific prefix, shared rule text (same convention as the
        # api-gateway's "api-gateway configuration error:" line).
        message = str(ctx.exception)
        self.assertTrue(
            message.startswith("archive-service configuration error:"),
            f"unexpected SystemExit message: {message!r}",
        )
        self.assertIn("development default", message)

    def test_enforce_startup_config_passes_in_development_with_dev_default(self):
        env = {"ENVIRONMENT": "development", "JWT_SECRET": DEV_JWT_SECRET_DEFAULT}
        with unittest.mock.patch.dict("os.environ", env):
            archive_config.enforce_startup_config()  # must not raise

    def test_main_boots_only_after_enforce_startup_config(self):
        """Wiring guard: main.py must fail fast BEFORE importing servicer."""
        main_path = os.path.join(_service, "main.py")
        with open(main_path, encoding="utf-8") as fh:
            source = fh.read()
        enforce_line = source.index("enforce_startup_config()")
        servicer_line = source.index("from servicer import ArchiveServicer")
        self.assertLess(
            enforce_line,
            servicer_line,
            "archive-service main.py must call enforce_startup_config() before "
            "importing servicer — the fail-fast would otherwise be too late",
        )


if __name__ == "__main__":
    unittest.main()
