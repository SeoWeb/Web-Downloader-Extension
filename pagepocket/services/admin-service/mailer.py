"""Direct-SMTP mailer for admin-service outbound replies.

A service-local copy of the auth-service mailer pattern
(``pagepocket/shared/mailer.py``) — deliberately NOT imported across
services, so admin-service keeps its own pinned contract. Same driver
split, same port/TLS semantics, same environment keys:

- ``SmtpMailer``  — ``smtplib`` + ``email.message.EmailMessage``; used
  when ``SMTP_HOST`` is set. Port 465 = implicit TLS (Cloudflare Email
  Service: ``SMTP_SSL``, no STARTTLS); every other port = plain ``SMTP``
  with optional STARTTLS.
- ``LogMailer``   — fallback when SMTP is not configured (dev/test):
  logs that a message was skipped, with the recipient masked.

Environment (unset ``SMTP_HOST`` selects the log driver — the send route
answers 503 before ever reaching the mailer):

    SMTP_HOST, SMTP_PORT (465), SMTP_USER, SMTP_PASSWORD,
    MAIL_FROM (hello@pagepocket.app), MAIL_FROM_NAME (PagePocket),
    SMTP_TIMEOUT_SECS (15), SMTP_STARTTLS (true; ignored on port 465)

The SAME ``SMTP_*`` keys already feed auth-service's mailer — one host
.env provisions both services (Cloudflare Email Service: host
``smtp.mx.cloudflare.net``, port 465, literal user ``api_token``, an API
token with "Email Sending: Edit" as password).

Divergences from the shared module, both deliberate:

- ``send`` RAISES on failure (``smtplib.SMTPException`` / ``OSError`` —
  timeouts included) instead of returning False. The shared mailer is
  best-effort by contract because auth flows must not leak delivery
  outcomes; the admin send route is a synchronous, operator-initiated
  action that must record the failure (status='failed' + error detail)
  and answer 502 to the dashboard.
- ``send`` accepts ``html``: a second body builds a multipart/alternative
  message (text first, HTML alternative) instead of a single text part.
- Defaults are tuned for this deployment: port 465 and a 15-second
  timeout (the dashboard request blocks on the send), vs the shared
  module's 587/5s.
"""

import logging
import os
import smtplib
import threading
from email.message import EmailMessage
from email.utils import formataddr

logger = logging.getLogger(__name__)

DEFAULT_SMTP_PORT = 465  # implicit TLS (Cloudflare Email Service)
DEFAULT_TIMEOUT_SECS = 15.0  # the dashboard send request blocks on this
DEFAULT_FROM_NAME = "PagePocket"
# The inbox's own address — matches config.MAIL_FROM_DEFAULT; kept here so
# this module stays standalone (no cross-module import at import time).
DEFAULT_MAIL_FROM = "hello@pagepocket.app"

SMTP_HOST = "SMTP_HOST"
SMTP_PORT = "SMTP_PORT"
SMTP_USER = "SMTP_USER"
SMTP_PASSWORD = "SMTP_PASSWORD"
MAIL_FROM = "MAIL_FROM"
MAIL_FROM_NAME = "MAIL_FROM_NAME"
SMTP_TIMEOUT_SECS = "SMTP_TIMEOUT_SECS"
SMTP_STARTTLS = "SMTP_STARTTLS"


class Mailer:
    """Driver interface: raises ``SMTPException``/``OSError`` on failure."""

    def send(self, to: str, subject: str, text: str, html: str | None = None) -> None:
        raise NotImplementedError  # pragma: no cover - interface


class LogMailer(Mailer):
    """Log-only driver: records a skip, never the body or the full address.

    Reachable only when the send route's SMTP_HOST gate is bypassed (the
    route answers 503 first) — kept for parity with the shared mailer and
    as a safe default for ``get_mailer`` consumers.
    """

    _announced = False

    def send(self, to: str, subject: str, text: str, html: str | None = None) -> None:
        if not LogMailer._announced:
            LogMailer._announced = True
            logger.info("SMTP_HOST not set — outbound email is disabled (log-only mailer)")
        logger.info(
            "mail skipped (log-only mailer) to=%s subject=%r", _mask_email(to), subject
        )


class SmtpMailer(Mailer):
    def __init__(
        self,
        host: str,
        port: int = DEFAULT_SMTP_PORT,
        user: str = "",
        password: str = "",
        mail_from: str = DEFAULT_MAIL_FROM,
        from_name: str = DEFAULT_FROM_NAME,
        timeout: float = DEFAULT_TIMEOUT_SECS,
        starttls: bool = True,
    ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.mail_from = mail_from
        self.from_name = from_name
        self.timeout = timeout
        self.starttls = starttls

    def _from_header(self) -> str:
        """The ``From:`` header value: a bare address is wrapped with the
        display name (``PagePocket <hello@pagepocket.app>``) via
        formataddr — the auth-service convention; a value that already
        carries ``<`` is used verbatim (MAIL_FROM may override the
        complete header, display name included)."""
        if "<" in self.mail_from:
            return self.mail_from
        return formataddr((self.from_name, self.mail_from))

    def send(self, to: str, subject: str, text: str, html: str | None = None) -> None:
        """Hand one message to the SMTP server — or RAISE.

        SMTP connection/login/rejection failures surface as
        ``smtplib.SMTPException``; connection and timeout problems as
        ``OSError`` (``TimeoutError`` included). The caller records the
        failure detail and answers 502.
        """
        msg = EmailMessage()
        msg["From"] = self._from_header()
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(text)
        if html is not None:
            msg.add_alternative(html, subtype="html")

        # Port 465 = implicit TLS (e.g. Cloudflare Email Service): SMTP_SSL,
        # no STARTTLS. Every other port: plain SMTP, STARTTLS if enabled.
        if self.port == 465:
            client = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout)
        else:
            client = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        with client:
            if self.port != 465 and self.starttls:
                client.starttls()
            if self.user:
                client.login(self.user, self.password)
            client.send_message(msg)


def _mask_email(address: str | None) -> str:
    """``alice@example.com`` -> ``a***@e***.com`` (safe for logs)."""
    value = (address or "").strip()
    local, sep, domain = value.partition("@")
    if not sep or not local or not domain:
        return "***"
    host, dot, tld = domain.rpartition(".")
    masked_domain = f"{host[:1]}***.{tld}" if host and dot else f"{domain[:1]}***"
    return f"{local[:1]}***@{masked_domain}"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def mailer_from_env() -> Mailer:
    """Build the driver from the environment; SMTP_HOST unset -> LogMailer.

    Unlike the shared mailer there is no MAIL_FROM-required fallback:
    MAIL_FROM has the hello@pagepocket.app default here (compose bakes it
    in too), so SMTP_HOST is the single configuration gate — the same
    condition the send route's 503 checks.
    """
    host = (os.environ.get(SMTP_HOST) or "").strip()
    if not host:
        return LogMailer()
    try:
        port = int(os.environ.get(SMTP_PORT) or DEFAULT_SMTP_PORT)
    except ValueError:
        port = DEFAULT_SMTP_PORT
    try:
        timeout = float(os.environ.get(SMTP_TIMEOUT_SECS) or DEFAULT_TIMEOUT_SECS)
    except ValueError:
        timeout = DEFAULT_TIMEOUT_SECS
    return SmtpMailer(
        host=host,
        port=port,
        user=(os.environ.get(SMTP_USER) or "").strip(),
        password=os.environ.get(SMTP_PASSWORD) or "",
        mail_from=(os.environ.get(MAIL_FROM) or "").strip() or DEFAULT_MAIL_FROM,
        from_name=(os.environ.get(MAIL_FROM_NAME) or DEFAULT_FROM_NAME).strip()
        or DEFAULT_FROM_NAME,
        timeout=timeout,
        starttls=_env_bool(SMTP_STARTTLS, True),
    )


_mailer: Mailer | None = None
_mailer_lock = threading.Lock()


def get_mailer() -> Mailer:
    """Process-wide mailer, built lazily from the environment."""
    global _mailer
    with _mailer_lock:
        if _mailer is None:
            _mailer = mailer_from_env()
        return _mailer


def set_mailer(mailer: Mailer | None) -> None:
    """Test hook: install (or with None, reset) the process-wide mailer."""
    global _mailer
    with _mailer_lock:
        _mailer = mailer
