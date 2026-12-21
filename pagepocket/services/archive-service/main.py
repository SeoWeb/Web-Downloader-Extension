"""Archive service entry point."""

import logging
import os
import signal
import sys
import threading
from concurrent import futures

import grpc

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared", "proto_generated"))

# Fail fast BEFORE importing servicer: a clean configuration error
# (deploy-pipeline-hardening D7/3.2 — JWT_SECRET required in production, never
# the dev default) beats a late traceback. archive-service receives the same
# JWT_SECRET as the gateway and auth-service (docker-compose.yml), so it runs
# the same shared check they do.
from config import enforce_startup_config

enforce_startup_config()

import archive_pb2_grpc
from grpc_mtls import require_certs, secure_server_credentials
from logging_config import configure_logging
from models import QuotaReservation
from servicer import ArchiveServicer

log = logging.getLogger(__name__)

# fix-quota-meter-drift D9: in-flight RPCs get this many seconds after
# SIGTERM before the process exits. docker's stop_grace_period on
# archive-service (150s in docker-compose.prod.yml) must stay ABOVE this so
# the SIGKILL never lands mid-drain — reservations still pending after the
# grace period are released before exiting (see drain_and_release).
SHUTDOWN_GRACE_SECONDS = int(os.environ.get("SHUTDOWN_GRACE_SECONDS", "120"))

# fix-quota-meter-drift D6: boot reclaim gate. Default true — the compose
# stacks run a SINGLE archive-service replica, so every ledger row carrying a
# foreign instance_id belongs to a dead process. Set RESERVATION_BOOT_RECLAIM
# to false under multiple replicas and rely on the age-based sweep instead.
_BOOT_RECLAIM_DEFAULT = True

# fix-quota-meter-drift D6: at most this many ledger rows per reclaim pass
# (boot reclaim, shutdown release and the sweeper's default alike).
_RECLAIM_LIMIT = 200

_TRUTHY = ("1", "true", "yes", "on")


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in _TRUTHY


def boot_reclaim(servicer: ArchiveServicer) -> dict | None:
    """Release reservations left behind by OTHER instances, pre-start (D6).

    A crashed/OOM-killed process leaves its pending ledger rows behind; this
    releases them (counters restored, R2 prefixes cleaned) BEFORE any new
    ingest can reserve, turning an OOM leak into a boot-time window instead
    of up to the sweeper's 30-minute staleness horizon. Gated by
    RESERVATION_BOOT_RECLAIM (default true); returns the reclaim summary or
    None when the flag disables it.
    """
    if not _env_flag("RESERVATION_BOOT_RECLAIM", _BOOT_RECLAIM_DEFAULT):
        log.info("Boot reclaim disabled (RESERVATION_BOOT_RECLAIM=false)")
        return None
    summary = servicer.reclaim_reservations(
        QuotaReservation.instance_id != servicer.instance_id,
        limit=_RECLAIM_LIMIT,
    )
    log.info(
        "Boot reclaim summary: released=%d bytes_released=%d errors=%d",
        summary["released"], summary["bytes_released"], len(summary["errors"]),
    )
    return summary


def release_own_reservations(servicer: ArchiveServicer) -> dict:
    """Release THIS instance's still-pending reservations (D9, post-drain).

    Ingests cut off by the drain (still inside the grace period when it
    expires, or past it) hold ledger rows that would otherwise leak: release
    them — counters restored, R2 prefixes cleaned — before the process exits.
    """
    summary = servicer.reclaim_reservations(
        QuotaReservation.instance_id == servicer.instance_id,
        limit=_RECLAIM_LIMIT,
    )
    log.info(
        "Shutdown release summary: released=%d bytes_released=%d errors=%d",
        summary["released"], summary["bytes_released"], len(summary["errors"]),
    )
    return summary


def drain_and_release(server, servicer: ArchiveServicer, grace_seconds: float) -> dict:
    """D9 shutdown sequence: graceful drain, then release the leftovers.

    ``server.stop(grace)`` stops accepting NEW RPCs and gives in-flight ones
    up to ``grace_seconds`` to finish; the returned event blocks until the
    server is fully drained. Reservations still pending afterwards are
    released with R2 cleanup before the caller exits.
    """
    terminated = server.stop(grace=grace_seconds)
    terminated.wait()
    return release_own_reservations(servicer)


def serve():
    configure_logging()
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=10),
        options=[
            ("grpc.max_receive_message_length", 256 * 1024 * 1024),
            ("grpc.max_send_message_length", 256 * 1024 * 1024),
        ],
    )
    servicer = ArchiveServicer()
    archive_pb2_grpc.add_ArchiveServiceServicer_to_server(servicer, server)

    mtls = os.environ.get("MTLS_ENABLED", "false").lower() == "true"
    if mtls:
        require_certs()
        server.add_secure_port("[::]:50052", secure_server_credentials())
    else:
        server.add_insecure_port("[::]:50052")

    # fix-quota-meter-drift D6: BEFORE server.start() — every ledger row
    # carrying a foreign instance_id is a dead process's pending reservation;
    # release it before this process accepts any ingest.
    boot_reclaim(servicer)

    # fix-quota-meter-drift D9: signal-driven shutdown replaces
    # wait_for_termination(). SIGTERM (docker stop / compose restart) or
    # SIGINT (Ctrl-C) stops the server from accepting new RPCs, gives
    # in-flight ingests SHUTDOWN_GRACE_SECONDS to finish, and releases this
    # instance's leftover reservations before exit.
    stop_requested = threading.Event()

    def _request_stop(signum, _frame):
        log.warning(
            "Received signal %s — draining in-flight RPCs (grace %ds)",
            signum, SHUTDOWN_GRACE_SECONDS,
        )
        stop_requested.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    print(f"Archive service starting on :50052 (mTLS={mtls})")
    server.start()

    # Block until a signal arrives: the main-thread Event.wait is
    # interruptible, so the handler above runs and unblocks it.
    stop_requested.wait()
    drain_and_release(server, servicer, SHUTDOWN_GRACE_SECONDS)


if __name__ == "__main__":
    serve()
