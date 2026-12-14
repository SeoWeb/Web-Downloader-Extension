"""Admin mail inbox tests — ingest / list / detail / send over mail_db.emails.

Same conventions as test_admin_service.py: the SQL runs for real against
the in-memory SQLite engine (conftest ATTACHes mail_db and mirrors the
emails table contract), HTTP via TestClient, and the outbound send-worker
call is the only thing mocked (httpx.post, the way test_google_auth.py
mocks the servicer's httpx calls).

Key contracts under test:
- ingest authenticates by X-Mail-Ingest-Token ALONE — the dashboard's
  X-Admin-Token must NOT open it (and vice versa for the mail routes);
- ingestion truncates to the storage caps and dedupes on provider
  message id (UNIQUE key backstop);
- listing is newest-first keyset pagination with an address filter and a
  filter-matching unread count;
- reading an inbound mail IS the read side effect (read_at stamped by
  UTC_TIMESTAMP());
- sending relays through CF_MAIL_SENDER_URL and records the outcome
  ('sent' / 'failed' + error) either way.
"""

import json
import unittest
import unittest.mock
import uuid

import httpx
import main as _main_mod
import queries as _queries_mod
from conftest import make_admin_engine, sql
from fastapi.testclient import TestClient

_TOKEN = "test-admin-token"
_INGEST_TOKEN = "test-ingest-token"
_SENDER_TOKEN = "test-sender-token"
_SENDER_URL = "https://send-worker.example.com/send"

_LIST_KEYS = {"id", "direction", "counterparty", "subject", "preview", "read_at", "created_at"}
_FULL_KEYS = {
    "id", "direction", "from_addr", "to_addr", "subject", "text_body", "html_body",
    "attachments", "status", "error", "provider_message_id", "read_at", "created_at",
}


def _make_client(engine, **kwargs):
    """TestClient with the injected admin + ingest secrets; mail-sending
    config comes from kwargs (send tests) or the defaults below."""
    params = {
        "engine": engine,
        "expected_token": _TOKEN,
        "ingest_token": _INGEST_TOKEN,
        "mail_sender_url": _SENDER_URL,
        "mail_sender_token": _SENDER_TOKEN,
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
# Send — validation, worker relay, outcome recording.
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

    def _mock_response(self, status_code=200, payload=None, text="{}"):
        response = unittest.mock.Mock()
        response.status_code = status_code
        response.text = text
        if payload is None:
            response.json.side_effect = ValueError("no json")
        else:
            response.json.return_value = payload
        return response

    def test_unset_sender_url_is_503_and_writes_nothing(self):
        client = _make_client(self.engine, mail_sender_url="")
        resp = client.post("/api/admin/mail/send", headers=self.headers, json=self.body)
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json(), {"detail": "mail sending not configured"})
        self.assertEqual(_rows(self.engine), [])

    def test_unset_sender_url_resolved_from_env_is_503(self):
        """Production resolution path: create_app without an injected URL
        reads CF_MAIL_SENDER_URL from the environment."""
        with unittest.mock.patch.dict(_main_mod.os.environ, {"CF_MAIL_SENDER_URL": ""}):
            client = _make_client(self.engine, mail_sender_url=None, mail_sender_token=None)
            resp = client.post(
                "/api/admin/mail/send", headers=self.headers, json=self.body
            )
        self.assertEqual(resp.status_code, 503)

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
            resp = self.client.post("/api/admin/mail/send", headers=self.headers, json=bad)
            self.assertEqual(resp.status_code, 400, bad)
        self.assertEqual(_rows(self.engine), [])

    def test_success_posts_contract_payload_and_stores_sent_row(self):
        with unittest.mock.patch.object(
            _main_mod.httpx, "post", return_value=self._mock_response(200, {"id": "cf-msg-1"})
        ) as post:
            resp = self.client.post(
                "/api/admin/mail/send", headers=self.headers, json=self.body
            )
        self.assertEqual(resp.status_code, 200)
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args[0], _SENDER_URL)
        self.assertEqual(
            kwargs["json"],
            {
                "from": "PagePocket <hello@pagepocket.app>",  # display-name header
                "to": "writer@example.com",
                "subject": "Re: Question",
                "text": "Here is the answer.",
            },
        )
        self.assertEqual(kwargs["timeout"], 15.0)
        self.assertEqual(kwargs["headers"]["X-Mail-Sender-Token"], _SENDER_TOKEN)
        body = resp.json()
        self.assertEqual(body["status"], "sent")
        row = _rows(self.engine)[0]
        self.assertEqual(row["id"], body["id"])  # response id is the ROW id
        self.assertEqual(row["direction"], "out")
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["provider_message_id"], "cf-msg-1")
        self.assertEqual(row["from_addr"], "hello@pagepocket.app")  # bare address
        self.assertEqual(row["to_addr"], "writer@example.com")
        self.assertIsNone(row["error"])
        self.assertIsNone(row["read_at"])

    def test_html_is_forwarded_when_present(self):
        body = dict(self.body, html="<p>Here is the answer.</p>")
        with unittest.mock.patch.object(
            _main_mod.httpx, "post", return_value=self._mock_response(200, {"id": "cf-2"})
        ) as post:
            self.client.post("/api/admin/mail/send", headers=self.headers, json=body)
        self.assertEqual(post.call_args.kwargs["json"]["html"], "<p>Here is the answer.</p>")

    def test_mail_from_env_overrides_the_full_header_verbatim(self):
        client = _make_client(
            self.engine, mail_from_value="Support Desk <desk@pagepocket.app>"
        )
        with unittest.mock.patch.object(
            _main_mod.httpx, "post", return_value=self._mock_response(200, {"id": "cf-3"})
        ) as post:
            resp = client.post("/api/admin/mail/send", headers=self.headers, json=self.body)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            post.call_args.kwargs["json"]["from"], "Support Desk <desk@pagepocket.app>"
        )
        row = _rows(self.engine)[0]
        self.assertEqual(row["from_addr"], "Support Desk <desk@pagepocket.app>")

    def test_worker_500_records_failed_row_and_answers_502(self):
        with unittest.mock.patch.object(
            _main_mod.httpx, "post", return_value=self._mock_response(500, {}, text="boom")
        ):
            resp = self.client.post(
                "/api/admin/mail/send", headers=self.headers, json=self.body
            )
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(resp.json(), {"detail": "send failed"})
        row = _rows(self.engine)[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("send-worker 500", row["error"])
        self.assertIn("boom", row["error"])
        self.assertIsNone(row["provider_message_id"])

    def test_worker_timeout_records_failed_row_and_answers_502(self):
        with unittest.mock.patch.object(
            _main_mod.httpx, "post", side_effect=httpx.ConnectError("connection refused")
        ):
            resp = self.client.post(
                "/api/admin/mail/send", headers=self.headers, json=self.body
            )
        self.assertEqual(resp.status_code, 502)
        row = _rows(self.engine)[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("send-worker unreachable", row["error"])
        self.assertIn("connection refused", row["error"])

    def test_worker_2xx_without_json_body_still_counts_as_sent(self):
        with unittest.mock.patch.object(
            _main_mod.httpx, "post", return_value=self._mock_response(204)
        ):
            resp = self.client.post(
                "/api/admin/mail/send", headers=self.headers, json=self.body
            )
        self.assertEqual(resp.status_code, 200)
        row = _rows(self.engine)[0]
        self.assertEqual(row["status"], "sent")
        self.assertIsNone(row["provider_message_id"])

    def test_send_requires_admin_token_and_never_calls_the_worker(self):
        with unittest.mock.patch.object(_main_mod.httpx, "post") as post:
            resp = self.client.post("/api/admin/mail/send", json=self.body)
            ingest = self.client.post(
                "/api/admin/mail/send", headers={"X-Mail-Ingest-Token": _INGEST_TOKEN}, json=self.body
            )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(ingest.status_code, 401)  # ingest token opens ONLY ingest
        post.assert_not_called()
        self.assertEqual(_rows(self.engine), [])


if __name__ == "__main__":
    unittest.main()
