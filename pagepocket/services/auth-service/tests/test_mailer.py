"""Mailer (shared/mailer.py) + notification throttle tests."""

import os
import sys
import unittest
import unittest.mock

_shared = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "shared"))
sys.path.insert(0, _shared)
os.environ.setdefault("JWT_SECRET", "test-secret-key")

import mailer


def _servicer_module():
    """This suite's servicer (registered by test_auth under an alias)."""
    return sys.modules.get("_ppsvc_auth-service_servicer") or sys.modules["servicer"]


class TestMasking(unittest.TestCase):
    def test_mask_email_hides_local_and_domain(self):
        self.assertEqual(mailer.mask_email("alice@example.com"), "a***@e***.com")
        self.assertEqual(mailer.mask_email("x@localhost"), "x***@l***")
        self.assertEqual(mailer.mask_email("garbage"), "***")
        self.assertEqual(mailer.mask_email(None), "***")

    def test_fingerprint_is_stable_and_case_insensitive(self):
        self.assertEqual(
            mailer.email_fingerprint("Alice@Example.com "), mailer.email_fingerprint("alice@example.com")
        )
        self.assertNotIn("alice", mailer.email_fingerprint("alice@example.com"))


class TestMailerSelection(unittest.TestCase):
    def setUp(self):
        mailer.set_mailer(None)
        mailer.LogMailer._announced = False

    def tearDown(self):
        mailer.set_mailer(None)

    def test_unconfigured_uses_log_driver_without_leaking_pii(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SMTP_HOST", None)
            chosen = mailer.mailer_from_env()
        self.assertIsInstance(chosen, mailer.LogMailer)
        mailer.set_mailer(chosen)
        with self.assertLogs(mailer.logger, level="INFO") as captured:
            sent = mailer.send_best_effort(
                "victim@example.com", "Subject", "SECRET-LINK https://x/reset?token=abc123"
            )
        self.assertFalse(sent)
        joined = "\n".join(captured.output)
        self.assertNotIn("victim@example.com", joined)
        self.assertNotIn("abc123", joined)
        self.assertNotIn("SECRET-LINK", joined)
        self.assertIn("v***@e***.com", joined)

    def test_unconfigured_notice_logged_once(self):
        mailer.set_mailer(mailer.LogMailer())
        with self.assertLogs(mailer.logger, level="INFO") as captured:
            mailer.send_best_effort("a@b.co", "s", "b")
            mailer.send_best_effort("a@b.co", "s", "b")
        notices = [line for line in captured.output if "outbound email is disabled" in line]
        self.assertEqual(len(notices), 1)

    def test_smtp_host_selects_smtp_driver(self):
        env = {
            "SMTP_HOST": "smtp.example.test",
            "SMTP_PORT": "2525",
            "SMTP_USER": "u",
            "SMTP_PASSWORD": "p",
            "MAIL_FROM": "noreply@example.test",
        }
        with unittest.mock.patch.dict(os.environ, env):
            chosen = mailer.mailer_from_env()
        self.assertIsInstance(chosen, mailer.SmtpMailer)
        self.assertEqual((chosen.host, chosen.port, chosen.user), ("smtp.example.test", 2525, "u"))

    def test_smtp_without_from_address_falls_back_to_log(self):
        with unittest.mock.patch.dict(os.environ, {"SMTP_HOST": "h"}):
            os.environ.pop("MAIL_FROM", None)
            os.environ.pop("SMTP_USER", None)
            self.assertIsInstance(mailer.mailer_from_env(), mailer.LogMailer)


class TestSmtpDriver(unittest.TestCase):
    def _driver(self):
        return mailer.SmtpMailer("smtp.example.test", 587, "u", "p", "noreply@example.test")

    def test_send_uses_starttls_login_and_message(self):
        with unittest.mock.patch.object(mailer.smtplib, "SMTP") as smtp:
            client = smtp.return_value
            self.assertTrue(self._driver().send("to@example.com", "Hi", "Body"))
        client.starttls.assert_called_once()
        client.login.assert_called_once_with("u", "p")
        msg = client.send_message.call_args.args[0]
        self.assertEqual(msg["To"], "to@example.com")
        self.assertEqual(msg["Subject"], "Hi")

    def test_send_uses_smtp_ssl_on_port_465_without_starttls(self):
        """465 = implicit TLS (Cloudflare Email Service): SMTP_SSL, no STARTTLS."""
        driver = mailer.SmtpMailer(
            "smtp.mx.cloudflare.net", 465, "api_token", "cf-token", "noreply@example.test"
        )
        with (
            unittest.mock.patch.object(mailer.smtplib, "SMTP_SSL") as smtp_ssl,
            unittest.mock.patch.object(mailer.smtplib, "SMTP") as smtp_plain,
        ):
            client = smtp_ssl.return_value
            self.assertTrue(driver.send("to@example.com", "Hi", "Body"))
        smtp_plain.assert_not_called()  # no fallback onto the 587-style client
        smtp_ssl.assert_called_once_with("smtp.mx.cloudflare.net", 465, timeout=5.0)
        client.starttls.assert_not_called()
        client.login.assert_called_once_with("api_token", "cf-token")
        msg = client.send_message.call_args.args[0]
        self.assertEqual(msg["To"], "to@example.com")
        self.assertEqual(msg["Subject"], "Hi")

    def test_send_skips_starttls_when_disabled_on_587(self):
        driver = mailer.SmtpMailer(
            "smtp.example.test", 587, "u", "p", "noreply@example.test", starttls=False
        )
        with unittest.mock.patch.object(mailer.smtplib, "SMTP") as smtp:
            client = smtp.return_value
            self.assertTrue(driver.send("to@example.com", "Hi", "Body"))
        client.starttls.assert_not_called()
        client.login.assert_called_once_with("u", "p")

    def test_send_failure_is_logged_masked_and_never_raises(self):
        with (
            unittest.mock.patch.object(mailer.smtplib, "SMTP", side_effect=OSError("connection refused")),
            self.assertLogs(mailer.logger, level="WARNING") as captured,
        ):
            self.assertFalse(self._driver().send("victim@example.com", "Hi", "Body"))
        joined = "\n".join(captured.output)
        self.assertNotIn("victim@example.com", joined)
        self.assertIn("OSError", joined)

    def test_send_best_effort_swallows_driver_bugs(self):
        broken = unittest.mock.Mock()
        broken.send.side_effect = RuntimeError("boom")
        mailer.set_mailer(broken)
        try:
            self.assertFalse(mailer.send_best_effort("a@b.co", "s", "b"))
        finally:
            mailer.set_mailer(None)


class TestThrottle(unittest.TestCase):
    """_mail_throttle_allows: SET NX EX 3600, fail-closed."""

    def setUp(self):
        import fakeredis

        self.servicer = _servicer_module()
        self.fake = fakeredis.FakeRedis(decode_responses=True)
        patcher = unittest.mock.patch.object(self.servicer, "_get_redis", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_at_most_one_per_recipient_per_hour(self):
        self.assertTrue(self.servicer._mail_throttle_allows("dupreg", "a@example.com"))
        self.assertFalse(self.servicer._mail_throttle_allows("dupreg", "A@Example.com"))
        self.assertTrue(self.servicer._mail_throttle_allows("dupreg", "b@example.com"))
        # Separate namespace per kind.
        self.assertTrue(self.servicer._mail_throttle_allows("takeover", "a@example.com"))
        keys = self.fake.keys("mail:*")
        self.assertTrue(all("example.com" not in k for k in keys))  # hashed, no PII in keys
        self.assertTrue(all(0 < self.fake.ttl(k) <= 3600 for k in keys))

    def test_redis_down_fails_closed(self):
        with unittest.mock.patch.object(self.servicer, "_get_redis", side_effect=ConnectionError("down")):
            self.assertFalse(self.servicer._mail_throttle_allows("dupreg", "a@example.com"))
        with unittest.mock.patch.object(self.servicer, "_get_redis", return_value=None):
            self.assertFalse(self.servicer._mail_throttle_allows("dupreg", "a@example.com"))

    def test_worker_sends_once_for_repeated_attempts(self):
        sent = []
        with unittest.mock.patch.object(
            self.servicer, "send_best_effort", side_effect=lambda *a: sent.append(a) or True
        ):
            for _ in range(3):
                self.servicer._throttled_mail_worker("dupreg", "a@example.com", "s", "b")
        self.assertEqual(len(sent), 1)

    def test_worker_skips_send_when_redis_down(self):
        with (
            unittest.mock.patch.object(self.servicer, "_get_redis", side_effect=ConnectionError("down")),
            unittest.mock.patch.object(self.servicer, "send_best_effort") as send,
        ):
            self.servicer._throttled_mail_worker("dupreg", "a@example.com", "s", "b")
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
