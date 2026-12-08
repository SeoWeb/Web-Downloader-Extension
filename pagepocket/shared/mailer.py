"""Pluggable best-effort mailer (stdlib only).

Two drivers behind one tiny interface:

- ``SmtpMailer``  — ``smtplib`` + ``email.message.EmailMessage``; used when
  ``SMTP_HOST`` is set.
- ``LogMailer``   — fallback when SMTP is not configured (dev/test/rollout):
  logs that a message was skipped, with the recipient MASKED and without the
  body (bodies may carry links/tokens).

Environment (all optional; unset ``SMTP_HOST`` selects the log driver):

    SMTP_HOST, SMTP_PORT (587), SMTP_USER, SMTP_PASSWORD,
    MAIL_FROM, MAIL_FROM_NAME (PagePocket), SMTP_TIMEOUT_SECS (5),
    SMTP_STARTTLS (true; ignored for implicit-TLS port 465)

Cloudflare Email Service (SMTP submission) is the reference setup and works
with these values: ``SMTP_HOST=smtp.mx.cloudflare.net`` and ``SMTP_PORT=465``
(implicit TLS — ``smtplib.SMTP_SSL``, no STARTTLS), the literal username
``api_token``, and a Cloudflare API token with the "Email Sending: Edit"
permission as ``SMTP_PASSWORD``. Any other port keeps the classic
``SMTP`` + optional STARTTLS flow.

Contract: ``send`` NEVER raises. It returns True only when the message was
handed to an SMTP server; every failure/skip is logged (masked) and returns
False. Callers must not let delivery influence their response (that would
re-open account-enumeration side channels).
"""

import hashlib
import logging
import os
import smtplib
import threading
from email.message import EmailMessage
from email.utils import formataddr

logger = logging.getLogger(__name__)

DEFAULT_SMTP_PORT = 587
DEFAULT_TIMEOUT_SECS = 5.0
DEFAULT_FROM_NAME = "PagePocket"


def mask_email(address: str | None) -> str:
    """``alice@example.com`` -> ``a***@e***.com`` (safe for logs)."""
    value = (address or "").strip()
    local, sep, domain = value.partition("@")
    if not sep or not local or not domain:
        return "***"
    host, dot, tld = domain.rpartition(".")
    masked_domain = f"{host[:1]}***.{tld}" if host and dot else f"{domain[:1]}***"
    return f"{local[:1]}***@{masked_domain}"


def email_fingerprint(address: str | None) -> str:
    """Stable, non-reversible id for correlating audit log lines per email."""
    normalized = (address or "").strip().lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


class Mailer:
    """Driver interface."""

    def send(self, to: str, subject: str, body: str) -> bool:  # pragma: no cover - interface
        raise NotImplementedError


class LogMailer(Mailer):
    """Log-only driver: records a skip, never the body or the full address."""

    _announced = False

    def send(self, to: str, subject: str, body: str) -> bool:
        if not LogMailer._announced:
            LogMailer._announced = True
            logger.info("SMTP_HOST not set — outbound email is disabled (log-only mailer)")
        logger.info("mail skipped (log-only mailer) to=%s subject=%r", mask_email(to), subject)
        return False


class SmtpMailer(Mailer):
    def __init__(
        self,
        host: str,
        port: int = DEFAULT_SMTP_PORT,
        user: str = "",
        password: str = "",
        mail_from: str = "",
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

    def send(self, to: str, subject: str, body: str) -> bool:
        try:
            msg = EmailMessage()
            msg["From"] = formataddr((self.from_name, self.mail_from))
            msg["To"] = to
            msg["Subject"] = subject
            msg.set_content(body)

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
            return True
        except Exception as exc:  # noqa: BLE001 — best effort by contract
            logger.warning(
                "mail send failed to=%s subject=%r error=%s", mask_email(to), subject, exc.__class__.__name__
            )
            return False


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def mailer_from_env() -> Mailer:
    host = (os.environ.get("SMTP_HOST") or "").strip()
    if not host:
        return LogMailer()
    mail_from = (os.environ.get("MAIL_FROM") or "").strip()
    user = (os.environ.get("SMTP_USER") or "").strip()
    if not mail_from and "@" in user:
        mail_from = user
    if not mail_from:
        logger.error("SMTP_HOST is set but MAIL_FROM is not — falling back to the log-only mailer")
        return LogMailer()
    try:
        port = int(os.environ.get("SMTP_PORT") or DEFAULT_SMTP_PORT)
    except ValueError:
        port = DEFAULT_SMTP_PORT
    try:
        timeout = float(os.environ.get("SMTP_TIMEOUT_SECS") or DEFAULT_TIMEOUT_SECS)
    except ValueError:
        timeout = DEFAULT_TIMEOUT_SECS
    return SmtpMailer(
        host=host,
        port=port,
        user=user,
        password=os.environ.get("SMTP_PASSWORD") or "",
        mail_from=mail_from,
        from_name=(os.environ.get("MAIL_FROM_NAME") or DEFAULT_FROM_NAME).strip() or DEFAULT_FROM_NAME,
        timeout=timeout,
        starttls=_env_bool("SMTP_STARTTLS", True),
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


def send_best_effort(to: str, subject: str, body: str) -> bool:
    """Send through the configured driver; never raises."""
    try:
        return get_mailer().send(to, subject, body)
    except Exception as exc:  # noqa: BLE001
        logger.warning("mail dispatch failed to=%s error=%s", mask_email(to), exc.__class__.__name__)
        return False


def send_async(to: str, subject: str, body: str) -> threading.Thread:
    """Fire-and-forget send on a daemon thread (never delays the caller)."""
    thread = threading.Thread(
        target=send_best_effort, args=(to, subject, body), name="mailer", daemon=True
    )
    thread.start()
    return thread
