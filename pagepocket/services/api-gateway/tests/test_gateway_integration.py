"""API Gateway integration tests — requires the full docker-compose stack running.

Tests hit http://localhost:8090 (api-gateway) and exercise every route
end-to-end through the gateway → gRPC services → MySQL pipeline.

Set PAGEPOCKET_GATEWAY_URL to override the base URL (default: http://localhost:8090).
Skips automatically if the gateway is unreachable.

google-only-auth: password register/login are hard-cut (403/401) server-wide,
so this suite cannot create a session through the API anymore. Run it via
`make test-integration`: the harness seeds a google-shaped user and mints a
real session inside the auth-service container (tests/it_seed_user.py) and
exports it as PAGEPOCKET_IT_ACCESS_TOKEN / PAGEPOCKET_IT_REFRESH_TOKEN —
the same token pair GoogleAuth would issue. The refused register/login
contract is asserted here instead (regression test).
"""

import os
import time
import unittest

import httpx

BASE_URL = os.environ.get("PAGEPOCKET_GATEWAY_URL", "http://localhost:8090")

# google-only-auth hard-cut contracts — byte-for-byte the gateway's
# REGISTER_DISABLED_MESSAGE / the auth-service's _LOGIN_DISABLED_DETAIL
# (routers/auth.py + services/auth-service/servicer.py).
REGISTER_DISABLED_DETAIL = "registration is disabled; use Google sign-in"
LOGIN_DISABLED_DETAIL = "password sign-in has been disabled; use Google"

_gateway_available = False
try:
    r = httpx.get(f"{BASE_URL}/api/v1/health", timeout=3)
    _gateway_available = r.status_code == 200
except Exception:
    pass

# Unique-ish email to avoid collisions across runs
_TS = int(time.time())
_TEST_EMAIL = os.environ.get("PAGEPOCKET_IT_EMAIL") or f"inttest_{_TS}@test.com"
_TEST_PASSWORD = "testpassword123"
_TEST_NAME = "Integration Test"


def _error_detail(r: httpx.Response) -> str | None:
    """The human-facing detail from the gateway's error envelope
    ({"detail": {"detail": ..., "api_version": ...}})."""
    detail = r.json().get("detail") if r.content else None
    return detail.get("detail") if isinstance(detail, dict) else None


@unittest.skipUnless(_gateway_available, f"Gateway not reachable at {BASE_URL}")
class TestGatewayIntegration(unittest.TestCase):
    """Integration tests hitting each gateway route against the live stack."""

    @classmethod
    def setUpClass(cls):
        cls.client = httpx.Client(base_url=BASE_URL, timeout=10)
        cls.access_token = None
        cls.refresh_token = None

        # google-only-auth regression: password signup must be refused with
        # the exact honest detail (gateway-side guard; the servicer's
        # PERMISSION_DENIED backstop maps to the same 403+detail).
        r = cls.client.post("/api/v1/auth/register", json={
            "email": _TEST_EMAIL,
            "password": _TEST_PASSWORD,
            "name": _TEST_NAME,
        })
        assert r.status_code == 403, f"Register must be refused 403, got {r.status_code}: {r.text}"
        assert _error_detail(r) == REGISTER_DISABLED_DETAIL, r.text

        # ...and password sign-in with the same honest 401 (servicer's
        # UNAUTHENTICATED guard via handle_grpc_error). No session exists
        # after this — by design; the harness provides one (see below).
        r = cls.client.post("/api/v1/auth/login", json={
            "email": _TEST_EMAIL,
            "password": _TEST_PASSWORD,
        })
        assert r.status_code == 401, f"Login must be refused 401, got {r.status_code}: {r.text}"
        assert _error_detail(r) == LOGIN_DISABLED_DETAIL, r.text

        # Harness-minted session (google-only-auth): seeded user + real
        # jwt_utils pair — see module docstring / make test-integration.
        cls.access_token = os.environ.get("PAGEPOCKET_IT_ACCESS_TOKEN", "")
        cls.refresh_token = os.environ.get("PAGEPOCKET_IT_REFRESH_TOKEN", "")
        assert cls.access_token, (
            "Gateway is reachable but PAGEPOCKET_IT_ACCESS_TOKEN is unset — "
            "run via `make test-integration` (register/login cannot mint a "
            "session under the google-only hard cut)"
        )

    @classmethod
    def tearDownClass(cls):
        cls.client.close()

    def _headers(self):
        return {"Authorization": f"Bearer {self.access_token}"}

    # -- Health --

    def test_health_no_auth(self):
        r = self.client.get("/api/v1/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

    # -- Auth routes --

    def test_login(self):
        # google-only-auth: password sign-in is hard-cut server-wide — the
        # route must refuse 401 with the exact honest detail (no tokens).
        r = self.client.post("/api/v1/auth/login", json={
            "email": _TEST_EMAIL,
            "password": _TEST_PASSWORD,
        })
        self.assertEqual(r.status_code, 401)
        self.assertEqual(_error_detail(r), LOGIN_DISABLED_DETAIL)

    def test_login_wrong_password(self):
        # Same refusal as any other login under the hard cut (the guard
        # fires before any credential check).
        r = self.client.post("/api/v1/auth/login", json={
            "email": _TEST_EMAIL,
            "password": "wrongpassword",
        })
        self.assertEqual(r.status_code, 401)
        self.assertEqual(_error_detail(r), LOGIN_DISABLED_DETAIL)

    def test_refresh(self):
        # The seeded session's rotating refresh token (harness-minted —
        # login can no longer issue one) must still refresh normally.
        r = self.client.post("/api/v1/auth/refresh", json={
            "refresh_token": self.__class__.refresh_token,
        })
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.__class__.access_token = data["access_token"]
        self.__class__.refresh_token = data["refresh_token"]

    def test_unauthorized_without_token(self):
        r = self.client.get("/api/v1/archive/pages")
        self.assertEqual(r.status_code, 401)

    # -- Archive routes --

    def test_list_pages(self):
        r = self.client.get("/api/v1/archive/pages", headers=self._headers())
        self.assertIn(r.status_code, (200, 402))
        if r.status_code == 200:
            data = r.json()
            self.assertIn("pages", data)
            self.assertIn("total", data)

    def test_delete_nonexistent_page(self):
        # Delete returns 200 regardless — success reflects whether a row was actually removed
        r = self.client.delete("/api/v1/archive/pages/nonexistent-id", headers=self._headers())
        self.assertEqual(r.status_code, 200)

    def test_view_nonexistent_page(self):
        r = self.client.get("/api/v1/archive/pages/nonexistent-id/view", headers=self._headers())
        self.assertEqual(r.status_code, 404)

    # -- Library routes --

    def test_create_and_list_collections(self):
        r = self.client.post("/api/v1/library/collections", json={
            "name": "Integration Test Collection",
        }, headers=self._headers())
        self.assertEqual(r.status_code, 200)
        coll = r.json()
        self.assertTrue(coll["id"])
        self.assertEqual(coll["name"], "Integration Test Collection")

        # List
        r = self.client.get("/api/v1/library/collections", headers=self._headers())
        self.assertEqual(r.status_code, 200)
        colls = r.json()["collections"]
        self.assertTrue(any(c["id"] == coll["id"] for c in colls))

        # Get
        r = self.client.get(f"/api/v1/library/collections/{coll['id']}", headers=self._headers())
        self.assertEqual(r.status_code, 200)

        # Update
        r = self.client.patch(f"/api/v1/library/collections/{coll['id']}", json={
            "name": "Updated Name",
        }, headers=self._headers())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["name"], "Updated Name")

        # Delete
        r = self.client.delete(f"/api/v1/library/collections/{coll['id']}", headers=self._headers())
        self.assertEqual(r.status_code, 200)

    # -- Search route --

    def test_search_empty_query(self):
        r = self.client.get("/api/v1/search?q=", headers=self._headers())
        self.assertEqual(r.status_code, 400)

    # -- Share route --

    def test_share_public_nonexistent_token(self):
        r = self.client.get("/api/v1/share/public/nonexistent-token")
        self.assertEqual(r.status_code, 404)

    def test_share_file_proxy_nonexistent_token(self):
        """Share file proxy returns 404 for invalid tokens."""
        r = self.client.get("/api/v1/share/public/nonexistent-token/f/index.html")
        self.assertEqual(r.status_code, 404)

    def test_share_file_proxy_nonexistent_file(self):
        """Share file proxy returns 404 for valid token but missing file."""
        # First create a page to share
        import io
        html_file = ("index.html", io.BytesIO(b"<html><body>Share Test</body></html>"), "text/html")
        r = self.client.post(
            "/api/v1/archive/pages/ingest",
            headers=self._headers(),
            data={"url": "https://example.com/share-test"},
            files=[("html_content", html_file)],
        )
        if r.status_code != 200:
            return  # Skip if ingest fails (quota etc.)
        page_id = r.json()["page_id"]

        # Create share link
        r = self.client.post(
            "/api/v1/share",
            json={"page_id": page_id, "is_public": True},
            headers=self._headers(),
        )
        self.assertEqual(r.status_code, 200)
        token = r.json()["token"]

        # Request a file that doesn't exist
        r = self.client.get(f"/api/v1/share/public/{token}/f/nonexistent-asset.png")
        self.assertEqual(r.status_code, 404)

    def test_share_requires_auth(self):
        r = self.client.post("/api/v1/share", json={"page_id": "fake"})
        self.assertEqual(r.status_code, 401)

    # -- Ingest route --

    def test_ingest_page_with_assets(self):
        import io

        html_file = ("index.html", io.BytesIO(b"<html><head><title>Test Page</title></head><body>Hello</body></html>"), "text/html")
        css_file = ("style.css", io.BytesIO(b"body { color: red; }"), "text/css")

        r = self.client.post(
            "/api/v1/archive/pages/ingest",
            headers=self._headers(),
            data={
                "url": "https://example.com/test",
                "title": "Test Page",
                "extension_job_id": "int-test-123",
            },
            files=[
                ("html_content", html_file),
                ("assets", css_file),
            ],
        )
        self.assertIn(r.status_code, (200, 402))
        if r.status_code == 200:
            data = r.json()
            self.assertTrue(data["success"])
            self.assertTrue(data["page_id"])
            self.assertEqual(data["api_version"], "v1")

    def test_ingest_page_without_assets(self):
        import io

        html_file = ("index.html", io.BytesIO(b"<html><body>Minimal</body></html>"), "text/html")

        r = self.client.post(
            "/api/v1/archive/pages/ingest",
            headers=self._headers(),
            data={"url": "https://example.com/minimal"},
            files=[("html_content", html_file)],
        )
        self.assertIn(r.status_code, (200, 402))
        if r.status_code == 200:
            data = r.json()
            self.assertTrue(data["success"])
            self.assertTrue(data["page_id"])
            self.assertEqual(data["api_version"], "v1")

    def test_ingest_page_requires_auth(self):
        import io

        html_file = ("index.html", io.BytesIO(b"<html></html>"), "text/html")
        r = self.client.post(
            "/api/v1/archive/pages/ingest",
            data={"url": "https://example.com"},
            files=[("html_content", html_file)],
        )
        self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main()
