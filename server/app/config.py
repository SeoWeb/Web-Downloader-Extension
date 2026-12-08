from pydantic import model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Server configuration loaded from environment variables or .env file."""

    # Server
    server_host: str = "0.0.0.0"
    server_port: int = 8000

    # MySQL
    # REQUIRED (server-public-launch-hardening D13): no credential default —
    # an unset DSN must fail startup naming the missing setting instead of
    # silently connecting with a built-in root:password credential. The
    # _require_mysql_dsn validator below produces the clear error message.
    mysql_connection_string: str

    # Storage
    storage_root: str = "./storage"

    # Session limits
    max_session_size_mb: int = 1000
    max_html_chunk_size_pct: int = 25  # percentage of max_session_size_mb
    default_retention_days: int = 7
    max_retention_days: int = 30
    min_retention_days: int = 1
    stale_session_timeout_minutes: int = 30
    # Session-creation quota per API key (api-abuse-hardening D5): the
    # concurrency cap counts this client's sessions in scraping/uploading/
    # assembling status; the rolling cap bounds creations per trailing 24h.
    # Both are plan-independent in v1 — pagepocket_plan is null for the
    # (default) unbound population, so gating on it would exempt exactly
    # the anonymous abuser.
    max_active_sessions_per_client: int = 20
    max_sessions_per_client_per_day: int = 200

    # Per-client stored-byte quota (server-storage-quotas D1): usage is the
    # SUM of total_size over the client's non-expired sessions (plus the
    # in-flight upload), enforced at session creation and before each
    # upload is persisted. Refusals are 507 storage_quota_exceeded.
    max_storage_per_client_mb: int = 5120
    # Maximum active-session idle lifetime in HOURS (D4): periodic cleanup
    # marks scraping/uploading sessions whose LAST ACTIVITY (updated_at /
    # newest resource or chunk upload) is older than this as failed. 0
    # disables the rule.
    max_active_session_age_hours: int = 6

    # CORS
    cors_allowed_origins: list[str] = []
    # Regex pattern for chrome-extension:// origins (always enabled)
    cors_extension_origin_regex: str = r"chrome-extension://.*"

    # Request filtering
    filtered_paths: list[str] = [
        "/owa/",
        "/wp-admin/",
        "/.env",
        "/phpmyadmin/",
        "/admin/",
        "/xmlrpc.php",
    ]

    # Resource guards
    disk_cleanup_threshold_pct: int = 80
    # Global disk guard: at/above this storage-volume usage, new sessions
    # and uploads are refused with 507 instead of evicting other tenants'
    # data. 0 disables the guard.
    disk_reject_uploads_threshold_pct: int = 95
    # Global soft limit for NEW sessions only (D3): at/above this storage-
    # volume usage POST /sessions returns 507 storage_soft_limit (+ Retry-
    # After) while uploads to already-active sessions continue until the
    # hard threshold above. Must stay strictly BELOW
    # disk_reject_uploads_threshold_pct whenever both are non-zero —
    # enforced at startup by _validate_disk_threshold_order. 0 disables it.
    disk_soft_limit_new_sessions_pct: int = 85
    docker_mem_limit: str = "1g"

    # Cleanup
    cleanup_interval_hours: int = 1
    # Short retention for never-used clients (D2): rows with no sessions
    # whose last authentication (or creation) is older than this are reaped.
    orphaned_api_key_age_days: int = 7

    # API
    api_version: str = "v1"
    # Interactive API docs (/docs, /redoc, /openapi.json). LOCAL DEVELOPMENT
    # ONLY — secure by default (off); never enable in production.
    docs_enabled: bool = False

    # Cloud archive (PagePocket)
    archive_service_addr: str = ""
    archive_ca_cert: str = ""
    archive_client_key: str = ""
    archive_client_cert: str = ""
    # mTLS is mandatory whenever a gRPC service address is configured: a
    # missing/partial cert set is a startup error (no silent plaintext
    # fallback). Only an explicit local-dev opt-in allows an insecure
    # channel. NEVER set this in production.
    grpc_allow_insecure: bool = False
    # Asset-count cap for cloud push — parity with the gateway's REST ingest
    # MAX_INGEST_ASSETS default (equal defaults carry the parity; the two
    # caps live in different processes with different config systems).
    cloud_max_assets: int = 200

    # PagePocket auth service (cloud identity binding, cloud/link)
    # Empty = binding disabled. docker-compose.yml sets AUTH_SERVICE_ADDR to
    # the compose service name (auth-service:50051) explicitly.
    auth_service_addr: str = ""
    auth_ca_cert: str = ""
    auth_client_key: str = ""
    auth_client_cert: str = ""

    # Resource guards — gzip decompression ceiling per uploaded resource
    # (hard cap, independent of the per-session budget).
    max_resource_inflate_mb: int = 50

    # Registration throttling (7.8)
    # Max distinct registration attempts per extension instance id per day
    # and per client IP per day (burst == limit, refill spread over 24h).
    registration_per_instance_daily_limit: int = 10
    # Daily cap on NEW key creations per client network: IPv4 full address /
    # IPv6 /64 prefix, per trailing 24h, on top of the per-minute limiter.
    # Only successful 201 registrations are charged (re-auth 200 / 409 / 401
    # are free), and the default is generous because shared NAT (offices,
    # schools, CGNAT) puts many legitimate users behind one IPv4.
    registration_per_ip_daily_limit: int = 200
    # Upper bound for the Retry-After hint emitted on a registration 429
    # (D5): the raw refill estimate for the per-instance limiter is
    # hours-scale, which is useless operationally — the client caps its
    # wait on this hint instead (D11 caps it further at 60s client-side).
    registration_retry_after_max_seconds: int = 300
    # Honor X-Forwarded-For for client-IP resolution ONLY when the monolith
    # sits behind a trusted reverse proxy (default: use the peer address).
    trust_proxy: bool = False
    # Deployment mode. "production" arms startup fail-fasts (currently:
    # refuse to boot with trust_proxy off, which silently collapses the
    # per-IP registration limiter into one shared bucket behind nginx).
    # Set by the pagepocket compose overlay; "development" everywhere else.
    environment: str = "development"

    # Upload body caps (D7): unbounded request bodies against the 2 GB
    # oom_kill_disable single-worker container are a one-request OOM, and
    # millions of tiny rows bloat MySQL and slow every aggregate read.
    # Content-text append cap per upload, in MB.
    max_content_text_mb: int = 5
    # Filename-map upload caps: serialized JSON byte size and entry count.
    max_filename_map_bytes: int = 2_000_000
    max_filename_map_entries: int = 20000
    # Per-session resource-row count cap — generous above
    # ``cloud_max_assets`` (which stays cloud-push-only).
    max_resources_per_session: int = 10000

    # Request body caps, enforced by BodySizeLimitMiddleware before any
    # handler runs (Content-Length check + streamed byte count for chunked
    # bodies). Multipart resource uploads stream to disk, so their cap is
    # generous; every other endpoint parses JSON fully in memory.
    max_upload_body_mb: int = 512
    # Kept at 48: the deployed extension (5.1.0.0) sends a whole page in a
    # single request with no size guard (server-client.ts), so pages of
    # 16-32 MB must still fit. Memory is bounded by the large-body ASGI
    # gate (max_concurrent_large_bodies) and the heavy-upload semaphore,
    # not by shrinking this cap.
    max_json_body_mb: int = 48
    # Absolute ceiling for one HTML chunk regardless of the percentage
    # rule below (25% of a 1000 MB session was a 250 MB in-memory JSON
    # string). Must stay below max_json_body_mb (JSON escaping overhead);
    # enforced at startup by _validate_body_caps.
    max_html_chunk_size_cap_mb: int = 32
    # Maximum simultaneous in-flight large request bodies on upload paths
    # (ASGI-level gate, runs BEFORE FastAPI parses the body). A request is
    # "large" when its Content-Length (or, if chunked, unknown length)
    # exceeds large_body_threshold_mb. Excess requests get 503 server_busy.
    max_concurrent_large_bodies: int = 4
    large_body_threshold_mb: int = 1
    large_body_wait_seconds: int = 10

    # Heavy-upload concurrency (D7): one process-wide semaphore bounds the
    # simultaneous gzip-resource / HTML-chunk / large-multipart uploads so
    # worst-case memory fits the container. Acquisition waits at most
    # heavy_upload_wait_seconds, then responds 503 server_busy + Retry-After.
    max_concurrent_heavy_uploads: int = 4
    heavy_upload_wait_seconds: int = 10

    # ── Startup validation ─────────────────────────────────────────────
    # Both validators run when Settings() is instantiated at import time,
    # i.e. before uvicorn serves anything, so misconfiguration kills the
    # process at startup with an error naming the offending setting.

    @model_validator(mode="before")
    @classmethod
    def _require_mysql_dsn(cls, data):
        """Refuse to start without MYSQL_CONNECTION_STRING (D13).

        Runs before field validation so the failure names the setting and
        its format instead of a bare pydantic "Field required".
        """
        values = data if isinstance(data, dict) else {}
        dsn = values.get("mysql_connection_string")
        if not dsn or not str(dsn).strip():
            raise ValueError(
                "MYSQL_CONNECTION_STRING is required but not set — add it to "
                "server/.env or the environment, e.g. "
                "mysql+aiomysql://<user>:<password>@<host>:3306/<database>"
            )
        return data

    @model_validator(mode="after")
    def _validate_disk_threshold_order(self):
        """The new-session soft limit must sit below the hard threshold.

        server-storage-quotas › Global soft limit for new sessions: when
        both guards are enabled (non-zero), refusing new work must happen
        before uploads start failing.
        """
        if (
            self.disk_soft_limit_new_sessions_pct > 0
            and self.disk_reject_uploads_threshold_pct > 0
            and self.disk_soft_limit_new_sessions_pct
            >= self.disk_reject_uploads_threshold_pct
        ):
            raise ValueError(
                f"disk_soft_limit_new_sessions_pct "
                f"({self.disk_soft_limit_new_sessions_pct}) must be lower "
                f"than disk_reject_uploads_threshold_pct "
                f"({self.disk_reject_uploads_threshold_pct}) when both "
                f"guards are enabled (0 disables a guard)"
            )
        return self

    @model_validator(mode="after")
    def _validate_body_caps(self):
        """The HTML chunk cap must stay below the JSON body cap."""
        if self.max_html_chunk_size_cap_mb >= self.max_json_body_mb:
            raise ValueError(
                f"max_html_chunk_size_cap_mb ({self.max_html_chunk_size_cap_mb}) "
                f"must be lower than max_json_body_mb ({self.max_json_body_mb}) "
                f"(JSON escaping overhead)"
            )
        return self

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
    }

    @property
    def max_html_chunk_size_mb(self) -> int:
        """Maximum HTML chunk size in MB.

        ``max_html_chunk_size_pct`` of the session size, capped at
        ``max_html_chunk_size_cap_mb``.
        """
        pct_based = self.max_session_size_mb * self.max_html_chunk_size_pct // 100
        return max(1, min(pct_based, self.max_html_chunk_size_cap_mb))


settings = Settings()
