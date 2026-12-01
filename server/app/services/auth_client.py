"""Auth service gRPC client for cloud identity binding (3.1).

Verifies a PagePocket access token via ``AuthService.Verify`` and returns
the bound user id + plan. Mirrors ``archive_client.py`` for channel/mTLS
setup: cert paths from app.config.settings, mTLS mandatory (plaintext only
with the explicit GRPC_ALLOW_INSECURE dev opt-in).

Contract note (harden-backend-security-and-ops 2.2/D9): ``VerifyResponse``
gains additive ``plan`` (and owner) fields. The generated stubs in
``pagepocket/shared/proto_generated`` already carry ``plan``; reads here are
defensive (``getattr`` with empty default) so an older stub set degrades to
plan=None instead of failing the binding.
"""

import logging
import os
from dataclasses import dataclass

from app.config import settings
from app.services.grpc_tls import make_channel, validate_tls_config

logger = logging.getLogger(__name__)

_channel = None
_stub = None


@dataclass
class VerifyResult:
    """Result of an AuthService.Verify call."""

    valid: bool
    user_id: str | None = None
    email: str | None = None
    plan: str | None = None
    error: str | None = None


def _get_stub():
    global _channel, _stub
    if _stub is not None:
        return _stub

    import sys

    # Resolve proto_generated directory:
    # 1. PROTO_DIR env var (explicit, used in Docker)
    # 2. Relative path to pagepocket/shared/proto_generated (local dev)
    proto_dir = os.environ.get("PROTO_DIR") or os.path.normpath(
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "pagepocket", "shared", "proto_generated")
    )
    if proto_dir not in sys.path:
        sys.path.insert(0, proto_dir)

    import auth_pb2_grpc

    addr = settings.auth_service_addr
    if not addr:
        return None

    options = [
        ("grpc.max_receive_message_length", 64 * 1024 * 1024),
        ("grpc.max_send_message_length", 64 * 1024 * 1024),
    ]
    # mTLS mandatory; plaintext only with the explicit GRPC_ALLOW_INSECURE
    # dev opt-in (no silent fallback).
    channel = make_channel(
        "auth-service", addr,
        settings.auth_ca_cert, settings.auth_client_key, settings.auth_client_cert,
        options,
    )
    if channel is None:
        return None
    _channel = channel
    _stub = auth_pb2_grpc.AuthServiceStub(channel)
    return _stub


def verify_token(token: str) -> VerifyResult:
    """Verify a PagePocket access token against the auth service.

    Returns:
        VerifyResult with valid=True and the bound user id/plan on success,
        or valid=False (with error details) when the token is rejected or the
        auth service is unreachable.
    """
    stub = _get_stub()
    if stub is None:
        return VerifyResult(valid=False, error="Auth service not configured")

    import auth_pb2

    request = auth_pb2.VerifyRequest(token=token)

    try:
        response = stub.Verify(request, timeout=10)
    except Exception as exc:
        logger.warning("AuthService.Verify failed: %s", exc)
        return VerifyResult(valid=False, error=f"{type(exc).__name__}: {exc}")

    if not response.valid:
        return VerifyResult(valid=False, error="Token rejected by auth service")

    # Defensive reads: additive proto fields are absent in stale stubs.
    user_id = (response.user_id or "").strip() or None
    if user_id is None:
        return VerifyResult(valid=False, error="Verify returned no user id")
    plan = (getattr(response, "plan", "") or "").strip() or None
    email = (getattr(response, "email", "") or "").strip() or None

    return VerifyResult(valid=True, user_id=user_id, email=email, plan=plan)


def is_configured() -> bool:
    """Check if auth service is configured (addr set)."""
    return bool(settings.auth_service_addr)


def validate_config() -> list[str]:
    """Validate auth service config (startup gate). Returns errors.

    When AUTH_SERVICE_ADDR is set, the full mTLS cert set is mandatory
    unless GRPC_ALLOW_INSECURE=true (local dev only).
    """
    return validate_tls_config(
        "auth-service",
        settings.auth_service_addr,
        settings.auth_ca_cert,
        settings.auth_client_key,
        settings.auth_client_cert,
        "AUTH",
    )
