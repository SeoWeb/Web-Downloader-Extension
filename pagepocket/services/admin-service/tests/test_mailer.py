"""admin-service mailer tests — direct SMTP outbound replies.

Same mocking conventions as auth-service's tests/test_mailer.py
(shared/mailer.py): smtplib is patched at the module boundary and the
SMTP_SSL client is asserted for the implicit-TLS port 465 (Cloudflare
Email Service). The DELIBERATE contract difference under test: send()
RAISES on failure (SMTPException / OSError) instead of returning False —
the send route maps that to a 'failed' row + 502.
"""

import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.normpath(os.path.join(os.path.dirname(__file__), "..")))

import mailer


class TestMailerSelection(unittest.TestCase):
    def setUp(self):
        mailer.set_mailer(None)
        mailer.LogMailer._announced = False

    def tearDown(self):
        mailer.set_mailer(None)

    def test_unset_smtp_host_selects_log_driver(self):
        with unittest.mock.patch.dict(os.environ, {mailer.SMTP_HOST: ""}):
            chosen = mailer.mailer_from_env()
        self.assertIsInstance(chosen, mailer.LogMailer)

    def test_smtp_host_selects_smtp_driver_with_cloudflare_defaults(self):
        """MAIL_FROM unset falls back to the inbox address (no LogMailer
        fallback — SMTP_HOST is the single configuration gate)."""
        env = {
            mailer.SMTP_HOST: "smtp.mx.cloudflare.net",
            mailer.SMTP_PORT: "465",
            mailer.SMTP_USER: "api_token",
            mailer.SMTP_PASSWORD: "cf-token",
        }
        with unittest.mock.patch.dict(os.environ, env):
            os.environ.pop(mailer.MAIL_FROM, None)
            chosen = mailer.mailer_from_env()
        self.assertIsInstance(chosen, mailer.SmtpMailer)
        self.assertEqual(
            (chosen.host, chosen.port, chosen.user, chosen.password),
            ("smtp.mx.cloudflare.net", 465, "api_token", "cf-token"),
        )
        self.assertEqual(chosen.mail_from, "hello@pagepocket.app")
        self.assertEqual(chosen.timeout, 15.0)  # the dashboard request blocks

    def test_bad_port_and_timeout_fall_back_to_defaults(self):
        env = {
            mailer.SMTP_HOST: "h",
            mailer.SMTP_PORT: "not-a-number",
            mailer.SMTP_TIMEOUT_SECS: "not-a-number",
        }
        with unittest.mock.patch.dict(os.environ, env):
            chosen = mailer.mailer_from_env()
        self.assertEqual(chosen.port, mailer.DEFAULT_SMTP_PORT)
        self.assertEqual(chosen.timeout, mailer.DEFAULT_TIMEOUT_SECS)

    def test_starttls_env_can_be_disabled(self):
        env = {mailer.SMTP_HOST: "h", mailer.SMTP_PORT: "587", mailer.SMTP_STARTTLS: "false"}
        with unittest.mock.patch.dict(os.environ, env):
            chosen = mailer.mailer_from_env()
        self.assertFalse(chosen.starttls)

    def test_get_mailer_is_a_lazy_singleton_and_set_mailer_overrides(self):
        with unittest.mock.patch.dict(os.environ, {mailer.SMTP_HOST: ""}):
            first = mailer.get_mailer()
            self.assertIs(mailer.get_mailer(), first)
        broken = unittest.mock.Mock()
        mailer.set_mailer(broken)
        self.assertIs(mailer.get_mailer(), broken)


class TestFromHeader(unittest.TestCase):
    def test_bare_address_is_wrapped_with_the_display_name(self):
        driver = mailer.SmtpMailer("h", mail_from="hello@pagepocket.app")
        self.assertEqual(driver._from_header(), "PagePocket <hello@pagepocket.app>")

    def test_full_header_value_is_used_verbatim(self):
        driver = mailer.SmtpMailer("h", mail_from="Support Desk <desk@pagepocket.app>")
        self.assertEqual(driver._from_header(), "Support Desk <desk@pagepocket.app>")


class TestSmtpDriver(unittest.TestCase):
    def _driver(self, **overrides):
        defaults = {
            "host": "smtp.mx.cloudflare.net",
            "port": 465,
            "user": "api_token",
            "password": "cf-token",
            "mail_from": "hello@pagepocket.app",
        }
        defaults.update(overrides)
        return mailer.SmtpMailer(**defaults)

    def _captured_message(self, client):
        return client.send_message.call_args.args[0]

    def test_port_465_uses_smtp_ssl_without_starttls(self):
        """465 = implicit TLS (Cloudflare Email Service): SMTP_SSL, no
        STARTTLS — exactly the auth-service mailer's semantics."""
        with (
            unittest.mock.patch.object(mailer.smtplib, "SMTP_SSL") as smtp_ssl,
            unittest.mock.patch.object(mailer.smtplib, "SMTP") as smtp_plain,
        ):
            client = smtp_ssl.return_value
            self._driver().send("to@example.com", "Hi", "Body")
        smtp_plain.assert_not_called()  # no fallback onto the 587-style client
        smtp_ssl.assert_called_once_with(
            "smtp.mx.cloudflare.net", 465, timeout=15.0
        )
        client.starttls.assert_not_called()
        client.login.assert_called_once_with("api_token", "cf-token")
        msg = self._captured_message(client)
        self.assertEqual(msg["To"], "to@example.com")
        self.assertEqual(msg["Subject"], "Hi")
        self.assertEqual(msg["From"], "PagePocket <hello@pagepocket.app>")

    def test_other_port_uses_smtp_with_starttls(self):
        driver = self._driver(port=587)
        with unittest.mock.patch.object(mailer.smtplib, "SMTP") as smtp:
            client = smtp.return_value
            driver.send("to@example.com", "Hi", "Body")
        client.starttls.assert_called_once()
        client.login.assert_called_once_with("api_token", "cf-token")

    def test_other_port_skips_starttls_when_disabled(self):
        driver = self._driver(port=587, starttls=False)
        with unittest.mock.patch.object(mailer.smtplib, "SMTP") as smtp:
            client = smtp.return_value
            driver.send("to@example.com", "Hi", "Body")
        client.starttls.assert_not_called()

    def test_no_user_skips_login(self):
        driver = self._driver(user="")
        with unittest.mock.patch.object(mailer.smtplib, "SMTP_SSL") as smtp_ssl:
            client = smtp_ssl.return_value
            driver.send("to@example.com", "Hi", "Body")
        client.login.assert_not_called()

    def test_html_builds_a_multipart_alternative(self):
        driver = self._driver()
        with unittest.mock.patch.object(mailer.smtplib, "SMTP_SSL") as smtp_ssl:
            client = smtp_ssl.return_value
            driver.send("to@example.com", "Hi", "Body text", html="<p>Body text</p>")
        msg = self._captured_message(client)
        self.assertTrue(msg.is_multipart())
        self.assertEqual(msg.get_content_type(), "multipart/alternative")
        parts = list(msg.iter_parts())
        self.assertEqual([p.get_content_type() for p in parts], ["text/plain", "text/html"])
        # text/* payloads carry a trailing newline per the email lib.
        self.assertEqual(parts[1].get_content().rstrip(), "<p>Body text</p>")

    def test_text_only_is_a_single_plain_part(self):
        driver = self._driver()
        with unittest.mock.patch.object(mailer.smtplib, "SMTP_SSL") as smtp_ssl:
            client = smtp_ssl.return_value
            driver.send("to@example.com", "Hi", "Body text")
        msg = self._captured_message(client)
        self.assertFalse(msg.is_multipart())
        self.assertEqual(msg.get_content_type(), "text/plain")

    def test_smtp_failure_raises(self):
        """The divergence from the shared mailer: failures RAISE so the
        route can record status='failed' + error and answer 502."""
        with (
            unittest.mock.patch.object(
                mailer.smtplib, "SMTP_SSL", side_effect=OSError("connection refused")
            ),
            self.assertRaises(OSError),
        ):
            self._driver().send("to@example.com", "Hi", "Body")

    def test_smtp_exception_raises(self):
        import smtplib

        with (
            unittest.mock.patch.object(mailer.smtplib, "SMTP_SSL") as smtp_ssl,
            self.assertRaises(smtplib.SMTPException),
        ):
            smtp_ssl.return_value.send_message.side_effect = smtplib.SMTPRecipientsRefused(
                {"to@example.com": (450, "4.2.1 mailbox unavailable")}
            )
            self._driver().send("to@example.com", "Hi", "Body")


class TestLogMailer(unittest.TestCase):
    def test_log_mailer_announces_once_and_masks_the_recipient(self):
        mailer.LogMailer._announced = False
        with self.assertLogs(mailer.logger, level="INFO") as captured:
            mailer.LogMailer().send("victim@example.com", "Subject", "SECRET")
        joined = "\n".join(captured.output)
        self.assertIn("outbound email is disabled", joined)
        self.assertIn("v***@e***.com", joined)
        self.assertNotIn("victim@example.com", joined)
        self.assertNotIn("SECRET", joined)
        mailer.LogMailer().send("other@example.com", "s", "b")
        notices = [line for line in captured.output if "outbound email is disabled" in line]
        self.assertEqual(len(notices), 1)  # announced once per process


if __name__ == "__main__":
    unittest.main()
