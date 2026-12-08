"""Shared mTLS channel construction for the PagePocket gRPC clients.

Secure by default: when a service address is configured, all three cert
paths (CA, client key, client cert) must be set and readable — otherwise
startup validation fails and no channel is built. A plaintext channel is
only possible with the explicit local-dev opt-in
``GRPC_ALLOW_INSECURE=true`` (``settings.grpc_allow_insecure``); there is
no silent fallback. All values come from ``app.config.settings`` (env vars
or .env), so the startup validation and the channel always agree.
"""

from __future__ import annotations

import logging
import os
import stat

from app.config import settings

logger = logging.getLogger(__name__)


def _file_mode(path: str) -> str:
    """Octal permission bits of ``path`` for error messages."""
    try:
        return oct(stat.S_IMODE(os.stat(path).st_mode))
    except OSError:
        return "?"


def validate_tls_config(
    service: str, addr: str, ca: str, key: str, cert: str, env_prefix: str
) -> list[str]:
    """Return config errors for one gRPC client (empty list = OK)."""
    if not addr:
        return []  # feature not configured — nothing to validate
    paths = {
        f"{env_prefix}_CA_CERT": ca,
        f"{env_prefix}_CLIENT_KEY": key,
        f"{env_prefix}_CLIENT_CERT": cert,
    }
    if not any(paths.values()) and settings.grpc_allow_insecure:
        logger.warning(
            "%s: GRPC_ALLOW_INSECURE=true — using a PLAINTEXT gRPC channel to %s "
            "(local development only)", service, addr,
        )
        return []
    errors = []
    for env_var, path in paths.items():
        if not path:
            errors.append(
                f"{env_var} is required when {env_prefix}_SERVICE_ADDR is set "
                "(mTLS is mandatory; set GRPC_ALLOW_INSECURE=true only for local dev)"
            )
        elif not os.path.isfile(path):
            errors.append(f"{env_var}={path} does not exist or is not readable")
        else:
            # isfile alone misses permission bits that hide an existing
            # file from the runtime uid (startup-resilience D1): read a
            # byte so the failure surfaces at startup instead of as a
            # lazy PermissionError on the first gRPC call.
            try:
                with open(path, "rb") as f:
                    f.read(1)
            except OSError as exc:
                errors.append(
                    f"{env_var}={path} is not readable by uid {os.geteuid()} "
                    f"(mode {_file_mode(path)}): {exc}"
                )
    return errors


def build_credentials(ca: str, key: str, cert: str):
    """mTLS channel credentials, or None when the cert set is incomplete."""
    import grpc

    if not all(p and os.path.isfile(p) for p in (ca, key, cert)):
        return None
    with open(ca, "rb") as f:
        root_certificates = f.read()
    with open(key, "rb") as f:
        private_key = f.read()
    with open(cert, "rb") as f:
        certificate_chain = f.read()
    return grpc.ssl_channel_credentials(
        root_certificates=root_certificates,
        private_key=private_key,
        certificate_chain=certificate_chain,
    )


def make_channel(service: str, addr: str, ca: str, key: str, cert: str, options):
    """Build the channel: mTLS, or plaintext ONLY with the explicit opt-in.

    Returns None (and logs an error) when certs are missing without the
    opt-in — callers treat that as "service unavailable", never as a
    reason to downgrade to plaintext.
    """
    import grpc

    credentials = build_credentials(ca, key, cert)
    if credentials is not None:
        return grpc.secure_channel(addr, credentials, options=options)
    if settings.grpc_allow_insecure:
        logger.warning(
            "%s: building PLAINTEXT gRPC channel to %s (GRPC_ALLOW_INSECURE=true)",
            service, addr,
        )
        return grpc.insecure_channel(addr, options=options)
    logger.error(
        "%s: mTLS certificates missing/unreadable and GRPC_ALLOW_INSECURE is not "
        "set — refusing to open a plaintext channel to %s", service, addr,
    )
    return None
