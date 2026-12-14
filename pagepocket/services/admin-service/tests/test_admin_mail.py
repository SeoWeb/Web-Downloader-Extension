"""Admin mail inbox tests — ingest / list / detail / send over mail_db.emails.

Same conventions as test_admin_service.py: the SQL runs for real against
the in-memory SQLite engine (conftest ATTACHes mail_db and mirrors the
emails table contract), HTTP via TestClient, and the outbound SMTP
driver is the only thing mocked (mailer.set_mailer — the way auth's
test_mailer.py mocks smtplib at the module boundary).

Key contracts under test:
- ingest authenticates by X-Mail-Ingest-Token ALONE — the dashboard's
  X-Admin-Token must NOT open it (and vice versa for the mail routes);
- ingestion truncates to the storage caps and dedupes on provider
  message id (UNIQUE key backstop);
- listing is newest-first keyset pagination with an address filter and a
  filter-matching unread count;
- reading an inbound mail IS the read side effect (read_at stamped by
  UTC_TIMESTAMP());
- sending goes DIRECT to SMTP (no relay worker) and records the outcome
  ('sent' with a UUID provider_message_id / 'failed' + error + 502)
  either way;
- template CRUD + server-side preview render ({{placeholder}} engine:
  known vars replaced, unknown vars stay visible);
- send-template reuses the migration-link path EXACTLY (link issued iff
  the template mentions {{migration_link}} — pending token invalidated,
  30-day expiry), falls name back to the email local-part, stores the
  RENDERED text with the user/template attribution, and follows the
  plain-send outcome semantics (sent / failed + 502 / 503 unconfigured);
- the free-Pro-month gift link (pro-admin) rides the same path through
  {{pro_link}} — independent of the migration block (a template may carry
  both);
- the per-user history matches attributed rows plus legacy compose sends
  to the same address (user_id IS NULL), and sent_count counts every
  attributed email row — failed ones included.
"""

import json
import smtplib
import unittest
import unittest.mock
import uuid
from datetime import UTC, datetime

import mailer as _mailer_mod
import main as _main_mod
import queries as _queries_mod
from conftest import make_admin_engine, sql
from fastapi.testclient import TestClient

_TOKEN = "test-admin-token"
_INGEST_TOKEN = "test-ingest-token"
_SMTP_ENV = {
    "SMTP_HOST": "smtp.mx.cloudflare.net",
    "SMTP_PORT": "465",
    "SMTP_USER": "api_token",
    "SMTP_PASSWORD": "test-cf-token",
    "MAIL_FROM": "hello@pagepocket.app",
}

_LIST_KEYS = {"id", "direction", "counterparty", "subject", "preview", "read_at", "created_at"}
_FULL_KEYS = {
    "id", "direction", "from_addr", "to_addr", "subject", "text_body", "html_body",
    "attachments", "status", "error", "provider_message_id", "read_at", "created_at",
    "template_name",
}
_TEMPLATE_LIST_KEYS = {"id", "name", "subject_template", "variables", "sent_count", "updated_at"}
_TEMPLATE_FULL_KEYS = {
    "id", "name", "subject_template", "body_template", "variables",
    "sent_count", "created_at", "updated_at",
}
_USER_EMAIL_KEYS = {
    "id", "direction", "to_addr", "subject", "status", "template_name",
    "read_at", "created_at",
}


def _make_client(engine, **kwargs):
    """TestClient with the injected admin + ingest secrets; the send
    route's SMTP gate resolves from the environment unless
    ``smtp_host_value`` is injected (send tests)."""
    params = {
        "engine": engine,
        "expected_token": _TOKEN,
        "ingest_token": _INGEST_TOKEN,
    }
    params.update(kwargs)
    return TestClient(_main_mod.create_app(**params))


def _seed_email(engine, **overrides):
    """Insert one mail_db.emails row verbatim (deterministic listing data).

    Returns the row id. Explicit created_at (second precision, the MySQL
    DATETIME granularity) keeps pagination tests exact.
    """
    row = {
        "id": str(uuid.uuid4()),
        "direction": "in",
        "from_addr": "writer@example.com",
        "to_addr": "hello@pagepocket.app",
        "subject": "Hi",
        "text_body": "Body text",
        "html_body": None,
        "attachments": None,
        "status": "received",
        "error": None,
        "provider_message_id": None,
        "read_at": None,
        "created_at": "2026-12-10 12:00:00",
    }
    row.update(overrides)
    cols = ", ".join(row)
    binds = ", ".join(f":{k}" for k in row)
    sql(engine, f"INSERT INTO mail_db.emails ({cols}) VALUES ({binds})", row)
    return row["id"]


def _rows(engine):
    """Every stored emails row as plain dicts, oldest first."""
    with engine.connect() as conn:
        result = conn.execute(
            _queries_mod.text("SELECT * FROM mail_db.emails ORDER BY created_at ASC, id ASC")
        )
    return [dict(r._mapping) for r in result.all()]


# ---------------------------------------------------------------------------
# Template-send seeding helpers (users / templates / migration tokens).
# ---------------------------------------------------------------------------


def _seed_user(engine, **overrides):
    """Insert one auth_db.users row verbatim; returns the row dict."""
    row = {
        "id": str(uuid.uuid4()),
        "email": "ada@example.com",
        "password_hash": None,
        "google_sub": "google-sub-1",
        "created_via": "google",
        "name": "Ada Lovelace",
        "plan": "free",
        "is_verified": 1,
        "created_at": "2026-01-01 09:00:00",
        "last_login_at": None,
        "token_version": 1,
    }
    row.update(overrides)
    cols = ", ".join(row)
    binds = ", ".join(f":{k}" for k in row)
    sql(engine, f"INSERT INTO auth_db.users ({cols}) VALUES ({binds})", row)
    return row


def _seed_template(engine, **overrides):
    """Insert one mail_db.email_templates row verbatim; returns the row.

    Explicit created_at/updated_at (second precision) keep list-ordering
    tests exact — same trick as _seed_email."""
    row = {
        "id": str(uuid.uuid4()),
        "name": "Welcome mail",
        "subject_template": "Welcome, {{name}}!",
        "body_template": "Hi {{name}} <{{email}}>,\nYour link: {{migration_link}}",
        "created_at": "2026-12-10 08:00:00",
        "updated_at": "2026-12-10 08:00:00",
    }
    row.update(overrides)
    sql(
        engine,
        "INSERT INTO mail_db.email_templates (id, name, subject_template, body_template,"
        " created_at, updated_at) VALUES (:id, :name, :subject_template, :body_template,"
        " :created_at, :updated_at)",
        row,
    )
    return row


def _seed_token(engine, **overrides):
    """Insert one auth_db.migration_tokens row; returns the row dict."""
    row = {
        "id": str(uuid.uuid4()),
        "user_id": None,
        "token_hash": "a" * 64,
        "expires_at": "2099-01-01 00:00:00",  # pending: far future, unclaimed
        "used_at": None,
        "created_at": "2026-12-01 00:00:00",
    }
    row.update(overrides)
    cols = ", ".join(row)
    binds = ", ".join(f":{k}" for k in row)
    sql(engine, f"INSERT INTO auth_db.migration_tokens ({cols}) VALUES ({binds})", row)
    return row


def _token_rows(engine):
    """Every migration_tokens row as plain dicts, oldest first."""
    with engine.connect() as conn:
        result = conn.execute(
            _queries_mod.text(
                "SELECT * FROM auth_db.migration_tokens ORDER BY created_at ASC, id ASC"
            )
        )
    return [dict(r._mapping) for r in result.all()]


def _seed_pro_token(engine, **overrides):
    """Insert one auth_db.pro_grant_tokens row; returns the row dict.

    The migration-token seeder verbatim, on the gift-link table."""
    row = {
        "id": str(uuid.uuid4()),
        "user_id": None,
        "token_hash": "b" * 64,
        "expires_at": "2099-01-01 00:00:00",  # pending: far future, unclaimed
        "used_at": None,
        "created_at": "2026-12-01 00:00:00",
    }
    row.update(overrides)
    cols = ", ".join(row)
    binds = ", ".join(f":{k}" for k in row)
    sql(engine, f"INSERT INTO auth_db.pro_grant_tokens ({cols}) VALUES ({binds})", row)
    return row


def _pro_token_rows(engine):
    """Every pro_grant_tokens row as plain dicts, oldest first."""
    with engine.connect() as conn:
        result = conn.execute(
            _queries_mod.text(
                "SELECT * FROM auth_db.pro_grant_tokens ORDER BY created_at ASC, id ASC"
            )
        )
    return [dict(r._mapping) for r in result.all()]


def _utcnow_seconds() -> str:
    """Naive-UTC now at second precision (the DATETIME granularity) —
    lets tests tell 'expires_at = NOW' (invalidated) from a pending
    future token."""
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Ingest auth — the Cloudflare Email Worker's own token, in BOTH directions.
# ---------------------------------------------------------------------------


class TestMailIngestAuth(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        self.client = _make_client(self.engine)

    def _post(self, headers=None, body=None):
        return self.client.post(
            "/api/admin/mail/ingest",
            headers=headers or {},
            json=body
            or {"from": "a@example.com", "to": "hello@pagepocket.app", "text": "hey"},
        )

    def test_missing_ingest_token_is_unauthorized(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {"detail": "unauthorized"})
        self.assertEqual(_rows(self.engine), [])

    def test_wrong_ingest_token_is_unauthorized(self):
        resp = self._post(headers={"X-Mail-Ingest-Token": "nope"})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(_rows(self.engine), [])

    def test_admin_token_does_not_authorize_ingest(self):
        """The exemption is one-way: the dashboard secret must NOT open the
        worker's endpoint."""
        resp = self._post(headers={"X-Admin-Token": _TOKEN})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(_rows(self.engine), [])

    def test_ingest_token_alone_authorizes(self):
        """No X-Admin-Token — the ingest token is the ONLY credential."""
        resp = self._post(headers={"X-Mail-Ingest-Token": _INGEST_TOKEN})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "received")

    def test_empty_expected_ingest_token_fails_closed(self):
        """MAIL_INGEST_TOKEN unset ("" injected) -> even a matching header
        is rejected; an empty secret never authenticates anything."""
        client = _make_client(self.engine, ingest_token="")
        resp = client.post(
            "/api/admin/mail/ingest",
            headers={"X-Mail-Ingest-Token": ""},
            json={"from": "a@example.com", "to": "hello@pagepocket.app"},
        )
        self.assertEqual(resp.status_code, 401)


# ---------------------------------------------------------------------------
# Ingest — validation, truncation, dedupe, persistence.
# ---------------------------------------------------------------------------


class TestMailIngest(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        self.client = _make_client(self.engine)
        self.headers = {"X-Mail-Ingest-Token": _INGEST_TOKEN}

    def _ingest(self, body):
        return self.client.post("/api/admin/mail/ingest", headers=self.headers, json=body)

    def test_happy_path_persists_the_contract_row(self):
        resp = self._ingest(
            {
                "from": "Writer@Example.com",
                "to": "hello@pagepocket.app",
                "subject": "Question",
                "text": "Hello there",
                "html": "<p>Hello there</p>",
                "message_id": "<msg-1@example.com>",
                "attachments": [{"filename": "cv.pdf", "size": 12345, "content": "stripped"}],
            }
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "received")
        stored = _rows(self.engine)
        self.assertEqual(len(stored), 1)
        row = stored[0]
        self.assertEqual(row["id"], body["id"])
        self.assertEqual(row["direction"], "in")
        self.assertEqual(row["status"], "received")
        self.assertEqual(row["from_addr"], "Writer@Example.com")
        self.assertEqual(row["to_addr"], "hello@pagepocket.app")
        self.assertEqual(row["subject"], "Question")
        self.assertEqual(row["text_body"], "Hello there")
        self.assertEqual(row["html_body"], "<p>Hello there</p>")
        self.assertEqual(row["provider_message_id"], "<msg-1@example.com>")
        self.assertIsNone(row["read_at"])  # unread until the dashboard opens it
        self.assertIsNone(row["error"])
        self.assertIsNotNone(row["created_at"])
        # Attachments are [{filename, size}] metadata ONLY — extra keys are
        # stripped at the door.
        self.assertEqual(json.loads(row["attachments"]), [{"filename": "cv.pdf", "size": 12345}])

    def test_duplicate_message_id_answers_duplicate_without_a_second_row(self):
        first = self._ingest(
            {"from": "a@example.com", "to": "hello@pagepocket.app", "message_id": "<m@x>"}
        )
        second = self._ingest(
            {"from": "a@example.com", "to": "hello@pagepocket.app", "message_id": "<m@x>"}
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["status"], "received")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json(), {"status": "duplicate"})
        self.assertEqual(len(_rows(self.engine)), 1)

    def test_deliveries_without_message_id_are_never_deduped(self):
        for _ in range(2):
            resp = self._ingest({"from": "a@example.com", "to": "hello@pagepocket.app"})
            self.assertEqual(resp.json()["status"], "received")
        self.assertEqual(len(_rows(self.engine)), 2)

    def test_missing_from_is_400(self):
        resp = self._ingest({"to": "hello@pagepocket.app"})
        self.assertEqual(resp.status_code, 400)

    def test_missing_to_is_400(self):
        resp = self._ingest({"from": "a@example.com"})
        self.assertEqual(resp.status_code, 400)

    def test_malformed_addresses_are_400(self):
        for bad in ("not-an-email", "a@b", "a b@example.com", "@example.com", "a@"):
            resp = self._ingest({"from": bad, "to": "hello@pagepocket.app"})
            self.assertEqual(resp.status_code, 400, bad)
            resp = self._ingest({"from": "a@example.com", "to": bad})
            self.assertEqual(resp.status_code, 400, bad)
        self.assertEqual(_rows(self.engine), [])

    def test_over_long_addresses_are_400(self):
        huge = "x" * 320 + "@example.com"
        resp = self._ingest({"from": huge, "to": "hello@pagepocket.app"})
        self.assertEqual(resp.status_code, 400)
        resp = self._ingest({"from": "a@example.com", "to": huge})
        self.assertEqual(resp.status_code, 400)

    def test_contract_caps_are_truncated_not_rejected(self):
        resp = self._ingest(
            {
                "from": "a@example.com",
                "to": "hello@pagepocket.app",
                "subject": "s" * 1200,
                "text": "t" * 500_500,
                "html": "h" * 500_500,
                "attachments": [
                    {"filename": "f" * 300 + ".pdf", "size": i} for i in range(12)
                ],
            }
        )
        self.assertEqual(resp.status_code, 200)
        row = _rows(self.engine)[0]
        self.assertEqual(len(row["subject"]), 998)
        self.assertEqual(len(row["text_body"]), 500_000)
        self.assertEqual(len(row["html_body"]), 500_000)
        attachments = json.loads(row["attachments"])
        self.assertEqual(len(attachments), 10)
        self.assertTrue(all(len(a["filename"]) == 255 for a in attachments))

    def test_optional_fields_default_to_null(self):
        resp = self._ingest({"from": "a@example.com", "to": "hello@pagepocket.app"})
        self.assertEqual(resp.status_code, 200)
        row = _rows(self.engine)[0]
        self.assertIsNone(row["subject"])
        self.assertIsNone(row["text_body"])
        self.assertIsNone(row["html_body"])
        self.assertIsNone(row["attachments"])
        self.assertIsNone(row["provider_message_id"])


# ---------------------------------------------------------------------------
# List — newest-first, counterparty filter, unread count, keyset pagination.
# ---------------------------------------------------------------------------


class TestMailList(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        # Four deterministic rows, one per day, mixing directions/read state:
        #   out -> writer-a (sent),  in <- writer-b (read),
        #   in  <- writer-a (unread), in <- html-only sender (unread)
        self.out_id = _seed_email(
            self.engine,
            id="11111111-1111-1111-1111-000000000001",
            direction="out",
            from_addr="hello@pagepocket.app",
            to_addr="writer-a@example.com",
            status="sent",
            created_at="2026-12-12 10:00:00",
            text_body="Our reply",
        )
        self.in_b_id = _seed_email(
            self.engine,
            id="11111111-1111-1111-1111-000000000002",
            from_addr="writer-b@example.com",
            read_at="2026-12-11 11:00:00",
            created_at="2026-12-11 10:00:00",
            subject="Read one",
        )
        self.in_a_id = _seed_email(
            self.engine,
            id="11111111-1111-1111-1111-000000000003",
            from_addr="writer-a@example.com",
            created_at="2026-12-10 10:00:00",
            subject="Unread one",
        )
        self.in_html_id = _seed_email(
            self.engine,
            id="11111111-1111-1111-1111-000000000004",
            from_addr="html-only@example.com",
            text_body=None,
            html_body="<p>Hello   <b>world</b> &amp; friends</p>",
            created_at="2026-12-09 10:00:00",
            subject=None,
        )
        self.client = _make_client(self.engine)
        self.headers = {"X-Admin-Token": _TOKEN}

    def _get(self, **params):
        return self.client.get(
            "/api/admin/mail", headers=self.headers, params=params or None
        )

    def test_requires_admin_token(self):
        resp = self.client.get("/api/admin/mail")
        self.assertEqual(resp.status_code, 401)
        ingest = self.client.get(
            "/api/admin/mail", headers={"X-Mail-Ingest-Token": _INGEST_TOKEN}
        )
        self.assertEqual(ingest.status_code, 401)  # ingest token opens ONLY ingest

    def test_newest_first_order_and_row_shape(self):
        resp = self._get()
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(set(body.keys()), {"emails", "unread_count"})
        self.assertEqual(
            [e["id"] for e in body["emails"]],
            [self.out_id, self.in_b_id, self.in_a_id, self.in_html_id],
        )
        for entry in body["emails"]:
            self.assertEqual(set(entry.keys()), _LIST_KEYS)

    def test_counterparty_follows_direction(self):
        emails = {e["id"]: e for e in self._get().json()["emails"]}
        self.assertEqual(emails[self.out_id]["counterparty"], "writer-a@example.com")  # out: to
        self.assertEqual(emails[self.in_b_id]["counterparty"], "writer-b@example.com")  # in: from
        self.assertEqual(emails[self.in_a_id]["direction"], "in")

    def test_preview_prefers_text_strips_html(self):
        emails = {e["id"]: e for e in self._get().json()["emails"]}
        self.assertEqual(emails[self.out_id]["preview"], "Our reply")
        self.assertEqual(emails[self.in_html_id]["preview"], "Hello world & friends")

    def test_read_at_and_created_at_serialized_as_utc_z(self):
        emails = {e["id"]: e for e in self._get().json()["emails"]}
        self.assertEqual(emails[self.in_b_id]["read_at"], "2026-12-11T11:00:00Z")
        self.assertIsNone(emails[self.in_a_id]["read_at"])
        self.assertEqual(emails[self.in_html_id]["created_at"], "2026-12-09T10:00:00Z")

    def test_unread_count_inbound_only_and_filter_aware(self):
        # Unread = direction 'in' AND read_at IS NULL: writer-a + html-only.
        self.assertEqual(self._get().json()["unread_count"], 2)
        self.assertEqual(
            self._get(address="writer-a@example.com").json()["unread_count"], 1
        )

    def test_address_filter_matches_either_side_case_insensitively(self):
        resp = self._get(address="Writer-A@Example.com")
        self.assertEqual(
            [e["id"] for e in resp.json()["emails"]],
            [self.out_id, self.in_a_id],  # out row (to_addr) + in row (from_addr)
        )

    def test_pagination_via_before_cursor(self):
        page1 = self._get(limit=2).json()["emails"]
        self.assertEqual([e["id"] for e in page1], [self.out_id, self.in_b_id])
        page2 = self._get(limit=2, before=page1[-1]["created_at"]).json()["emails"]
        self.assertEqual([e["id"] for e in page2], [self.in_a_id, self.in_html_id])
        page3 = self._get(limit=2, before=page2[-1]["created_at"]).json()["emails"]
        self.assertEqual(page3, [])

    def test_pagination_tiebreak_with_before_id(self):
        """Rows sharing the cursor's second must not straddle pages: the
        before_id tiebreak keeps the walk exact."""
        tie_id = _seed_email(
            self.engine,
            id="00000000-1111-1111-1111-000000000000",
            from_addr="tie@example.com",
            created_at="2026-12-10 10:00:00",  # same second as in_a_id
        )
        # Newest-first sorts same-second ties by id DESC: in_a (1111…) is
        # listed BEFORE the 0000… row.
        self.assertEqual(self._get().json()["emails"][2]["id"], self.in_a_id)
        self.assertEqual(self._get().json()["emails"][3]["id"], tie_id)
        # Cursor = the last row of a page ending at in_a: the next page
        # carries the tied row with the SMALLER id, never in_a itself.
        page = self._get(
            before="2026-12-10 10:00:00", before_id=self.in_a_id
        ).json()["emails"]
        self.assertIn(tie_id, [e["id"] for e in page])
        self.assertNotIn(self.in_a_id, [e["id"] for e in page])

    def test_unread_count_ignores_the_pagination_cursor(self):
        filtered = self._get(limit=1).json()
        self.assertEqual(len(filtered["emails"]), 1)
        self.assertEqual(filtered["unread_count"], 2)  # NOT clamped to the page

    def test_limit_clamped_into_range(self):
        resp = self._get(limit=0)  # below the floor -> 1
        self.assertEqual(len(resp.json()["emails"]), 1)
        resp = self._get(limit=10_000)  # above the 200 cap -> everything here
        self.assertEqual(len(resp.json()["emails"]), 4)

    def test_invalid_before_is_400(self):
        resp = self._get(before="definitely-not-a-datetime")
        self.assertEqual(resp.status_code, 400)


# ---------------------------------------------------------------------------
# Detail — full row + the read side effect.
# ---------------------------------------------------------------------------


class TestMailDetail(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        self.in_id = _seed_email(
            self.engine,
            id="22222222-2222-2222-2222-000000000001",
            subject="Open me",
            attachments='[{"filename": "a.pdf", "size": 5}]',
            provider_message_id="<p@x>",
        )
        self.out_id = _seed_email(
            self.engine,
            id="22222222-2222-2222-2222-000000000002",
            direction="out",
            from_addr="hello@pagepocket.app",
            to_addr="writer@example.com",
            status="sent",
            provider_message_id="cf-msg-9",
        )
        self.client = _make_client(self.engine)

    def _get(self, email_id, headers=None):
        return self.client.get(
            f"/api/admin/mail/{email_id}", headers=headers or {"X-Admin-Token": _TOKEN}
        )

    def test_full_row_shape_and_values(self):
        resp = self._get(self.in_id)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(set(body.keys()), _FULL_KEYS)
        self.assertEqual(body["subject"], "Open me")
        self.assertEqual(body["attachments"], [{"filename": "a.pdf", "size": 5}])
        self.assertEqual(body["provider_message_id"], "<p@x>")
        self.assertEqual(body["status"], "received")

    def test_getting_inbound_mail_marks_it_read(self):
        first = self._get(self.in_id).json()
        # The response of the marking GET already carries the stamped value.
        self.assertIsNotNone(first["read_at"])
        # ...and it is stamped in the DB (UTC_TIMESTAMP(), the database clock).
        row = _rows(self.engine)[0]
        self.assertIsNotNone(row["read_at"])
        # Second GET sees the same read state — idempotent, never re-stamped.
        second = self._get(self.in_id).json()
        self.assertEqual(second["read_at"], first["read_at"])

    def test_outbound_mail_is_never_marked_read(self):
        resp = self._get(self.out_id).json()
        self.assertIsNone(resp["read_at"])
        row = next(r for r in _rows(self.engine) if r["id"] == self.out_id)
        self.assertIsNone(row["read_at"])

    def test_unknown_id_is_404(self):
        resp = self._get("33333333-3333-3333-3333-000000000003")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"detail": "not found"})

    def test_ingest_token_does_not_authorize_detail(self):
        resp = self._get(self.in_id, headers={"X-Mail-Ingest-Token": _INGEST_TOKEN})
        self.assertEqual(resp.status_code, 401)


# ---------------------------------------------------------------------------
# Send — validation, direct SMTP submission, outcome recording.
# ---------------------------------------------------------------------------


class TestMailSend(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        self.client = _make_client(self.engine)
        self.headers = {"X-Admin-Token": _TOKEN}
        self.body = {
            "to": "writer@example.com",
            "subject": "Re: Question",
            "text": "Here is the answer.",
        }
        # The SMTP driver is mocked process-wide (the route resolves it
        # via mailer.get_mailer at request time); each configured test
        # also patches the SMTP env the 503 gate reads.
        self.driver = unittest.mock.Mock(spec=_mailer_mod.Mailer)
        _mailer_mod.set_mailer(self.driver)
        self.addCleanup(_mailer_mod.set_mailer, None)

    def _post(self, body=None, smtp_env=None):
        env = dict(smtp_env if smtp_env is not None else _SMTP_ENV)
        with unittest.mock.patch.dict(_main_mod.os.environ, env):
            return self.client.post(
                "/api/admin/mail/send", headers=self.headers, json=body or self.body
            )

    def test_unset_smtp_host_is_503_and_writes_nothing(self):
        client = _make_client(self.engine, smtp_host_value="")
        with unittest.mock.patch.dict(_main_mod.os.environ, {}):
            resp = client.post("/api/admin/mail/send", headers=self.headers, json=self.body)
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json(), {"detail": "mail sending not configured"})
        self.driver.send.assert_not_called()
        self.assertEqual(_rows(self.engine), [])

    def test_unset_smtp_host_resolved_from_env_is_503(self):
        """Production resolution path: create_app without an injected host
        reads SMTP_HOST from the environment."""
        client = _make_client(self.engine)
        with unittest.mock.patch.dict(_main_mod.os.environ, {"SMTP_HOST": ""}):
            resp = client.post("/api/admin/mail/send", headers=self.headers, json=self.body)
        self.assertEqual(resp.status_code, 503)
        self.driver.send.assert_not_called()
        self.assertEqual(_rows(self.engine), [])

    def test_validation_errors_are_400(self):
        cases = [
            {"to": "not-an-email", "subject": "s", "text": "t"},
            {"to": "writer@example.com", "subject": "", "text": "t"},
            {"to": "writer@example.com", "subject": None, "text": "t"},
            {"to": "writer@example.com", "subject": "s"},
            {"to": "writer@example.com", "subject": "x" * 999, "text": "t"},
            {"to": "writer@example.com", "subject": "s", "text": "x" * 500_001},
            {"to": "writer@example.com", "subject": "s", "text": "t", "html": "x" * 500_001},
            {"subject": "s", "text": "t"},
        ]
        for bad in cases:
            resp = self._post(bad)
            self.assertEqual(resp.status_code, 400, bad)
        self.driver.send.assert_not_called()
        self.assertEqual(_rows(self.engine), [])

    def test_success_submits_smtp_and_stores_sent_row(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        # The mailer received the validated contract fields (html absent).
        self.driver.send.assert_called_once_with(
            "writer@example.com", "Re: Question", "Here is the answer.", html=None
        )
        body = resp.json()
        self.assertEqual(body["status"], "sent")
        row = _rows(self.engine)[0]
        self.assertEqual(row["id"], body["id"])  # response id is the ROW id
        self.assertEqual(row["direction"], "out")
        self.assertEqual(row["status"], "sent")
        # SMTP exposes no provider id — a fresh UUID stands in (and is not
        # the row id).
        parsed = uuid.UUID(row["provider_message_id"])
        self.assertEqual(row["provider_message_id"], str(parsed))
        self.assertNotEqual(row["provider_message_id"], row["id"])
        self.assertEqual(row["from_addr"], "hello@pagepocket.app")  # bare address
        self.assertEqual(row["to_addr"], "writer@example.com")
        self.assertIsNone(row["error"])
        self.assertIsNone(row["read_at"])

    def test_html_is_forwarded_to_the_mailer(self):
        body = dict(self.body, html="<p>Here is the answer.</p>")
        resp = self._post(body)
        self.assertEqual(resp.status_code, 200)
        self.driver.send.assert_called_once_with(
            "writer@example.com", "Re: Question", "Here is the answer.",
            html="<p>Here is the answer.</p>",
        )
        self.assertEqual(_rows(self.engine)[0]["html_body"], "<p>Here is the answer.</p>")

    def test_injected_mail_from_value_feeds_the_from_addr_column(self):
        client = _make_client(
            self.engine, mail_from_value="Support Desk <desk@pagepocket.app>"
        )
        with unittest.mock.patch.dict(_main_mod.os.environ, _SMTP_ENV):
            resp = client.post("/api/admin/mail/send", headers=self.headers, json=self.body)
        self.assertEqual(resp.status_code, 200)
        # The display-name header itself is the mailer's business (built by
        # SmtpMailer._from_header, asserted in test_mailer.py); the DB row
        # carries the configured From value verbatim.
        self.assertEqual(_rows(self.engine)[0]["from_addr"], "Support Desk <desk@pagepocket.app>")

    def test_smtp_failure_records_failed_row_and_answers_502(self):
        self.driver.send.side_effect = smtplib.SMTPRecipientsRefused(
            {"writer@example.com": (450, "4.2.1 mailbox unavailable")}
        )
        resp = self._post()
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json(), {"detail": "send failed"})
        row = _rows(self.engine)[0]
        self.assertEqual(row["direction"], "out")
        self.assertEqual(row["status"], "failed")
        self.assertIn("SMTPRecipientsRefused", row["error"])
        self.assertIn("mailbox unavailable", row["error"])
        self.assertIsNone(row["provider_message_id"])

    def test_smtp_timeout_records_failed_row_and_answers_502(self):
        self.driver.send.side_effect = TimeoutError("timed out")
        resp = self._post()
        self.assertEqual(resp.status_code, 502)
        row = _rows(self.engine)[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("TimeoutError: timed out", row["error"])
        self.assertIsNone(row["provider_message_id"])

    def test_send_requires_admin_token_and_never_sends(self):
        resp = self.client.post("/api/admin/mail/send", json=self.body)
        ingest = self.client.post(
            "/api/admin/mail/send", headers={"X-Mail-Ingest-Token": _INGEST_TOKEN}, json=self.body
        )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(ingest.status_code, 401)  # ingest token opens ONLY ingest
        self.driver.send.assert_not_called()
        self.assertEqual(_rows(self.engine), [])


# ---------------------------------------------------------------------------
# Template CRUD — validation 400s, shapes, 404s, delete semantics.
# ---------------------------------------------------------------------------


class TestMailTemplatesCrud(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        self.client = _make_client(self.engine)
        self.headers = {"X-Admin-Token": _TOKEN}
        self.body = {
            "name": "Welcome mail",
            "subject_template": "Welcome, {{name}}!",
            "body_template": "Hi {{name}} <{{email}}> — enjoy PagePocket.",
        }

    def _post(self, body=None):
        return self.client.post(
            "/api/admin/mail/templates", headers=self.headers, json=body or self.body
        )

    def _put(self, template_id, body):
        return self.client.put(
            f"/api/admin/mail/templates/{template_id}", headers=self.headers, json=body
        )

    def _delete(self, template_id):
        return self.client.delete(
            f"/api/admin/mail/templates/{template_id}", headers=self.headers
        )

    def test_create_returns_full_row_and_persists(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        row = resp.json()
        self.assertEqual(set(row.keys()), _TEMPLATE_FULL_KEYS)
        self.assertEqual(row["name"], "Welcome mail")
        self.assertEqual(row["subject_template"], "Welcome, {{name}}!")
        self.assertEqual(row["body_template"], "Hi {{name}} <{{email}}> — enjoy PagePocket.")
        self.assertEqual(row["variables"], ["email", "name"])  # sorted distinct, subject+body
        self.assertEqual(row["sent_count"], 0)
        self.assertTrue(row["created_at"].endswith("Z"))
        self.assertEqual(row["created_at"], row["updated_at"])
        with self.engine.connect() as conn:
            stored = [
                dict(r._mapping)
                for r in conn.execute(
                    _queries_mod.text("SELECT * FROM mail_db.email_templates")
                ).all()
            ]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["id"], row["id"])
        self.assertEqual(stored[0]["name"], row["name"])

    def test_create_validation_errors_are_400_without_storing(self):
        cases = [
            {"subject_template": "s", "body_template": "b"},  # name missing
            {"name": "", "subject_template": "s", "body_template": "b"},
            {"name": "x" * 256, "subject_template": "s", "body_template": "b"},
            {"name": "n", "body_template": "b"},  # subject missing
            {"name": "n", "subject_template": "", "body_template": "b"},
            {"name": "n", "subject_template": "s" * 999, "body_template": "b"},
            {"name": "n", "subject_template": "s"},  # body missing
            {"name": "n", "subject_template": "s", "body_template": ""},
            {"name": "n", "subject_template": "s", "body_template": "b" * 500_001},
        ]
        for bad in cases:
            resp = self._post(bad)
            self.assertEqual(resp.status_code, 400, bad)
        self.assertEqual(resp.json()["detail"], "invalid body")  # last case's detail
        self.assertEqual(self._post({"name": "n", "subject_template": "s"}).json()["detail"], "invalid body")
        self.assertEqual(
            self._post({"name": "", "subject_template": "s", "body_template": "b"}).json()["detail"],
            "invalid name",
        )
        with self.engine.connect() as conn:
            count = conn.execute(_queries_mod.text("SELECT COUNT(*) FROM mail_db.email_templates")).scalar()
        self.assertEqual(count, 0)

    def test_list_returns_summary_shape_newest_first(self):
        first = _seed_template(self.engine, name="Old", updated_at="2026-12-10 08:00:00")
        second = _seed_template(self.engine, name="New", updated_at="2026-12-11 08:00:00")
        resp = self.client.get("/api/admin/mail/templates", headers=self.headers)
        self.assertEqual(resp.status_code, 200)
        templates = resp.json()["templates"]
        self.assertEqual([t["id"] for t in templates], [second["id"], first["id"]])
        for entry in templates:
            self.assertEqual(set(entry.keys()), _TEMPLATE_LIST_KEYS)
        self.assertEqual(templates[0]["variables"], ["email", "migration_link", "name"])

    def test_get_by_id_returns_full_row_unknown_is_404(self):
        seeded = _seed_template(self.engine)
        resp = self.client.get(
            f"/api/admin/mail/templates/{seeded['id']}", headers=self.headers
        )
        self.assertEqual(resp.status_code, 200)
        row = resp.json()
        self.assertEqual(set(row.keys()), _TEMPLATE_FULL_KEYS)
        self.assertEqual(row["id"], seeded["id"])
        self.assertEqual(row["variables"], ["email", "migration_link", "name"])
        missing = self.client.get(
            f"/api/admin/mail/templates/{uuid.uuid4()}", headers=self.headers
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json(), {"detail": "not found"})

    def test_update_replaces_fields_and_bumps_updated_at(self):
        seeded = _seed_template(
            self.engine, updated_at="2026-12-10 08:00:00"
        )
        resp = self._put(
            seeded["id"],
            {
                "name": "Renamed",
                "subject_template": "Hello {{ Name }}",  # case/whitespace-insensitive placeholder
                "body_template": "Fresh body, {{name}}.",
            },
        )
        self.assertEqual(resp.status_code, 200)
        row = resp.json()
        self.assertEqual(row["name"], "Renamed")
        self.assertEqual(row["variables"], ["name"])  # {{ Name }} == {{name}}
        self.assertNotEqual(row["updated_at"], "2026-12-10T08:00:00Z")  # stamped NOW
        self.assertEqual(row["created_at"], "2026-12-10T08:00:00Z")  # untouched
        refetched = self.client.get(
            f"/api/admin/mail/templates/{seeded['id']}", headers=self.headers
        ).json()
        self.assertEqual(refetched["body_template"], "Fresh body, {{name}}.")

    def test_update_validation_errors_are_400(self):
        seeded = _seed_template(self.engine)
        for field in ("name", "subject_template", "body_template"):
            resp = self._put(seeded["id"], dict(self.body, **{field: ""}))
            self.assertEqual(resp.status_code, 400, field)

    def test_update_unknown_id_is_404(self):
        resp = self._put(str(uuid.uuid4()), self.body)
        self.assertEqual(resp.status_code, 404)

    def test_delete_removes_only_the_definition(self):
        """Sent-history rows keep their denormalized template_name (the
        documented delete contract) — only the definition row goes."""
        user = _seed_user(self.engine)
        seeded = _seed_template(self.engine, name="Doomed")
        _seed_email(
            self.engine,
            direction="out",
            from_addr="hello@pagepocket.app",
            to_addr=user["email"],
            status="sent",
            subject="Sent earlier",
            user_id=user["id"],
            template_id=seeded["id"],
            template_name=seeded["name"],
            created_at="2026-12-12 10:00:00",
        )
        resp = self._delete(seeded["id"])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "deleted"})
        self.assertEqual(
            self.client.get(
                f"/api/admin/mail/templates/{seeded['id']}", headers=self.headers
            ).status_code,
            404,
        )
        history = self.client.get(
            f"/api/admin/users/{user['id']}/emails", headers=self.headers
        ).json()["emails"]
        self.assertEqual(history[0]["template_name"], "Doomed")  # history kept
        self.assertEqual(history[0]["subject"], "Sent earlier")

    def test_delete_unknown_id_is_404(self):
        resp = self._delete(str(uuid.uuid4()))
        self.assertEqual(resp.status_code, 404)

    def test_template_routes_require_admin_token(self):
        seeded = _seed_template(self.engine)
        for method, path in (
            ("get", "/api/admin/mail/templates"),
            ("post", "/api/admin/mail/templates"),
            ("post", "/api/admin/mail/templates/preview"),
            ("get", f"/api/admin/mail/templates/{seeded['id']}"),
            ("put", f"/api/admin/mail/templates/{seeded['id']}"),
            ("delete", f"/api/admin/mail/templates/{seeded['id']}"),
        ):
            kwargs = {"headers": {}}
            if method in ("post", "put"):
                kwargs["json"] = {}
            bare = getattr(self.client, method)(path, **kwargs)
            kwargs = {"headers": {"X-Mail-Ingest-Token": _INGEST_TOKEN}}
            if method in ("post", "put"):
                kwargs["json"] = {}
            ingest = getattr(self.client, method)(path, **kwargs)
            self.assertEqual(bare.status_code, 401, path)
            self.assertEqual(ingest.status_code, 401, path)  # ingest token opens ONLY ingest
        self.assertEqual(self.client.get(
            "/api/admin/mail/templates", headers=self.headers
        ).status_code, 200)  # the admin token DOES open them


# ---------------------------------------------------------------------------
# Preview — server-side render of a stored template.
# ---------------------------------------------------------------------------


class TestMailTemplatePreview(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        self.client = _make_client(self.engine)
        self.headers = {"X-Admin-Token": _TOKEN}
        self.template = _seed_template(
            self.engine,
            subject_template="Welcome, {{ name }}!",
            body_template="Hi {{name}} <{{email}}>. oops: {{nope}}",
        )

    def _post(self, template_id=None, context=None):
        return self.client.post(
            "/api/admin/mail/templates/preview",
            headers=self.headers,
            json={"template_id": template_id or self.template["id"], "context": context},
        )

    def test_renders_known_vars_and_keeps_unknown_visible(self):
        resp = self._post(context={"name": "Ada", "email": "ada@example.com"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["subject"], "Welcome, Ada!")
        self.assertEqual(
            resp.json()["body"],
            "Hi Ada <ada@example.com>. oops: {{nope}}",  # missing var STAYS
        )

    def test_missing_context_leaves_everything_untouched(self):
        resp = self._post(context={})
        self.assertEqual(resp.json()["subject"], "Welcome, {{ name }}!")
        self.assertEqual(resp.json()["body"], "Hi {{name}} <{{email}}>. oops: {{nope}}")

    def test_unknown_template_is_404(self):
        resp = self._post(template_id=str(uuid.uuid4()))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"detail": "template not found"})

    def test_preview_writes_no_rows(self):
        self._post(context={"name": "x"})
        self.assertEqual(_rows(self.engine), [])


# ---------------------------------------------------------------------------
# Send-template — migration-link reuse, context build, SMTP outcomes.
# ---------------------------------------------------------------------------


class TestSendTemplate(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        self.client = _make_client(self.engine)
        self.headers = {"X-Admin-Token": _TOKEN}
        self.driver = unittest.mock.Mock(spec=_mailer_mod.Mailer)
        _mailer_mod.set_mailer(self.driver)
        self.addCleanup(_mailer_mod.set_mailer, None)
        self.user = _seed_user(self.engine)
        self.template = _seed_template(self.engine)

    def _post(self, user_id=None, template_id=None, smtp_env=None):
        env = dict(smtp_env if smtp_env is not None else _SMTP_ENV)
        with unittest.mock.patch.dict(_main_mod.os.environ, env):
            return self.client.post(
                f"/api/admin/users/{user_id or self.user['id']}/send-template",
                headers=self.headers,
                json={"template_id": template_id or self.template["id"]},
            )

    def test_unknown_user_is_404_before_anything_else(self):
        _seed_token(self.engine, user_id=self.user["id"])  # pending token
        resp = self._post(user_id=str(uuid.uuid4()))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"detail": "user not found"})
        self.driver.send.assert_not_called()
        self.assertEqual(len(_token_rows(self.engine)), 1)  # untouched

    def test_unknown_template_is_404(self):
        resp = self._post(template_id=str(uuid.uuid4()))
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"detail": "template not found"})
        self.driver.send.assert_not_called()

    def test_link_placeholder_generates_link_and_invalidates_pending(self):
        pending = _seed_token(self.engine, user_id=self.user["id"])
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "sent")
        self.assertTrue(body["migration_link"].startswith("https://app.pagepocket.app/migrate?token="))
        self.assertTrue(body["migration_expires_at"].endswith("Z"))
        # The pending token was invalidated (expires NOW), NOT marked used;
        # exactly one fresh token row was inserted (30-day window).
        tokens = _token_rows(self.engine)
        self.assertEqual(len(tokens), 2)
        self.assertEqual(tokens[0]["id"], pending["id"])
        self.assertLessEqual(tokens[0]["expires_at"], _utcnow_seconds())  # expired NOW
        self.assertIsNone(tokens[0]["used_at"])  # expiry kills it, redemption untouched
        fresh = tokens[1]
        self.assertNotEqual(fresh["id"], pending["id"])
        self.assertEqual(fresh["user_id"], self.user["id"])
        self.assertEqual(len(fresh["token_hash"]), 64)
        self.assertIsNone(fresh["used_at"])
        self.assertGreater(fresh["expires_at"], _utcnow_seconds())

    def test_row_carries_attribution_and_rendered_text(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        row = _rows(self.engine)[0]
        self.assertEqual(row["id"], resp.json()["id"])
        self.assertEqual(row["direction"], "out")
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["user_id"], self.user["id"])
        self.assertEqual(row["template_id"], self.template["id"])
        self.assertEqual(row["template_name"], "Welcome mail")  # denormalized
        self.assertEqual(row["to_addr"], self.user["email"])
        self.assertEqual(row["from_addr"], "hello@pagepocket.app")
        self.assertNotIn("{{", row["subject"] or "")  # fully rendered
        self.assertNotIn("{{", row["text_body"])
        self.assertIn("https://app.pagepocket.app/migrate?token=", row["text_body"])
        self.assertIn("Ada Lovelace", row["subject"])
        self.assertIn("ada@example.com", row["text_body"])

    def test_mailer_receives_rendered_text_without_html(self):
        resp = self._post()
        self.assertEqual(resp.status_code, 200)
        row = _rows(self.engine)[0]
        self.driver.send.assert_called_once_with(
            self.user["email"], row["subject"], row["text_body"]
        )

    def test_without_link_placeholder_no_link_is_issued(self):
        """No {{migration_link}} in the template -> no token touched, both
        migration placeholders (if any) pass through untouched."""
        template = _seed_template(
            self.engine,
            subject_template="Hello {{name}}",
            body_template="Hi {{name}}, valid until {{migration_expires_at}}.",
            name="No-link",
        )
        pending = _seed_token(self.engine, user_id=self.user["id"])
        resp = self._post(template_id=template["id"])
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIsNone(body["migration_link"])
        self.assertIsNone(body["migration_expires_at"])
        # Only the untouched pending token remains — no link was issued.
        tokens = _token_rows(self.engine)
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0]["id"], pending["id"])
        self.assertGreater(tokens[0]["expires_at"], _utcnow_seconds())  # still pending
        row = _rows(self.engine)[0]
        self.assertEqual(row["text_body"], "Hi Ada Lovelace, valid until {{migration_expires_at}}.")

    def test_name_falls_back_to_email_local_part(self):
        nameless = _seed_user(self.engine, email="grace@example.com", name="")
        template = _seed_template(self.engine, body_template="Hi {{name}}, link: {{migration_link}}")
        resp = self._post(user_id=nameless["id"], template_id=template["id"])
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Hi grace, ", _rows(self.engine)[0]["text_body"])

    def test_smtp_failure_records_failed_row_and_answers_502(self):
        self.driver.send.side_effect = smtplib.SMTPRecipientsRefused(
            {self.user["email"]: (450, "4.2.1 mailbox unavailable")}
        )
        resp = self._post()
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json(), {"detail": "send failed"})
        row = _rows(self.engine)[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("SMTPRecipientsRefused", row["error"])
        self.assertEqual(row["user_id"], self.user["id"])  # attribution on failures too
        self.assertEqual(row["template_id"], self.template["id"])
        self.assertEqual(row["template_name"], "Welcome mail")
        self.assertIn("Ada Lovelace", row["subject"])  # RENDERED text, not the template
        self.assertIsNone(row["provider_message_id"])

    def test_unset_smtp_host_is_503_and_writes_nothing(self):
        client = _make_client(self.engine, smtp_host_value="")
        with unittest.mock.patch.dict(_main_mod.os.environ, {}):
            resp = client.post(
                f"/api/admin/users/{self.user['id']}/send-template",
                headers=self.headers,
                json={"template_id": self.template["id"]},
            )
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json(), {"detail": "mail sending not configured"})
        self.driver.send.assert_not_called()
        self.assertEqual(_rows(self.engine), [])
        self.assertEqual(_token_rows(self.engine), [])  # a 503 burns NO link

    def test_send_requires_admin_token_and_never_sends(self):
        resp = self.client.post(
            f"/api/admin/users/{self.user['id']}/send-template",
            json={"template_id": self.template["id"]},
        )
        ingest = self.client.post(
            f"/api/admin/users/{self.user['id']}/send-template",
            headers={"X-Mail-Ingest-Token": _INGEST_TOKEN},
            json={"template_id": self.template["id"]},
        )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(ingest.status_code, 401)
        self.driver.send.assert_not_called()
        self.assertEqual(_rows(self.engine), [])


# ---------------------------------------------------------------------------
# Send-template: the free-Pro-month gift link (pro-admin) — the {{pro_link}}
# mirror of the migration-link reuse, independent of it.
# ---------------------------------------------------------------------------


class TestProGrantTemplate(unittest.TestCase):
    """{{pro_link}} in a template mints a one-time gift link on send through
    the SAME path as the migration link (pending token invalidated first,
    30-day expiry), independent of any {{migration_link}} in the same text."""

    def setUp(self):
        self.engine = make_admin_engine()
        self.client = _make_client(self.engine)
        self.headers = {"X-Admin-Token": _TOKEN}
        self.driver = unittest.mock.Mock(spec=_mailer_mod.Mailer)
        _mailer_mod.set_mailer(self.driver)
        self.addCleanup(_mailer_mod.set_mailer, None)
        self.user = _seed_user(self.engine)

    def _post(self, template, smtp_env=None):
        env = dict(smtp_env if smtp_env is not None else _SMTP_ENV)
        with unittest.mock.patch.dict(_main_mod.os.environ, env):
            return self.client.post(
                f"/api/admin/users/{self.user['id']}/send-template",
                headers=self.headers,
                json={"template_id": template["id"]},
            )

    def _pro_template(self):
        return _seed_template(
            self.engine,
            name="Free Pro month gift",
            subject_template="A free month of PagePocket Pro for you",
            body_template=(
                "Hi {{name}},\n\nYour free month of PagePocket Pro is ready — activate it "
                "with your personal link:\n\n{{pro_link}}\n\nValid until {{pro_expires_at}}."
            ),
        )

    def test_pro_link_placeholder_generates_token_and_invalidates_pending(self):
        pending = _seed_pro_token(self.engine, user_id=self.user["id"])
        template = self._pro_template()
        resp = self._post(template)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "sent")
        self.assertTrue(body["pro_link"].startswith("https://app.pagepocket.app/pro?token="))
        self.assertTrue(body["pro_expires_at"].endswith("Z"))
        # No migration link — the response echoes null for both fields.
        self.assertIsNone(body["migration_link"])
        self.assertIsNone(body["migration_expires_at"])
        # The pending gift token was invalidated (expires NOW), NOT marked
        # used; exactly one fresh row was inserted (30-day window).
        tokens = _pro_token_rows(self.engine)
        self.assertEqual(len(tokens), 2)
        self.assertEqual(tokens[0]["id"], pending["id"])
        self.assertLessEqual(tokens[0]["expires_at"], _utcnow_seconds())  # expired NOW
        self.assertIsNone(tokens[0]["used_at"])  # expiry kills it, redemption untouched
        fresh = tokens[1]
        self.assertNotEqual(fresh["id"], pending["id"])
        self.assertEqual(fresh["user_id"], self.user["id"])
        self.assertEqual(len(fresh["token_hash"]), 64)
        self.assertIsNone(fresh["used_at"])
        self.assertGreater(fresh["expires_at"], _utcnow_seconds())
        # migration_tokens untouched: no migration placeholder, no writes.
        self.assertEqual(_token_rows(self.engine), [])
        # The mail went out with the RENDERED link + expiry.
        self.driver.send.assert_called_once()
        rendered = self.driver.send.call_args.args[2]
        self.assertIn(body["pro_link"], rendered)
        self.assertIn(body["pro_expires_at"], rendered)
        self.assertNotIn("{{", rendered)

    def test_both_placeholders_issue_both_links_independently(self):
        """A template carrying BOTH link kinds invalidates + inserts in BOTH
        token tables and echoes all four response fields."""
        pending_migration = _seed_token(self.engine, user_id=self.user["id"])
        pending_pro = _seed_pro_token(self.engine, user_id=self.user["id"])
        template = _seed_template(
            self.engine,
            name="Both links",
            subject_template="Two things for {{name}}",
            body_template="Migration: {{migration_link}} ({{migration_expires_at}})\n"
            "Pro gift: {{pro_link}} ({{pro_expires_at}})",
        )
        resp = self._post(template)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["migration_link"].startswith("https://app.pagepocket.app/migrate?token="))
        self.assertTrue(body["pro_link"].startswith("https://app.pagepocket.app/pro?token="))
        self.assertTrue(body["migration_expires_at"].endswith("Z"))
        self.assertTrue(body["pro_expires_at"].endswith("Z"))
        self.assertNotEqual(body["migration_link"], body["pro_link"])
        # Both prior tokens invalidated, both fresh ones live.
        migration_tokens = _token_rows(self.engine)
        self.assertEqual(len(migration_tokens), 2)
        self.assertEqual(migration_tokens[0]["id"], pending_migration["id"])
        self.assertLessEqual(migration_tokens[0]["expires_at"], _utcnow_seconds())
        self.assertGreater(migration_tokens[1]["expires_at"], _utcnow_seconds())
        pro_tokens = _pro_token_rows(self.engine)
        self.assertEqual(len(pro_tokens), 2)
        self.assertEqual(pro_tokens[0]["id"], pending_pro["id"])
        self.assertLessEqual(pro_tokens[0]["expires_at"], _utcnow_seconds())
        self.assertIsNone(pro_tokens[0]["used_at"])
        self.assertGreater(pro_tokens[1]["expires_at"], _utcnow_seconds())

    def test_without_pro_placeholder_no_pro_link_is_issued(self):
        """No {{pro_link}} in the template -> gift tokens untouched, both pro
        placeholders (if any) pass through untouched, null in the echo."""
        template = _seed_template(
            self.engine,
            subject_template="Hello {{name}}",
            body_template="Hi {{name}}, your gift expires {{pro_expires_at}}.",
            name="No-pro-link",
        )
        pending = _seed_pro_token(self.engine, user_id=self.user["id"])
        resp = self._post(template)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIsNone(body["pro_link"])
        self.assertIsNone(body["pro_expires_at"])
        self.assertIsNone(body["migration_link"])
        # Only the untouched pending token remains — no link was issued.
        tokens = _pro_token_rows(self.engine)
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0]["id"], pending["id"])
        self.assertGreater(tokens[0]["expires_at"], _utcnow_seconds())  # still pending
        # {{pro_expires_at}} was NOT in the send context — stays visible.
        row = _rows(self.engine)[0]
        self.assertEqual(row["text_body"], "Hi Ada Lovelace, your gift expires {{pro_expires_at}}.")

    def test_pro_url_base_env_override(self):
        """PRO_URL_BASE replaces the default gift-link prefix (slash-normalized)."""
        template = self._pro_template()
        env = dict(_SMTP_ENV, PRO_URL_BASE="https://admin.pagepocket.app///")
        resp = self._post(template, smtp_env=env)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["pro_link"].startswith("https://admin.pagepocket.app/pro?token="))

    def test_unset_smtp_host_is_503_and_burns_no_gift_link(self):
        """The 503 fires BEFORE issuance for BOTH link kinds — a pending
        gift token survives a 503 (same invariant as migration tokens)."""
        client = _make_client(self.engine, smtp_host_value="")
        pending = _seed_pro_token(self.engine, user_id=self.user["id"])
        template = self._pro_template()
        with unittest.mock.patch.dict(_main_mod.os.environ, {}):
            resp = client.post(
                f"/api/admin/users/{self.user['id']}/send-template",
                headers=self.headers,
                json={"template_id": template["id"]},
            )
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json(), {"detail": "mail sending not configured"})
        self.driver.send.assert_not_called()
        self.assertEqual(_rows(self.engine), [])
        tokens = _pro_token_rows(self.engine)
        self.assertEqual(len(tokens), 1)
        self.assertEqual(tokens[0]["id"], pending["id"])
        self.assertGreater(tokens[0]["expires_at"], _utcnow_seconds())  # untouched


# ---------------------------------------------------------------------------
# Per-user mail history — attribution match + legacy to_addr catch.
# ---------------------------------------------------------------------------


class TestUserEmails(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        self.client = _make_client(self.engine)
        self.headers = {"X-Admin-Token": _TOKEN}
        self.user = _seed_user(self.engine, email="ada@example.com")
        self.other = _seed_user(self.engine, email="bob@example.com", name="Bob")
        # Attributed template send to the user (newest).
        self.tpl_mail_id = _seed_email(
            self.engine,
            id="44444444-4444-4444-4444-000000000001",
            direction="out",
            from_addr="hello@pagepocket.app",
            to_addr="ada@example.com",
            status="sent",
            subject="Welcome, Ada Lovelace!",
            template_name="Welcome mail",
            user_id=self.user["id"],
            template_id=str(uuid.uuid4()),
            created_at="2026-12-12 10:00:00",
        )
        # Attributed row for ANOTHER user (never in Ada's history).
        _seed_email(
            self.engine,
            id="44444444-4444-4444-4444-000000000002",
            direction="out",
            from_addr="hello@pagepocket.app",
            to_addr="bob@example.com",
            status="sent",
            template_name="Welcome mail",
            user_id=self.other["id"],
            created_at="2026-12-12 09:00:00",
        )
        # Legacy manual compose to Ada's address, user_id NULL — matched
        # via the to_addr catch (case-insensitively, MySQL-collation parity).
        self.legacy_mail_id = _seed_email(
            self.engine,
            id="44444444-4444-4444-4444-000000000003",
            direction="out",
            from_addr="hello@pagepocket.app",
            to_addr="Ada@Example.com",
            status="sent",
            subject="Re: Question",
            created_at="2026-12-11 10:00:00",
        )
        # Legacy compose to a DIFFERENT address — not Ada's.
        _seed_email(
            self.engine,
            id="44444444-4444-4444-4444-000000000004",
            direction="out",
            from_addr="hello@pagepocket.app",
            to_addr="stranger@example.com",
            status="sent",
            created_at="2026-12-10 10:00:00",
        )
        # Inbound mail FROM Ada — to_addr is the inbox, not her address:
        # the contract matches legacy rows on to_addr ONLY, so this is out.
        _seed_email(
            self.engine,
            id="44444444-4444-4444-4444-000000000005",
            from_addr="ada@example.com",
            to_addr="hello@pagepocket.app",
            status="received",
            created_at="2026-12-09 10:00:00",
        )

    def test_history_shape_and_newest_first_order(self):
        resp = self.client.get(
            f"/api/admin/users/{self.user['id']}/emails", headers=self.headers
        )
        self.assertEqual(resp.status_code, 200)
        emails = resp.json()["emails"]
        self.assertEqual([e["id"] for e in emails], [self.tpl_mail_id, self.legacy_mail_id])
        for entry in emails:
            self.assertEqual(set(entry.keys()), _USER_EMAIL_KEYS)
        self.assertEqual(emails[0]["template_name"], "Welcome mail")
        self.assertIsNone(emails[0]["read_at"])  # outbound carries no unread state
        self.assertEqual(emails[0]["direction"], "out")
        self.assertEqual(emails[1]["subject"], "Re: Question")

    def test_unknown_user_is_404(self):
        resp = self.client.get(
            f"/api/admin/users/{uuid.uuid4()}/emails", headers=self.headers
        )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"detail": "not found"})

    def test_route_requires_admin_token(self):
        resp = self.client.get(f"/api/admin/users/{self.user['id']}/emails")
        self.assertEqual(resp.status_code, 401)


# ---------------------------------------------------------------------------
# sent_count — counts every attributed email row (failed included).
# ---------------------------------------------------------------------------


class TestSentCount(unittest.TestCase):
    def setUp(self):
        self.engine = make_admin_engine()
        self.client = _make_client(self.engine)
        self.headers = {"X-Admin-Token": _TOKEN}
        self.user = _seed_user(self.engine)
        self.driver = unittest.mock.Mock(spec=_mailer_mod.Mailer)
        _mailer_mod.set_mailer(self.driver)
        self.addCleanup(_mailer_mod.set_mailer, None)

    def _create(self):
        return self.client.post(
            "/api/admin/mail/templates",
            headers=self.headers,
            json={"name": "T", "subject_template": "s", "body_template": "b {{name}}"},
        ).json()

    def _send(self, template_id, fail=False):
        if fail:
            self.driver.send.side_effect = smtplib.SMTPException("nope")
        with unittest.mock.patch.dict(_main_mod.os.environ, _SMTP_ENV):
            return self.client.post(
                f"/api/admin/users/{self.user['id']}/send-template",
                headers=self.headers,
                json={"template_id": template_id},
            )

    def _counts(self):
        listing = {
            t["id"]: t["sent_count"]
            for t in self.client.get("/api/admin/mail/templates", headers=self.headers).json()[
                "templates"
            ]
        }
        return listing

    def test_sent_and_failed_sends_both_count(self):
        first = self._create()
        second = self._create()
        self.assertEqual(self._send(first["id"]).status_code, 200)
        self.assertEqual(self._send(second["id"], fail=True).status_code, 502)
        counts = self._counts()
        self.assertEqual(counts[first["id"]], 1)  # sent row counted
        self.assertEqual(counts[second["id"]], 1)  # FAILED row counted too (contract: COUNT rows)
        detail = self.client.get(
            f"/api/admin/mail/templates/{second['id']}", headers=self.headers
        ).json()
        self.assertEqual(detail["sent_count"], 1)


if __name__ == "__main__":
    unittest.main()
