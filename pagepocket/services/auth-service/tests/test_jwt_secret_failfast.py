"""Shared JWT_SECRET production fail-fast (deploy-pipeline-hardening 3.3/D7).

The canonical rule lives in shared/jwt_utils.py (validate_jwt_secret + the
import-time net) so EVERY consumer — api-gateway, auth-service,
archive-service — refuses to boot ENVIRONMENT=production with the secret unset
or still the well-known development default; previously only the api-gateway
checked. Spec scenarios covered ("Production Secrets Have No Committed
Defaults" + the three required unit cases):

(i)  production + dev default  -> ConfigError (and SystemExit via enforce);
(ii) production + a real random secret -> configures fine;
(iii) development + dev default -> fine.

Plus the import-time net: importing jwt_utils itself under an unsafe prod env
must die loudly, so a consumer that skips its config step still fails fast.
This suite is jwt_utils' unit-test home (see test_auth.py's docstring), so the
shared-module tests live here; the archive-/api-gateway wrappers get their own
suite-local tests (archive-service/tests/test_config.py,
api-gateway/tests/test_config_hygiene.py).
"""

import os
import subprocess
import sys
import unittest
import unittest.mock

# ---------------------------------------------------------------------------
# Path setup — same pattern as test_auth.py: put shared/ (and this service's
# dir for its config module) on sys.path before importing them.
# ---------------------------------------------------------------------------
_shared = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared"))
_service = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))

sys.path.insert(0, _shared)
sys.path.insert(0, os.path.join(_shared, "proto_generated"))
sys.path.insert(0, _service)

# jwt_utils reads JWT_SECRET at import time (unchanged contract); dev-process
# env for THIS process, so the import-time net passes and the module global
# binds like in every other suite.
os.environ.setdefault("JWT_SECRET", "test-secret-key")
os.environ.pop("ENVIRONMENT", None)

import config as auth_config  # this service's config module (lazy jwt_utils)
import jwt_utils
from jwt_utils import DEV_JWT_SECRET_DEFAULT, ConfigError, validate_jwt_secret


def _subprocess_import(env_overrides: dict[str, str]) -> subprocess.CompletedProcess:
    """Run `import jwt_utils` in a fresh interpreter with a controlled env.

    The only honest way to test the import-time net: this process has already
    imported (and cached) jwt_utils under the dev env above.
    """
    env = {k: v for k, v in os.environ.items() if k not in ("ENVIRONMENT", "JWT_SECRET")}
    env["PYTHONPATH"] = _shared + os.pathsep + os.path.join(_shared, "proto_generated")
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", "import jwt_utils; print('import-ok')"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


class TestValidateJwtSecret(unittest.TestCase):
    """The canonical shared rule (exact semantics of the old gateway check)."""

    def test_production_with_dev_default_refused(self):
        with self.assertRaises(ConfigError) as ctx:
            validate_jwt_secret(environment="production", jwt_secret=DEV_JWT_SECRET_DEFAULT)
        self.assertIn("development default", str(ctx.exception))

    def test_production_with_dev_default_surrounded_by_whitespace_refused(self):
        with self.assertRaises(ConfigError):
            validate_jwt_secret(environment="production", jwt_secret=f"  {DEV_JWT_SECRET_DEFAULT} ")

    def test_production_with_missing_or_blank_secret_refused(self):
        for bad in (None, "", "   "):
            with self.assertRaises(ConfigError) as ctx:
                validate_jwt_secret(environment="production", jwt_secret=bad)
            self.assertIn("must be set", str(ctx.exception))

    def test_production_with_real_random_secret_accepted(self):
        import secrets

        validate_jwt_secret(environment="production", jwt_secret=secrets.token_urlsafe(48))

    def test_development_with_dev_default_accepted(self):
        validate_jwt_secret(environment="development", jwt_secret=DEV_JWT_SECRET_DEFAULT)
        validate_jwt_secret(environment="", jwt_secret=DEV_JWT_SECRET_DEFAULT)
        validate_jwt_secret(environment=None, jwt_secret=None)

    def test_environment_matching_is_case_and_space_tolerant(self):
        validate_jwt_secret(environment=" PRODUCTION ", jwt_secret="real-secret")
        with self.assertRaises(ConfigError):
            validate_jwt_secret(environment="Production", jwt_secret=DEV_JWT_SECRET_DEFAULT)

    def test_error_type_is_shared_config_error(self):
        with self.assertRaises(jwt_utils.ConfigError):
            validate_jwt_secret(environment="production", jwt_secret=DEV_JWT_SECRET_DEFAULT)


class TestImportTimeFailFast(unittest.TestCase):
    """D7/3.2 net: importing jwt_utils under an unsafe prod env dies loudly.

    Covers a consumer that never calls its config module — the import itself
    is the last line of defense before tokens get signed/verified with a
    public constant (or a bare KeyError leaks instead of a clear error).
    """

    def test_import_fails_in_production_with_dev_default(self):
        proc = _subprocess_import({"ENVIRONMENT": "production", "JWT_SECRET": DEV_JWT_SECRET_DEFAULT})
        self.assertNotEqual(proc.returncode, 0, "jwt_utils must not import on prod + dev default")
        self.assertIn("ConfigError", proc.stderr)
        self.assertIn("development default", proc.stderr)

    def test_import_fails_in_production_with_missing_secret(self):
        proc = _subprocess_import({"ENVIRONMENT": "production"})  # no JWT_SECRET at all
        self.assertNotEqual(proc.returncode, 0, "jwt_utils must not import on prod + missing secret")
        self.assertIn("ConfigError", proc.stderr)
        self.assertIn("must be set", proc.stderr)

    def test_import_succeeds_in_production_with_real_secret(self):
        proc = _subprocess_import({"ENVIRONMENT": "production", "JWT_SECRET": "a-real-long-random-secret"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("import-ok", proc.stdout)

    def test_import_succeeds_in_development_with_dev_default(self):
        proc = _subprocess_import({"ENVIRONMENT": "development", "JWT_SECRET": DEV_JWT_SECRET_DEFAULT})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("import-ok", proc.stdout)

    def test_import_in_development_with_secret_unset_keeps_keyerror_contract(self):
        # Pre-existing behavior, deliberately unchanged: outside compose (no
        # JWT_SECRET at all) the module global still raises a bare KeyError.
        # Only the PRODUCTION case was upgraded to a clear ConfigError.
        proc = _subprocess_import({})  # ENVIRONMENT and JWT_SECRET both unset
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("KeyError", proc.stderr)
        self.assertNotIn("ConfigError", proc.stderr)


class TestAuthServiceDelegatesToSharedCheck(unittest.TestCase):
    """auth-service must fail fast on the same rule (it SIGNS tokens)."""

    def test_validate_prod_config_refuses_dev_default_in_production(self):
        with self.assertRaises(auth_config.ConfigError):
            auth_config.validate_prod_config(
                environment="production",
                jwt_secret=DEV_JWT_SECRET_DEFAULT,
                google_client_id="gid",
                google_client_secret="gsecret",
            )

    def test_validate_prod_config_refuses_missing_secret_in_production(self):
        with self.assertRaises(auth_config.ConfigError):
            auth_config.validate_prod_config(
                environment="production",
                jwt_secret=None,
                google_client_id="gid",
                google_client_secret="gsecret",
            )

    def test_validate_prod_config_accepts_real_secret_and_google_credentials(self):
        auth_config.validate_prod_config(
            environment="production",
            jwt_secret="a-real-long-random-secret",
            google_client_id="gid",
            google_client_secret="gsecret",
        )

    def test_validate_prod_config_development_still_accepts_dev_default(self):
        auth_config.validate_prod_config(
            environment="development",
            jwt_secret=DEV_JWT_SECRET_DEFAULT,
            google_client_id=None,
            google_client_secret=None,
        )

    def test_enforce_startup_config_exits_cleanly_on_prod_dev_default(self):
        env = {"ENVIRONMENT": "production", "JWT_SECRET": DEV_JWT_SECRET_DEFAULT}
        with (
            unittest.mock.patch.dict("os.environ", env),
            self.assertRaises(SystemExit) as ctx,
        ):
            auth_config.enforce_startup_config()
        # The gateway's wording is "api-gateway configuration error:" — the
        # auth-service keeps ITS prefix; only the rule text is shared.
        message = str(ctx.exception)
        self.assertTrue(
            message.startswith("auth-service configuration error:"),
            f"unexpected SystemExit message: {message!r}",
        )
        self.assertIn("development default", message)

    def test_enforce_startup_config_exits_cleanly_on_prod_missing_secret(self):
        env = {"ENVIRONMENT": "production", "JWT_SECRET": ""}
        with (
            unittest.mock.patch.dict("os.environ", env),
            self.assertRaises(SystemExit) as ctx,
        ):
            auth_config.enforce_startup_config()
        self.assertIn("auth-service configuration error:", str(ctx.exception))

    def test_enforce_startup_config_passes_in_development_with_dev_default(self):
        env = {"ENVIRONMENT": "development", "JWT_SECRET": DEV_JWT_SECRET_DEFAULT}
        with unittest.mock.patch.dict("os.environ", env):
            auth_config.enforce_startup_config()  # must not raise


if __name__ == "__main__":
    unittest.main()
