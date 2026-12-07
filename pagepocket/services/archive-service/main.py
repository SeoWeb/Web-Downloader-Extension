"""Archive service entry point."""

import os
import sys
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
from servicer import ArchiveServicer


def serve():
    configure_logging()
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=10),
        options=[
            ("grpc.max_receive_message_length", 256 * 1024 * 1024),
            ("grpc.max_send_message_length", 256 * 1024 * 1024),
        ],
    )
    archive_pb2_grpc.add_ArchiveServiceServicer_to_server(ArchiveServicer(), server)

    mtls = os.environ.get("MTLS_ENABLED", "false").lower() == "true"
    if mtls:
        require_certs()
        server.add_secure_port("[::]:50052", secure_server_credentials())
    else:
        server.add_insecure_port("[::]:50052")

    print(f"Archive service starting on :50052 (mTLS={mtls})")
    server.start()
    server.wait_for_termination()


if __name__ == "__main__":
    serve()
