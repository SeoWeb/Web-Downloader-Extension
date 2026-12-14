"""Auth service gRPC servicer implementation."""

import hashlib
import logging
import os
import re
import secrets
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

import grpc
import httpx
import jwt
from passlib.context import CryptContext
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared", "proto_generated"))

import auth_pb2
import auth_pb2_grpc

# StatusResponse lives in common.proto (single source of truth since
# harden-pagepocket-platform): auth.proto no longer defines its own.
import common_pb2
from config import app_base_url, google_credentials, password_auth_disabled
from db import db_session, get_engine
from jwt_utils import issue_access_token, issue_refresh_token, verify_access_token
from mailer import email_fingerprint, mask_email, send_best_effort
from models import MigrationToken, ProGrantToken, RefreshToken, User, _now

logger = logging.getLogger(__name__)

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=12)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# --- Google-only auth (hard cut) ---------------------------------------------
# One constant detail per gated RPC. The guards are unconditional when the
# flag is on, so these leak nothing (no enumeration surface): every caller
# gets the same refusal no matter what they sent.
_REGISTER_DISABLED_DETAIL = "registration is disabled; use Google sign-in"
_LOGIN_DISABLED_DETAIL = "password sign-in has been disabled; use Google"
# Migration-link redemption (GoogleAuth + request.migration_token): these
# are deliberately SPECIFIC — unlike the Google failure detail there is no
# enumeration risk (tokens are 256-bit random), and the /migrate page must
# tell the user WHY their link failed. Dead-token modes (unknown / expired /
# already consumed / user gone) still share ONE detail so replay probing
# learns nothing.
_MIGRATION_DEAD_DETAIL = "migration link is invalid or expired"
_MIGRATION_SUB_CONFLICT_DETAIL = "account is already linked to a different Google account"
_MIGRATION_SUB_TAKEN_DETAIL = "google account is already linked to another account"
_MIGRATION_EMAIL_TAKEN_DETAIL = "that email is already in use"

# Free-Pro-month gift links (pro-gift-links): ONE failure detail for EVERY
# dead-token mode (unknown / expired / already consumed / user gone), same
# discipline as _MIGRATION_DEAD_DETAIL — tokens are 256-bit random, so there
# is no enumeration surface and replay probing learns nothing.
_PRO_GRANT_DEAD_DETAIL = "pro grant link is invalid or expired"
# How long a redeemed gift keeps the user on Pro.
_PRO_GRANT_DAYS = 30

# --- Google sign-in (easier-auth D4/D5) -------------------------------------
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
_GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
_GOOGLE_HTTP_TIMEOUT_SECONDS = 10.0
# Google serves the JWKS with a Cache-Control max-age; this fallback covers a
# response without it so the keys never pin forever.
_GOOGLE_JWKS_FALLBACK_TTL_SECONDS = 300.0
# The single failure message for EVERY GoogleAuth failure mode: no user
# enumeration, no Google internals leaked (spec "Invalid or unverifiable
# token material" / "Google dependency failure").
_GOOGLE_FAIL_DETAIL = "google sign-in failed"

_JWKS_MAX_AGE_RE = re.compile(r"max-age\s*=\s*(\d+)", re.IGNORECASE)


def _parse_cache_control_max_age(header: str | None) -> float:
    """Extract the Cache-Control max-age (seconds) from a response header.

    Returns 0.0 when absent/unparseable — the caller applies its fallback TTL.
    """
    if not header:
        return 0.0
    match = _JWKS_MAX_AGE_RE.search(header)
    return float(match.group(1)) if match else 0.0


def _bcrypt_truncate(password: str) -> str:
    return password.encode("utf-8")[:72].decode("utf-8", errors="ignore")


# Constant dummy hash (harden-login-security D6): failed logins for unknown
# emails / NULL password_hash accounts verify against this so every failure
# path pays one cost-12 bcrypt verify. Computed once at import.
_DUMMY_HASH = pwd_context.hash(_bcrypt_truncate("pagepocket-dummy-password-for-timing"))

# Notification emails (fix-register-user-enumeration D5): at most one per
# recipient per hour per kind. Keys hold a hash of the address, never the
# address itself.
_MAIL_THROTTLE_SECONDS = 3600

_DUPLICATE_REGISTRATION_SUBJECT = "PagePocket registration attempt for your email"
_TAKEOVER_SUBJECT = "Security notice: Google sign-in linked to your PagePocket account"

# --- Password reset (forgot-password flow) ----------------------------------
# Tokens are 256-bit random; Redis stores ONLY the SHA-256 hash under
# pwreset:<hash> (value = user id) with a 30-minute TTL. The per-address
# throttle reuses the notification mail's SET NX pattern but tighter
# (10 min): reset requests are free to trigger, so the mailbox must not be
# spammable. Both are fail-CLOSED like _mail_throttle_allows (the generic
# response never changes, mirroring anti-enumeration).
_PWRESET_TOKEN_TTL_SECONDS = 1800
_PWRESET_THROTTLE_SECONDS = 600
_RESET_SUBJECT = "Reset your PagePocket password"
# The single failure detail for EVERY dead-token mode: unknown, expired,
# already consumed. Never distinguishes them (replay probing).
_RESET_FAIL_DETAIL = "invalid or expired reset token"

_redis_client = None
_redis_lock = threading.Lock()


def _get_redis():
    """Lazy Redis client for the mail throttle; None when not configured."""
    global _redis_client
    with _redis_lock:
        if _redis_client is None:
            url = os.environ.get("REDIS_URL")
            if not url:
                return None
            import redis

            _redis_client = redis.Redis.from_url(
                url, decode_responses=True, socket_connect_timeout=1, socket_timeout=1
            )
        return _redis_client


def _mail_throttle_allows(kind: str, email: str) -> bool:
    """SET NX EX 3600 — True only for the first send per recipient/hour.

    Fail-CLOSED: Redis down or unset means "do not send" (no SMTP flood when
    the throttle is unavailable).
    """
    try:
        client = _get_redis()
        if client is None:
            return False
        key = f"mail:{kind}:{email_fingerprint(email)}"
        return bool(client.set(key, "1", nx=True, ex=_MAIL_THROTTLE_SECONDS))
    except Exception as exc:
        logger.warning("mail throttle unavailable (%s) — skipping send", exc.__class__.__name__)
        return False


def _throttled_mail_worker(kind: str, email: str, subject: str, body: str) -> None:
    try:
        if _mail_throttle_allows(kind, email):
            send_best_effort(email, subject, body)
        else:
            logger.info("mail %s skipped (throttled or throttle unavailable) to=%s", kind, mask_email(email))
    except Exception as exc:
        logger.warning("mail %s worker failed: %s", kind, exc.__class__.__name__)


def _queue_throttled_mail(kind: str, email: str, subject: str, body: str) -> threading.Thread:
    """Throttle check + send on a daemon thread; never delays the RPC."""
    thread = threading.Thread(
        target=_throttled_mail_worker,
        args=(kind, email, subject, body),
        name=f"mail-{kind}",
        daemon=True,
    )
    thread.start()
    return thread


# -- Password reset (forgot-password flow) ------------------------------------

def _pwreset_token_hash(token: str) -> str:
    """Only hashes are ever stored/looked up — the raw token lives in the email link."""
    return hashlib.sha256(token.encode()).hexdigest()


def _pwreset_store_token(token: str, user_id: str) -> bool:
    """SET pwreset:<hash> = user_id with a 30-minute TTL.

    Fail-CLOSED: Redis down/unset means "no reset possible" — the RPC still
    answers with the generic response (ForgotPassword looks identical to the
    caller, exactly like the throttled mail).
    """
    try:
        client = _get_redis()
        if client is None:
            return False
        return bool(client.set(f"pwreset:{_pwreset_token_hash(token)}", user_id, ex=_PWRESET_TOKEN_TTL_SECONDS))
    except Exception as exc:
        logger.warning("pwreset store unavailable (%s) — skipping send", exc.__class__.__name__)
        return False


def _pwreset_consume_token(token: str) -> str | None:
    """Atomically claim a single-use reset token; return its user id.

    GETDEL (Redis >= 6.2) is one atomic command, so two concurrent
    presentations of the same token cannot both win — the loser sees None.
    Returns None for unknown / expired / already-consumed tokens (all
    indistinguishable, see _RESET_FAIL_DETAIL) and when Redis is down.
    """
    try:
        client = _get_redis()
        if client is None:
            return None
        return client.getdel(f"pwreset:{_pwreset_token_hash(token)}")
    except Exception as exc:
        logger.warning("pwreset lookup unavailable (%s)", exc.__class__.__name__)
        return None


def _pwreset_throttle_allows(email: str) -> bool:
    """SET NX EX 600 — True only for the first reset request per address per
    10 minutes. Same contract as _mail_throttle_allows: fail-CLOSED (no
    mailbox flood when the throttle is unavailable), keys hold only a
    fingerprint hash, never the address."""
    try:
        client = _get_redis()
        if client is None:
            return False
        key = f"pwreset:throttle:{email_fingerprint(email)}"
        return bool(client.set(key, "1", nx=True, ex=_PWRESET_THROTTLE_SECONDS))
    except Exception as exc:
        logger.warning("pwreset throttle unavailable (%s) — skipping send", exc.__class__.__name__)
        return False


def _queue_reset_email(email: str, token: str) -> threading.Thread:
    """Best-effort reset email on a daemon thread; never delays the RPC.

    Deliberately NOT _queue_throttled_mail: ForgotPassword already enforced
    the dedicated 10-minute per-address throttle before storing the token,
    and the hourly notification throttle (1h) would swallow a legitimate
    second reset 30 minutes later.
    """
    body = (
        "Hello,\n\n"
        "We received a request to reset the PagePocket password for this email address. "
        "This link is valid for 30 minutes and can be used only once:\n\n"
        f"{app_base_url()}/reset-password?token={token}\n\n"
        "If you did not request a reset, you can ignore this message - your "
        "password will not change.\n\n"
        "- The PagePocket team\n"
    )
    thread = threading.Thread(
        target=send_best_effort,
        args=(email, _RESET_SUBJECT, body),
        name="mail-pwreset",
        daemon=True,
    )
    thread.start()
    return thread


# --- Free-Pro-month gift links (pro-gift-links) ------------------------------

def _downgrade_expired_pro(user) -> None:
    """Lazy fallback when a granted Pro window has ended — ONE helper for
    every plan-consuming path.

    When `user.plan` is 'pro' AND `plan_expires_at` is in the past, persist
    the fallback (plan='free', plan_expires_at=NULL — mutated on the
    session-attached instance; the caller's db_session commits on exit) and
    leave `user` carrying 'free', so no token-issuing or Verify path needs
    its own expiry logic. Unexpired windows and never-granted rows
    (plan_expires_at NULL — legacy/indefinite 'pro') are untouched, and a
    non-'pro' plan is never modified. Naive/aware DATETIME values are
    normalized before comparing (MySQL DATETIME round-trips naive).
    """
    expires_at = user.plan_expires_at
    if user.plan != "pro" or expires_at is None:
        return
    if expires_at.tzinfo is not None:
        expires_at = expires_at.replace(tzinfo=None)
    if expires_at > datetime.now(UTC).replace(tzinfo=None):
        return
    user.plan = "free"
    user.plan_expires_at = None


class AuthServicer(auth_pb2_grpc.AuthServiceServicer):
    def __init__(self):
        self.engine = get_engine()
        # Google JWKS cache (easier-auth): the raw JWKS document plus the
        # monotonic-clock expiry derived from its Cache-Control max-age.
        self._jwks_keys: dict | None = None
        self._jwks_expires_at = 0.0
        self._jwks_lock = threading.Lock()

    @staticmethod
    def _bump_token_version(session, user) -> None:
        """Atomically increment users.token_version (revokes outstanding
        access tokens at the gateway) and reload the instance."""
        session.execute(
            update(User)
            .where(User.id == user.id)
            .values(token_version=User.token_version + 1)
            .execution_options(synchronize_session=False)
        )
        session.refresh(user, ["token_version"])

    def _auth_response_for(self, session, user, *, password_login_removed: bool = False) -> auth_pb2.AuthResponse:
        """Issue the platform's normal token pair for `user` — the exact
        issuance path shared with Register/Login/Refresh (jwt_utils access
        JWT + persisted rotating refresh token), factored so GoogleAuth
        cannot drift from it and the existing RPCs stay untouched."""
        # pro-gift-links: a gift window that ended since the last issue time
        # falls back to free HERE — every token-issuing RPC (Login,
        # GoogleAuth, Refresh, ChangePassword) funnels through this method,
        # so a stale 'pro' can never be minted into a fresh token pair.
        _downgrade_expired_pro(user)
        access_token, expires_at = issue_access_token(
            user.id, user.email, user.plan, user.token_version or 1
        )
        raw_refresh, refresh_hash, refresh_expires = issue_refresh_token()
        rt = RefreshToken(
            user_id=user.id,
            token_hash=refresh_hash,
            expires_at=datetime.fromtimestamp(refresh_expires, tz=UTC),
        )
        session.add(rt)

        return auth_pb2.AuthResponse(
            access_token=access_token,
            refresh_token=raw_refresh,
            expires_at=expires_at,
            user=auth_pb2.User(
                id=user.id,
                email=user.email,
                name=user.name,
                plan=user.plan,
                is_verified=user.is_verified,
                created_at=user.created_at.isoformat(),
            ),
            password_login_removed=password_login_removed,
        )

    # -- Google sign-in helpers (all failure modes return None and log; the
    #    RPC layer is the only place that maps them to UNAUTHENTICATED, and
    #    it opens the DB session strictly AFTER verification succeeded, so a
    #    failure can never create or modify a user) --

    def _exchange_google_code(self, code: str, code_verifier: str, redirect_uri: str) -> dict | None:
        """Exchange the authorization code at Google's token endpoint.

        The client secret stays server-side (D4). Returns the parsed JSON
        body, or None on any failure (unreachable endpoint, non-200 —
        including Google 5xx — non-JSON body, missing id_token).
        """
        client_id, client_secret = google_credentials()
        if not client_id or not client_secret:
            logger.warning("GoogleAuth rejected: GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET not configured")
            return None
        try:
            resp = httpx.post(
                _GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code_verifier": code_verifier,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
                timeout=_GOOGLE_HTTP_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            logger.warning("Google token endpoint unreachable: %s", exc.__class__.__name__)
            return None
        if resp.status_code != 200:
            # Diagnostic-only: surface Google's `error` / `error_description`
            # fields. Those two carry only error codes/descriptions — no token
            # material — and nothing else from the body is ever logged (the
            # non-JSON fallback is truncated to 200 chars).
            try:
                payload = resp.json()
            except (ValueError, AttributeError):
                payload = None
            if isinstance(payload, dict):
                logger.warning(
                    "Google token exchange failed with HTTP %d error=%s description=%s",
                    resp.status_code,
                    payload.get("error"),
                    str(payload.get("error_description") or "")[:200],
                )
            else:
                logger.warning(
                    "Google token exchange failed with HTTP %d description=%s",
                    resp.status_code,
                    (getattr(resp, "text", "") or "")[:200],
                )
            return None
        try:
            body = resp.json()
        except ValueError:
            logger.warning("Google token exchange returned a non-JSON body")
            return None
        if not isinstance(body, dict) or not body.get("id_token"):
            logger.warning("Google token exchange response carried no id_token")
            return None
        return body

    def _fetch_jwks(self, force_refresh: bool = False) -> dict | None:
        """Fetch Google's signing keys, honoring the Cache-Control max-age TTL."""
        now = time.monotonic()
        with self._jwks_lock:
            if not force_refresh and self._jwks_keys is not None and now < self._jwks_expires_at:
                return self._jwks_keys
        try:
            resp = httpx.get(_GOOGLE_JWKS_URL, timeout=_GOOGLE_HTTP_TIMEOUT_SECONDS)
        except httpx.HTTPError as exc:
            logger.warning("Google JWKS unreachable: %s", exc.__class__.__name__)
            return None
        if resp.status_code != 200:
            logger.warning("Google JWKS fetch failed with HTTP %d", resp.status_code)
            return None
        ttl = (
            _parse_cache_control_max_age(resp.headers.get("cache-control"))
            or _GOOGLE_JWKS_FALLBACK_TTL_SECONDS
        )
        try:
            keys = resp.json()
        except ValueError:
            logger.warning("Google JWKS endpoint returned a non-JSON body")
            return None
        with self._jwks_lock:
            self._jwks_keys = keys
            self._jwks_expires_at = time.monotonic() + ttl
        return keys

    @staticmethod
    def _signing_key_for_kid(keys: dict | None, kid: str):
        """Return the crypto key for `kid` from a JWKS document, or None."""
        if not isinstance(keys, dict):
            return None
        for jwk in keys.get("keys") or []:
            if isinstance(jwk, dict) and jwk.get("kid") == kid:
                try:
                    return jwt.PyJWK.from_dict(jwk).key
                except (jwt.PyJWTError, ValueError, TypeError):
                    return None
        return None

    def _verify_google_id_token(self, id_token: str) -> dict | None:
        """Verify the ID token: JWKS signature, aud == GOOGLE_CLIENT_ID,
        accepted issuer, unexpired exp (PyJWT), and email_verified=true.

        Returns the verified claims, or None. The `iss` check is manual —
        PyJWT (<=2.7) compares the claim strictly against the `issuer`
        argument, so a set of accepted issuers cannot go through it.
        """
        client_id, _client_secret = google_credentials()
        if not client_id:
            return None
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError:
            return None
        kid = header.get("kid")
        if not kid:
            return None
        keys = self._fetch_jwks()
        key = self._signing_key_for_kid(keys, kid)
        if key is None:
            # The kid may have rotated since the cache was filled — refresh
            # the JWKS once before giving up.
            key = self._signing_key_for_kid(self._fetch_jwks(force_refresh=True), kid)
            if key is None:
                logger.warning("Google ID token kid not found in JWKS")
                return None
        try:
            claims = jwt.decode(
                id_token,
                key,
                algorithms=["RS256"],
                audience=client_id,
                options={"require": ["exp", "iat", "sub", "aud", "iss"]},
            )
        except jwt.PyJWTError as exc:
            logger.warning("Google ID token rejected: %s", exc.__class__.__name__)
            return None
        if claims.get("iss") not in _GOOGLE_ISSUERS:
            logger.warning("Google ID token issuer not accepted")
            return None
        # Google emails are only trusted when Google verified them — this is
        # what licenses the auto-link in GoogleAuth below (D5).
        if claims.get("email_verified") is not True:
            logger.warning("Google ID token email_verified is not true")
            return None
        if not claims.get("email"):
            return None
        return claims

    def _notify_google_takeover(self, user) -> None:
        """Audit + best-effort owner notification for an unverified-account
        takeover (openspec pagepocket-edge-and-share-fixes, D6/6.1).

        The structured audit event is the shipped behavior and fires on every
        takeover; the timestamp rides the log record itself (`ts` under
        LOG_FORMAT=json, asctime otherwise). The address is logged masked
        plus a hash fingerprint (never in plaintext). The email goes through
        the shared mailer on a daemon thread, throttled to <=1 per recipient
        per hour. This hook must never raise into the RPC — the caller
        additionally swallows anything that slips as a second belt (spec
        "Notification failure does not block sign-in").
        """
        email = user.email
        logger.warning(
            "audit event=google_takeover_unverified_account "
            "user_id=%s email=%s email_fp=%s outcome=password_removed_sessions_revoked",
            user.id,
            mask_email(email),
            email_fingerprint(email),
        )
        body = (
            "Hello,\n\n"
            "Google sign-in was just linked to the PagePocket account for this email address. "
            "Because this account had never been verified, its password sign-in was removed and "
            "every existing session was signed out.\n\n"
            "From now on, sign in with Google. If this was not you, use \"Forgot password\" at "
            f"{app_base_url()}/login to regain access and contact support.\n\n"
            "- The PagePocket team\n"
        )
        _queue_throttled_mail("takeover", email, _TAKEOVER_SUBJECT, body)

    def GoogleAuth(self, request, context):
        body = self._exchange_google_code(request.code, request.code_verifier, request.redirect_uri)
        id_token = (body or {}).get("id_token")
        if not id_token:
            context.set_code(grpc.StatusCode.UNAUTHENTICATED)
            context.set_details(_GOOGLE_FAIL_DETAIL)
            return auth_pb2.AuthResponse()

        claims = self._verify_google_id_token(id_token)
        if claims is None:
            context.set_code(grpc.StatusCode.UNAUTHENTICATED)
            context.set_details(_GOOGLE_FAIL_DETAIL)
            return auth_pb2.AuthResponse()

        sub = claims["sub"]
        email = claims["email"].strip().lower()[:255]
        # Google profile name, falling back to the email local-part (D5).
        name = (claims.get("name") or "").strip()[:255] or email.split("@", 1)[0]
        if not _EMAIL_RE.match(email):
            logger.warning("Google ID token email failed local validation")
            context.set_code(grpc.StatusCode.UNAUTHENTICATED)
            context.set_details(_GOOGLE_FAIL_DETAIL)
            return auth_pb2.AuthResponse()

        # Verification succeeded — only now is the DB touched.
        with db_session(self.engine) as session:
            # google-only-auth redemption mode: a non-empty migration_token
            # NEVER runs the match/auto-link/create branches below — the
            # admin-issued link is authoritative about WHICH account the
            # verified Google identity attaches to.
            if request.migration_token:
                return self._redeem_migration_token(session, request, context, sub, email)

            # (a) Returning Google user: match on google_sub, no email logic.
            removed_password_login = False
            user = session.execute(
                select(User).where(User.google_sub == sub)
            ).scalar_one_or_none()
            if user is None:
                # (b) Auto-link: an existing account with this email and no
                # Google link yet. email_verified=true was enforced above.
                user = session.execute(
                    select(User).where(User.email == email)
                ).scalar_one_or_none()
                if user is not None:
                    if user.google_sub is not None:
                        # Already linked to a DIFFERENT Google account —
                        # refuse without modifying anything.
                        logger.warning("GoogleAuth link conflict for %s", email)
                        context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                        context.set_details(_GOOGLE_FAIL_DETAIL)
                        return auth_pb2.AuthResponse()
                    if not user.is_verified:
                        # Pre-account-takeover guard: nobody ever proved
                        # control of this email for the password account
                        # (Register sets is_verified=False and there is no
                        # verification flow), so whoever registered it may be
                        # an attacker squatting the victim's address. Google
                        # just proved the real owner controls it: drop the
                        # squatter's password and kill every session they
                        # hold BEFORE linking, and mark the email verified.
                        # token_version is bumped in the SAME transaction so
                        # outstanding access tokens die at the gateway within
                        # its version-cache bound (server-side-session-
                        # revocation D1) instead of living out their hour.
                        user.password_hash = None
                        session.execute(
                            update(RefreshToken)
                            .where(RefreshToken.user_id == user.id)
                            .where(RefreshToken.revoked_at.is_(None))
                            .values(revoked_at=datetime.now(UTC))
                        )
                        user.is_verified = True
                        self._bump_token_version(session, user)
                        removed_password_login = True
                        # Audit + owner notification — best-effort, NEVER
                        # blocks the sign-in (spec "Notification failure
                        # does not block sign-in").
                        try:
                            self._notify_google_takeover(user)
                        except Exception as exc:
                            logger.warning(
                                "GoogleAuth takeover notification failed: %s",
                                exc.__class__.__name__,
                            )
                    user.google_sub = sub
            if user is None:
                # (c) New user: no password, verified (Google did), free plan.
                # created_via records the Google-button origin here ONLY —
                # the returning-user and auto-link branches above must never
                # stamp it (autolink attaches Google to an EXISTING account).
                user = User(
                    email=email,
                    password_hash=None,
                    name=name,
                    plan="free",
                    is_verified=True,
                    google_sub=sub,
                    created_via="google",
                )
                session.add(user)
                try:
                    session.flush()
                except IntegrityError:
                    # Concurrent first sign-in for the same email/sub raced
                    # us to the unique index — fail generically, no mutation.
                    session.rollback()
                    logger.warning("GoogleAuth concurrent user creation for %s", email)
                    context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                    context.set_details(_GOOGLE_FAIL_DETAIL)
                    return auth_pb2.AuthResponse()

            # admin-dashboard D1: every GoogleAuth success path (returning
            # user, auto-link, new account) converges here and IS a login —
            # same stamping as password Login (see it for the non-login
            # exclusions). The open session commits on exit.
            user.last_login_at = _now()
            return self._auth_response_for(
                session, user, password_login_removed=removed_password_login
            )

    @staticmethod
    def _migration_fail(context, detail: str) -> auth_pb2.AuthResponse:
        """Answer a failed migration redemption.

        Callers have ALREADY rolled the session back (the conditional claim
        UPDATE above must never survive a failed redemption — the link stays
        unconsumed); this only stamps the specific detail the /migrate page
        needs to tell the user why their link failed. Specificity is safe
        here: tokens are 256-bit random, so there is no enumeration surface
        (contrast _GOOGLE_FAIL_DETAIL).
        """
        context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
        context.set_details(detail)
        return auth_pb2.AuthResponse()

    def _redeem_migration_token(
        self, session, request, context, sub: str, email: str
    ) -> auth_pb2.AuthResponse:
        """google-only-auth redemption: attach a verified Google identity to
        the migration link's EXISTING account (called INSIDE the open
        db_session of GoogleAuth, after the ID token verified).

        The link is claimed atomically FIRST (conditional UPDATE — two
        concurrent presentations cannot both win, mirroring Refresh's
        single-use claim), then every conflict is checked BEFORE any
        mutation. Each failure rolls the transaction back — a consumed link
        must never be lost to a failed redemption — and returns a SPECIFIC
        FAILED_PRECONDITION detail (see _migration_fail). Success switches
        the account email to the Google email when different, removes the
        password, revokes every session (refresh rows deleted + token
        version bumped) and issues a fresh pair. The unverified-takeover
        notification flow deliberately does NOT run: the admin-issued link
        is authoritative — the account owner requested this conversion.
        """
        token_hash = hashlib.sha256(request.migration_token.encode()).hexdigest()

        # 1. Atomic single-use claim: only an unclaimed, unexpired row
        # updates (rowcount 1); every dead-token mode shares one detail.
        claimed = session.execute(
            update(MigrationToken)
            .where(MigrationToken.token_hash == token_hash)
            .where(MigrationToken.used_at.is_(None))
            .where(MigrationToken.expires_at > _now())
            .values(used_at=_now())
            .execution_options(synchronize_session=False)
        ).rowcount
        if claimed != 1:
            session.rollback()
            return self._migration_fail(context, _MIGRATION_DEAD_DETAIL)

        # 2. The link's user. Gone (deleted while the link was outstanding):
        # same dead-token detail — and the rollback means the link stayed
        # unconsumed.
        token_user_id = session.execute(
            select(MigrationToken.user_id).where(MigrationToken.token_hash == token_hash)
        ).scalar_one_or_none()
        user = (
            session.execute(select(User).where(User.id == token_user_id)).scalar_one_or_none()
            if token_user_id is not None
            else None
        )
        if user is None:
            session.rollback()
            return self._migration_fail(context, _MIGRATION_DEAD_DETAIL)

        # 3. The target account is already bound to a DIFFERENT Google
        # identity: refuse without touching anything.
        if user.google_sub is not None and user.google_sub != sub:
            session.rollback()
            return self._migration_fail(context, _MIGRATION_SUB_CONFLICT_DETAIL)

        # 4. Another account already owns the verified Google identity.
        if user.google_sub != sub:
            sub_owner = session.execute(
                select(User).where(User.google_sub == sub)
            ).scalar_one_or_none()
            if sub_owner is not None and sub_owner.id != user.id:
                session.rollback()
                return self._migration_fail(context, _MIGRATION_SUB_TAKEN_DETAIL)

        # 5. Email: switch to the Google email when it differs — unless a
        # third account already holds it (refuse, nothing mutated).
        if email != user.email:
            holder = session.execute(
                select(User).where(User.email == email)
            ).scalar_one_or_none()
            if holder is not None and holder.id != user.id:
                session.rollback()
                return self._migration_fail(context, _MIGRATION_EMAIL_TAKEN_DETAIL)
            user.email = email

        # 6. Apply the conversion. No takeover notification: the admin link
        # is authoritative (the owner redeemed it deliberately).
        user.google_sub = sub
        user.password_hash = None
        user.is_verified = True

        # 7. A conversion is a credential event: kill every live session
        # (refresh rows deleted — gateway AND monolith-bound) and bump
        # token_version so outstanding access tokens die at the gateway
        # within its version-cache bound; this response's fresh pair
        # replaces them.
        session.query(RefreshToken).filter(RefreshToken.user_id == user.id).delete()
        self._bump_token_version(session, user)

        # 8. Redemption IS a sign-in — stamp it like Login/GoogleAuth.
        user.last_login_at = _now()
        logger.info(
            "audit event=google_migration_completed user_id=%s email=%s email_fp=%s",
            user.id,
            mask_email(user.email),
            email_fingerprint(user.email),
        )
        return self._auth_response_for(session, user, password_login_removed=True)

    @staticmethod
    def _generic_register_response() -> auth_pb2.AuthResponse:
        """The ONE response for every successful-looking Register — new and
        duplicate emails alike (fix-register-user-enumeration D1): no tokens,
        no user, nothing an observer could diff."""
        return auth_pb2.AuthResponse()

    @staticmethod
    def _notify_duplicate_registration(email: str) -> None:
        body = (
            "Hello,\n\n"
            "Someone just tried to register a PagePocket account with this email address. "
            "Your existing account was not changed and remains safe.\n\n"
            f"If this was you, simply sign in at {app_base_url()}/login. "
            "If it was not you, no action is needed - you can ignore this message.\n\n"
            "- The PagePocket team\n"
        )
        _queue_throttled_mail("dupreg", email, _DUPLICATE_REGISTRATION_SUBJECT, body)

    def Register(self, request, context):
        # google-only-auth: password signup is disabled server-wide. The
        # refusal is unconditional (before any validation/DB/bcrypt work)
        # and carries one constant detail — nothing about the request body
        # can change it, so there is no enumeration surface.
        if password_auth_disabled():
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(_REGISTER_DISABLED_DETAIL)
            return auth_pb2.AuthResponse()

        email = request.email.strip().lower()
        password = request.password
        name = request.name.strip()

        if not email or not _EMAIL_RE.match(email):
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Invalid email")
            return auth_pb2.AuthResponse()

        if not password or len(password) < 8:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Password must be at least 8 characters")
            return auth_pb2.AuthResponse()

        if not name:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Name is required")
            return auth_pb2.AuthResponse()

        # Timing parity (D2): exactly one bcrypt hash on EVERY path (new,
        # duplicate, concurrent-insert loser), paid before the existence
        # lookup so no branch is cheaper than another.
        password_hash = pwd_context.hash(_bcrypt_truncate(password))

        duplicate = False
        with db_session(self.engine) as session:
            existing = session.execute(select(User).where(User.email == email)).scalar_one_or_none()
            if existing:
                duplicate = True
            else:
                user = User(
                    email=email,
                    password_hash=password_hash,
                    name=name,
                    plan="free",
                    is_verified=False,
                    created_via="password",
                    token_version=1,
                )
                session.add(user)
                try:
                    session.flush()
                except IntegrityError:
                    # A concurrent Register for the same email won the unique
                    # index between our check and the INSERT: identical to
                    # the duplicate path (no 500, no different message).
                    session.rollback()
                    duplicate = True

        if duplicate:
            try:
                self._notify_duplicate_registration(email)
            except Exception as exc:
                logger.warning("duplicate-registration notification failed: %s", exc.__class__.__name__)
        return self._generic_register_response()

    def Login(self, request, context):
        # google-only-auth: password sign-in is disabled server-wide. The
        # refusal fires BEFORE any DB lookup or hash work — no dummy-bcrypt
        # timing oracle, no existence probe; every caller gets the same
        # constant UNAUTHENTICATED detail.
        if password_auth_disabled():
            context.set_code(grpc.StatusCode.UNAUTHENTICATED)
            context.set_details(_LOGIN_DISABLED_DETAIL)
            return auth_pb2.AuthResponse()

        email = request.email.strip().lower()
        password = request.password

        with db_session(self.engine) as session:
            user = session.execute(select(User).where(User.email == email)).scalar_one_or_none()
            # Google-only accounts have a NULL password_hash (easier-auth):
            # they can never password-login and get the SAME generic
            # "invalid credentials" as a wrong password — no enumeration.
            # Every failure path runs exactly ONE bcrypt verify (harden-login-
            # security D6): unknown email / NULL hash verify a dummy hash and
            # discard the result, so timing does not reveal account existence.
            if user is None or not user.password_hash:
                pwd_context.verify(_bcrypt_truncate(password), _DUMMY_HASH)
                password_ok = False
            else:
                password_ok = pwd_context.verify(_bcrypt_truncate(password), user.password_hash)
            if not password_ok:
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details("invalid credentials")
                return auth_pb2.AuthResponse()

            # admin-dashboard D1: a successful password sign-in IS a login —
            # stamp it (the open session commits on exit). Refresh and
            # ChangePassword deliberately never touch this field: token
            # rotation is not a login.
            user.last_login_at = _now()
            return self._auth_response_for(session, user)

    def Verify(self, request, context):
        payload = verify_access_token(request.token)
        if payload is None:
            return auth_pb2.VerifyResponse(valid=False)
        # The plan claim in the JWT is refreshed at issue time, but a user can
        # change plan mid-token. Read the CURRENT plan from the users table so
        # callers (e.g. the monolith cloud binding) always store the real plan;
        # fall back to the token claims if the user row is gone.
        plan = payload.get("plan", "")
        try:
            with db_session(self.engine) as session:
                user = session.execute(
                    select(User).where(User.id == payload["sub"])
                ).scalar_one_or_none()
                if user is not None:
                    # pro-gift-links: an expired gift window falls back to
                    # free before the plan is served (lazy — persisted here,
                    # no sweeper; see _downgrade_expired_pro).
                    _downgrade_expired_pro(user)
                    plan = user.plan
                    # A token stamped with an older token_version was revoked
                    # (logout / password change / takeover). Version-less
                    # legacy tokens are tolerated until they expire (<=1 h).
                    token_ver = payload.get("ver")
                    if token_ver is not None and token_ver != (user.token_version or 1):
                        return auth_pb2.VerifyResponse(valid=False)
        except Exception as exc:
            # DB unavailable — serve the token claims rather than fail Verify.
            logger.warning(
                "Could not read current plan for user %s — serving token claims: %s",
                payload.get("sub"), exc,
            )
        return auth_pb2.VerifyResponse(
            valid=True,
            user_id=payload["sub"],
            email=payload["email"],
            plan=plan,
        )

    def Refresh(self, request, context):
        raw = request.refresh_token
        token_hash = hashlib.sha256(raw.encode()).hexdigest()

        with db_session(self.engine) as session:
            rt = session.execute(
                select(RefreshToken).where(RefreshToken.token_hash == token_hash)
            ).scalar_one_or_none()

            if not rt:
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details("invalid refresh token")
                return auth_pb2.AuthResponse()

            if rt.revoked_at is not None:
                # Reuse detection: revoke all tokens for this user
                session.query(RefreshToken).filter(RefreshToken.user_id == rt.user_id).update(
                    {"revoked_at": datetime.now(UTC)}
                )
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details("refresh token reused")
                return auth_pb2.AuthResponse()

            expires_at = rt.expires_at.replace(tzinfo=None) if rt.expires_at.tzinfo else rt.expires_at
            if expires_at < datetime.now(UTC).replace(tzinfo=None):
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details("refresh token expired")
                return auth_pb2.AuthResponse()

            # Rotation: revoke old, create new (keep row for reuse detection).
            # The claim is a CONDITIONAL update so two concurrent presentations
            # of the same token cannot both rotate it: the row lock serializes
            # them and only the first sees revoked_at IS NULL (rowcount 1).
            # The loser is treated exactly like a replay of a consumed token.
            user_id = rt.user_id
            claimed = session.execute(
                update(RefreshToken)
                .where(RefreshToken.id == rt.id)
                .where(RefreshToken.revoked_at.is_(None))
                .values(revoked_at=datetime.now(UTC))
                .execution_options(synchronize_session=False)
            ).rowcount
            if claimed != 1:
                session.query(RefreshToken).filter(RefreshToken.user_id == user_id).update(
                    {"revoked_at": datetime.now(UTC)}
                )
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details("refresh token reused")
                return auth_pb2.AuthResponse()

            user = session.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
            if user is None:
                # Account deleted while a refresh token was outstanding: the
                # token is already revoked above; answer like any dead token.
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details("invalid refresh token")
                return auth_pb2.AuthResponse()

            return self._auth_response_for(session, user)

    def Logout(self, request, context):
        """Revoke every session for a user (delete all refresh rows) and bump
        token_version so outstanding access tokens stop validating at the
        gateway. The user comes from `user_id`, or — when absent — from the
        refresh token (SHA-256 lookup), so logout works with an expired
        access token (server-side-session-revocation D3/D4)."""
        with db_session(self.engine) as session:
            user_id = request.user_id
            if not user_id and request.refresh_token:
                token_hash = hashlib.sha256(request.refresh_token.encode()).hexdigest()
                rt = session.execute(
                    select(RefreshToken).where(RefreshToken.token_hash == token_hash)
                ).scalar_one_or_none()
                if rt is not None and rt.revoked_at is None:
                    expires_at = rt.expires_at.replace(tzinfo=None) if rt.expires_at.tzinfo else rt.expires_at
                    if expires_at >= datetime.now(UTC).replace(tzinfo=None):
                        user_id = rt.user_id
            if not user_id:
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details("nothing to revoke")
                return common_pb2.StatusResponse(success=False)

            session.query(RefreshToken).filter(RefreshToken.user_id == user_id).delete()
            session.execute(
                update(User)
                .where(User.id == user_id)
                .values(token_version=User.token_version + 1)
                .execution_options(synchronize_session=False)
            )
        return common_pb2.StatusResponse(success=True)

    def ChangePassword(self, request, context):
        """Rotate the password, bump token_version, revoke every refresh
        token, and return a fresh pair for the calling device only (D6)."""
        new_password = request.new_password
        if not new_password or len(new_password) < 8:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Password must be at least 8 characters")
            return auth_pb2.AuthResponse()

        with db_session(self.engine) as session:
            user = session.execute(
                select(User).where(User.id == request.user_id)
            ).scalar_one_or_none()
            if user is None:
                pwd_context.verify(_bcrypt_truncate(request.current_password), _DUMMY_HASH)
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details("invalid credentials")
                return auth_pb2.AuthResponse()
            if not user.password_hash:
                # Google-only account: there is no password to change.
                context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
                context.set_details("account has no password")
                return auth_pb2.AuthResponse()
            if not pwd_context.verify(_bcrypt_truncate(request.current_password), user.password_hash):
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details("invalid credentials")
                return auth_pb2.AuthResponse()

            user.password_hash = pwd_context.hash(_bcrypt_truncate(new_password))
            session.query(RefreshToken).filter(RefreshToken.user_id == user.id).delete()
            self._bump_token_version(session, user)
            return self._auth_response_for(session, user)

    # -- Password reset (forgot-password flow) --------------------------------
    #    Note: unlike ChangePassword, this flow is for callers who lost their
    #    session, so no token pair is ever issued — the user signs in fresh.

    @staticmethod
    def _generic_forgot_response() -> auth_pb2.ForgotPasswordResponse:
        """The ONE response for every successful-looking ForgotPassword —
        known, unknown, throttled and Redis-down emails alike (anti-
        enumeration, mirrors Register's generic AuthResponse)."""
        return auth_pb2.ForgotPasswordResponse(accepted=True)

    def ForgotPassword(self, request, context):
        """Queue a password-reset email for `email` — or look exactly like it did.

        The response is byte-identical for known and unknown addresses (no
        enumeration). The dedicated per-address throttle (10 min, fail-closed)
        runs BEFORE the existence lookup so an unknown probe pays the same
        Redis op as a real request, and the email goes out best-effort on a
        daemon thread like every notification mail. Mail content links
        {PUBLIC_APP_URL}/reset-password?token=...; a Google-only account
        (password_hash NULL) is treated like any other — the token holder
        proved email control, and setting a password for it is safe.

        google-only-auth: when PASSWORD_AUTH_DISABLED is set this becomes a
        pure no-op that STILL answers the generic success — no throttle, no
        DB lookup, no token, no email — so answering (or not answering)
        cannot leak whether an account exists, and no reset tokens can ever
        come into existence while password auth is dead.
        """
        if password_auth_disabled():
            return self._generic_forgot_response()

        email = request.email.strip().lower()
        if not email or not _EMAIL_RE.match(email):
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Invalid email")
            return auth_pb2.ForgotPasswordResponse()

        # Fail-closed throttle first: both paths (known/unknown) pay it, so
        # availability of the throttle never leaks account existence.
        if not _pwreset_throttle_allows(email):
            logger.info("password reset %s skipped (throttled or throttle unavailable)", mask_email(email))
            return self._generic_forgot_response()

        user_id = None
        with db_session(self.engine) as session:
            user = session.execute(select(User).where(User.email == email)).scalar_one_or_none()
            # Read the PK inside the session: db_session commits on exit,
            # expiring every loaded instance.
            user_id = user.id if user is not None else None

        if user_id is None:
            return self._generic_forgot_response()

        token = secrets.token_urlsafe(32)
        if not _pwreset_store_token(token, user_id):
            # Redis unavailable: no token, so no dead-end email either.
            return self._generic_forgot_response()
        _queue_reset_email(email, token)
        logger.info(
            "audit event=password_reset_requested user_id=%s email=%s",
            user_id,
            mask_email(email),
        )
        return self._generic_forgot_response()

    def ResetPassword(self, request, context):
        """Consume a single-use reset token and rotate the password.

        Same password policy (min 8 chars) and bcrypt hashing as
        Register/ChangePassword, and the same session-revocation contract as
        ChangePassword: refresh tokens are deleted and token_version bumped,
        because a reset is an account-recovery event — a stolen session must
        not survive the legitimate owner taking the account back. The token
        is claimed atomically (single-use) and expires after 30 minutes;
        every dead-token mode returns the same UNAUTHENTICATED detail.

        google-only-auth: while PASSWORD_AUTH_DISABLED is set no reset
        tokens can exist (ForgotPassword stopped issuing them), so this
        fails immediately with the same generic dead-token detail — before
        the password policy, Redis or any DB work.
        """
        if password_auth_disabled():
            context.set_code(grpc.StatusCode.UNAUTHENTICATED)
            context.set_details(_RESET_FAIL_DETAIL)
            return auth_pb2.ResetPasswordResponse()

        token = request.token
        new_password = request.new_password
        if not new_password or len(new_password) < 8:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Password must be at least 8 characters")
            return auth_pb2.ResetPasswordResponse()

        user_id = _pwreset_consume_token(token) if token else None
        if not user_id:
            context.set_code(grpc.StatusCode.UNAUTHENTICATED)
            context.set_details(_RESET_FAIL_DETAIL)
            return auth_pb2.ResetPasswordResponse()

        with db_session(self.engine) as session:
            user = session.execute(select(User).where(User.id == user_id)).scalar_one_or_none()
            if user is None:
                # Account deleted while the token was outstanding — the
                # token is already consumed above; answer like any dead token.
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details(_RESET_FAIL_DETAIL)
                return auth_pb2.ResetPasswordResponse()

            user.password_hash = pwd_context.hash(_bcrypt_truncate(new_password))
            session.query(RefreshToken).filter(RefreshToken.user_id == user.id).delete()
            self._bump_token_version(session, user)
        logger.info("audit event=password_reset_completed user_id=%s", user_id)
        return auth_pb2.ResetPasswordResponse(success=True)

    # -- Free-Pro-month gift links (pro-gift-links) --------------------------
    #    UNAUTHENTICATED by design: the raw token IS the credential (256-bit
    #    random, stored SHA-256-hashed, single-use, user-bound, expires 30
    #    days after issue). Redemption activates Pro instantly — no sign-in,
    #    no token pair issued here (the user's next Login/Refresh/Verify
    #    picks the plan up; Verify re-reads it live already).

    def RedeemProGrant(self, request, context):
        """Consume a gift link and activate 30 days of Pro for its user.

        The claim is the same atomic conditional UPDATE as Refresh /
        migration-link redemption: only an unclaimed, unexpired row updates
        (rowcount 1), so two concurrent presentations of the same link
        cannot both win. Every dead-token mode (unknown / expired / already
        consumed / user gone — the link rolled back unconsumed in each)
        answers the ONE constant UNAUTHENTICATED detail. Success stamps
        plan='pro', plan_expires_at=now+30d and returns the user identity
        for the success page.
        """
        token_hash = hashlib.sha256(request.token.encode()).hexdigest()

        with db_session(self.engine) as session:
            # 1. Atomic single-use claim: only an unclaimed, unexpired row
            # updates (rowcount 1); every dead-token mode shares one detail.
            claimed = session.execute(
                update(ProGrantToken)
                .where(ProGrantToken.token_hash == token_hash)
                .where(ProGrantToken.used_at.is_(None))
                .where(ProGrantToken.expires_at > _now())
                .values(used_at=_now())
                .execution_options(synchronize_session=False)
            ).rowcount
            if claimed != 1:
                session.rollback()
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details(_PRO_GRANT_DEAD_DETAIL)
                return auth_pb2.RedeemProGrantResponse()

            # 2. The link's user. Gone (deleted while the link was
            # outstanding): same dead-token detail — and the rollback means
            # the link stayed unconsumed.
            token_user_id = session.execute(
                select(ProGrantToken.user_id).where(ProGrantToken.token_hash == token_hash)
            ).scalar_one_or_none()
            user = (
                session.execute(select(User).where(User.id == token_user_id)).scalar_one_or_none()
                if token_user_id is not None
                else None
            )
            if user is None:
                session.rollback()
                context.set_code(grpc.StatusCode.UNAUTHENTICATED)
                context.set_details(_PRO_GRANT_DEAD_DETAIL)
                return auth_pb2.RedeemProGrantResponse()

            # 3. Activate the window: redemption time + 30 days (UTC). The
            # open session commits on exit; the plan change reaches existing
            # sessions through Verify's live re-read / the next token issue.
            user.plan = "pro"
            user.plan_expires_at = _now() + timedelta(days=_PRO_GRANT_DAYS)
            # Read the response fields INSIDE the session: the commit on
            # exit expires every loaded instance (see _redeem_migration_token
            # for the same pattern).
            user_id, user_email, plan_expires_at = user.id, user.email, user.plan_expires_at

        logger.info(
            "audit event=pro_grant_redeemed user_id=%s email=%s email_fp=%s",
            user_id,
            mask_email(user_email),
            email_fingerprint(user_email),
        )
        return auth_pb2.RedeemProGrantResponse(
            user_id=user_id,
            user_email=user_email,
            plan="pro",
            plan_expires_at=plan_expires_at.isoformat(),
        )

    def GetTokenVersion(self, request, context):
        with db_session(self.engine) as session:
            version = session.execute(
                select(User.token_version).where(User.id == request.user_id)
            ).scalar_one_or_none()
        if version is None:
            context.set_code(grpc.StatusCode.NOT_FOUND)
            context.set_details("user not found")
            return auth_pb2.GetTokenVersionResponse()
        return auth_pb2.GetTokenVersionResponse(version=int(version))
