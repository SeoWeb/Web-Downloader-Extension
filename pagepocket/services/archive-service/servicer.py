"""Archive service gRPC servicer implementation."""

import json
import logging
import os
import posixpath
import re
import shutil
import sys
import tempfile
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta

import grpc
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared", "proto_generated"))

import archive_pb2
import archive_pb2_grpc
import common_pb2
import library_pb2
import library_pb2_grpc
import search_pb2
import search_pb2_grpc
import share_pb2
import share_pb2_grpc
from cache import cache_delete, cache_get, cache_invalidate_pattern, cache_set
from cache_config import (
    TTL_MEDIUM,
    TTL_SHORT,
    key_page,
    key_pages_list,
    pattern_pages,
)
from content_types import IMAGE_EXTENSIONS, content_type_for_path
from db import db_session, get_engine
from grpc_pool import get_stub
from ingest_budget import INGEST_BUDGET, WAIT_LOG_THRESHOLD_SECONDS, AdmissionTimeout
from models import PLAN_LIMITS, TITLE_MAX_CHARS, Page, QuotaReservation, UserQuota
from page_processor import sanitise_and_rewrite
from quota import (
    RESERVATION_EXPIRED,
    confirm_quota,
    release_reservation,
    reserve_quota,
)
from r2_client import R2Client
from text_utils import truncate_utf8

logger = logging.getLogger(__name__)

# Search-index delivery retry budget at ingest time (3.8). Failures beyond
# this leave the row's search_indexed=False for RetryPendingIndexing.
_INDEX_RETRY_BACKOFF_SECONDS = (0.5, 2.0)

# Explicit deadline for EVERY outbound service-to-service call (2.9): a wedged
# upstream must fail with DEADLINE_EXCEEDED instead of freezing a worker.
_RPC_TIMEOUT_SECONDS = 30.0

# MEDIUMTEXT byte limit with headroom (2.5/D7) — truncation is byte-safe via
# shared text_utils.truncate_utf8, never a character slice.
_SEARCH_BODY_LIMIT_BYTES = 16 * 1024 * 1024 - 4096

# extension_job_id guard (2.1, defense in depth — the gateway validates too):
# 1-36 characters of UUID/address-safe charset, matching the String(36) column.
_EXTENSION_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,36}$")

# url guard (fix-quota-meter-drift D2): the url column is TEXT — at most
# 65,535 bytes. A longer URL is rejected before the reserve, never truncated
# (the URL is identity data), so a column-overflow DataError can never happen
# mid-ingest and leak the reservation.
_URL_MAX_BYTES = 65_535

# R2 upload parallelism (fix-quota-meter-drift D8): eight uploader threads
# each pinned a payload copy in RAM during a large ingest; four is plenty for
# upload throughput and halves that footprint. Env-configurable so prod can
# tune it without a code change (same pattern as main.py's SHUTDOWN_GRACE_SECONDS).
_R2_UPLOAD_CONCURRENCY = int(os.environ.get("R2_UPLOAD_CONCURRENCY", "4"))

# Orphan sweep defaults (5.9).
_ORPHAN_GRACE_PERIOD_SECONDS = 7 * 24 * 3600
_ORPHAN_SCAN_BATCH = 500

# Stale-reservation sweeper defaults (fix-quota-meter-drift D6): 1800 s is
# three times the 600 s ingest deadline, so a slow-but-live ingest is only
# swept after its client deadline has long passed — and a live ingest whose
# row was swept anyway hits the rowcount == 0 abort (never corrupt counters).
_SWEEP_STALE_DEFAULT_SECONDS = 1800
_SWEEP_STALE_DEFAULT_LIMIT = 200

# Ledger reclaim pass bound (fix-quota-meter-drift D6): boot reclaim, the
# shutdown release and the sweeper each release at most this many rows per
# pass; leftovers wait for the next pass (the sweeper re-runs every 300 s).
_RECLAIM_DEFAULT_LIMIT = 200

# Page ZIP export (add-page-export-zip, D3): the ZIP is assembled into a
# SpooledTemporaryFile that spills to disk past the RAM threshold, then
# streamed back in chunks well under gRPC's 4 MB default message cap.
_EXPORT_SPOOL_MAX_BYTES = 64 * 1024 * 1024
_EXPORT_CHUNK_BYTES = 512 * 1024
_EXPORT_ZIP_COMPRESS_LEVEL = 6  # DEFLATE level 6 (matches monolith zip_assembler)

# Text-native downloads (D1/D4): supported content formats in canonical order
# (html first), and each format's R2 object name + pinned content type.
_CONTENT_FORMATS = ("html", "markdown", "text")
_CONTENT_OBJECTS = {
    "html": ("index.html", "text/html; charset=utf-8"),
    "markdown": ("index.md", "text/markdown; charset=utf-8"),
    "text": ("index.txt", "text/plain; charset=utf-8"),
}

# Gallery pages (gallery-lightbox): the monolith's images-only cloud push
# (zip_assembler._gallery_title) marks the page row with one of these title
# shapes; the lightbox flags them so the viewer can open straight into the
# gallery layout.
_GALLERY_TITLE = "Image Gallery"
_GALLERY_TITLE_SUFFIX = " — Image Gallery"  # em-dash U+2014, set by the push


def _is_image_gallery_title(title: str | None) -> bool:
    """True iff the page row's title marks an images-only gallery push."""
    if not title:
        return False
    return title == _GALLERY_TITLE or title.endswith(_GALLERY_TITLE_SUFFIX)


def _classify_r2_error(exc: Exception) -> grpc.StatusCode:
    """Classify an R2/S3 exception into a gRPC status (2.13, design note f).

    Missing-object errors (NoSuchKey / 404) map to NOT_FOUND, so the gateway's
    assets/ fallback fires only for genuine 404s. Overload/throttling
    (SlowDown / 503 / ServiceUnavailable) maps to UNAVAILABLE so clients get
    the 503 + Retry-After path instead of "file not found" during rate-limit
    storms. Everything else is INTERNAL.
    """
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error_code = str(response.get("Error", {}).get("Code", "")).lower()
        http_status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if error_code in ("nosuchkey", "404", "notfound") or http_status == 404:
            return grpc.StatusCode.NOT_FOUND
        if error_code in ("slowdown", "serviceunavailable", "503", "503 slow down") or (
            isinstance(http_status, int) and http_status == 503
        ):
            return grpc.StatusCode.UNAVAILABLE

    blob = f"{type(exc).__name__} {exc}".lower()
    if "nosuchkey" in blob or "not found" in blob or "404" in blob:
        return grpc.StatusCode.NOT_FOUND
    if (
        "slowdown" in blob
        or "503" in blob
        or "serviceunavailable" in blob
        or "service unavailable" in blob
    ):
        return grpc.StatusCode.UNAVAILABLE
    return grpc.StatusCode.INTERNAL


def _normalize_archive_rel_path(file_path: str) -> str | None:
    """Normalize a page-relative archive path; None when it must be rejected.

    Security (2.8): the path is normalized and anything that escapes the
    page's archive root is invalid — any '..' segment or an absolute path,
    regardless of the object store's flat namespace. A leading '../' slips
    past a naive substring check, hence the segment check. Shared by
    GetArchiveFile (request validation) and ExportPage (every object read /
    ZIP entry name).
    """
    if not file_path:
        return None
    normalized = posixpath.normpath(file_path)
    segments = normalized.split("/")
    if (
        normalized.startswith("/")
        or file_path.startswith("/")
        or normalized == ".."
        or any(seg == ".." for seg in segments)
    ):
        return None
    return normalized


def _get_search_stub():
    addr = os.environ.get("SEARCH_SERVICE_ADDR")
    if not addr:
        return None
    # Memoized channel+stub (2.10/D7) — no per-call channel teardown.
    return get_stub(addr, search_pb2_grpc.SearchServiceStub)


def _get_library_stub():
    addr = os.environ.get("LIBRARY_SERVICE_ADDR")
    if not addr:
        return None
    return get_stub(addr, library_pb2_grpc.LibraryServiceStub)


def _get_share_stub():
    addr = os.environ.get("SHARE_SERVICE_ADDR")
    if not addr:
        return None
    return get_stub(addr, share_pb2_grpc.ShareServiceStub)


def _page_to_dict(p):
    # r2_key deliberately omitted (5.1): the storage key is internal and no
    # longer part of the PageResponse contract (field 6 reserved).
    return {
        "id": p.id,
        "user_id": p.user_id,
        "url": p.url,
        "title": p.title,
        "preview_text": p.preview_text or "",
        "size_bytes": p.size_bytes,
        "extension_job_id": p.extension_job_id or "",
        "archived_at": p.archived_at.isoformat(),
    }


def _dict_to_page_response(d):
    # Filter to the message's real fields: cache entries written before the
    # r2_key removal (5.1) still carry the key and must degrade gracefully
    # instead of raising on an unknown keyword. Pages manifest entries are
    # plain dicts in the JSON cache (D7) — converted to PageSummary here; a
    # cache entry written before pages existed has no key and yields an
    # empty list (legacy pages read as before).
    fields = archive_pb2.PageResponse.DESCRIPTOR.fields_by_name
    kwargs = {k: v for k, v in d.items() if k in fields}
    if kwargs.get("pages"):
        kwargs["pages"] = [
            entry if isinstance(entry, archive_pb2.PageSummary)
            else archive_pb2.PageSummary(**entry)
            for entry in kwargs["pages"]
        ]
    return archive_pb2.PageResponse(**kwargs)


def _collect_content_documents(request, context):
    """Normalize html_content + content_documents into ordered documents.

    Text-native downloads (D1/D4): returns an ordered list of unique-format
    ``(content_format, data)`` tuples — html_content first (primary document),
    then content_documents entries in request order. Returns None (after
    setting INVALID_ARGUMENT, the same error style as the extension_job_id
    guard) when the request carries no content document at all or an unknown
    content_format. Entries with an empty payload are skipped: they would
    store an empty object and count nothing toward size_bytes.
    """
    documents: list[tuple[str, bytes]] = []
    if request.html_content:
        documents.append(("html", request.html_content))
    for doc in request.content_documents:
        if doc.content_format not in _CONTENT_FORMATS:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(
                "content_format must be one of: " + ", ".join(_CONTENT_FORMATS)
            )
            return None
        if not doc.data or any(fmt == doc.content_format for fmt, _ in documents):
            continue  # empty payload / duplicate format — nothing new to store
        documents.append((doc.content_format, doc.data))

    if not documents:
        # A page requires at least one content document (spec "Empty content
        # rejected") — the same INVALID_ARGUMENT path as other invalid input.
        context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
        context.set_details(
            "Ingest requires html_content or at least one content_documents entry"
        )
        return None
    return documents


def _collect_page_documents(request, context):
    """Validate the additive ``pages`` field (multipage-download-fixes D7).

    Returns a list of normalized ``archive_pb2.PageDocument`` entries, or
    None (after setting INVALID_ARGUMENT) when any path fails the shared
    archive-path hardening (_normalize_archive_rel_path — empty, absolute,
    or traversal paths are rejected exactly like GetArchiveFile input; the
    same "Archive file path hardening" rules apply). Entries with an empty
    payload are skipped (nothing to store, nothing to count); a repeated
    normalized path keeps the LAST payload — mirroring the R2 overwrite the
    duplicate upload would produce — with a single manifest entry.
    """
    by_path: dict[str, archive_pb2.PageDocument] = {}
    for page_doc in request.pages:
        normalized = _normalize_archive_rel_path(page_doc.path)
        if normalized is None:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(
                "pages path must be a non-empty page-relative path without "
                "a leading '/' or '..' segments"
            )
            return None
        if not page_doc.data:
            continue  # empty payload — nothing new to store
        by_path[normalized] = archive_pb2.PageDocument(
            path=normalized,
            title=page_doc.title,
            url=page_doc.url,
            content_format=page_doc.content_format,
            data=page_doc.data,
        )
    return list(by_path.values())


def _text_document_extract(data: bytes) -> tuple[str, str]:
    """Preview + body text for pages without HTML (D4): the text document
    itself. Search/preview quality mirrors the HTML extraction path (preview
    is the first 500 characters of the body text)."""
    body_text = data.decode("utf-8", errors="replace")
    return body_text[:500], body_text


def _fit_title(title: str) -> str:
    """Fit a request-derived title to the pages.title column (D2).

    Strips surrounding whitespace and truncates to TITLE_MAX_CHARS characters
    (String(500) counts characters on utf8mb4, not bytes), appending an
    ellipsis only when something was cut. The single fitted value is stored in
    the pages row, in meta.json, and sent to SearchService.IndexPage so all
    three agree.
    """
    fitted = (title or "").strip()
    if len(fitted) > TITLE_MAX_CHARS:
        return fitted[: TITLE_MAX_CHARS - 1] + "…"
    return fitted


def _admission_wait_for(context, default_wait: float) -> float:
    """Ingest-admission wait cap for one RPC (fix-quota-meter-drift D8).

    The configured ``INGEST_ADMISSION_WAIT_SECONDS`` capped by the RPC's
    remaining deadline (``context.time_remaining()``), whichever is SMALLER —
    an admission wait must never outlive the client's own deadline. A context
    without a usable ``time_remaining()`` (unit-test fakes, no deadline) gets
    the configured default.
    """
    wait = default_wait
    time_remaining = getattr(context, "time_remaining", None)
    if callable(time_remaining):
        try:
            remaining = time_remaining()
        except Exception:  # a broken context must not fail the ingest
            remaining = None
        if isinstance(remaining, (int, float)) and not isinstance(remaining, bool):
            # 0 or a negative remaining deadline means the RPC is already
            # past its deadline — wait 0, so a busy budget fails fast.
            wait = min(wait, max(0.0, float(remaining)))
    return wait


def _content_formats_from_meta(meta: dict | None, r2_key: str) -> list[str]:
    """Stored formats for one page (text-native-downloads D1/D4).

    Canonical order html → markdown → text, unknown entries dropped. Falls
    back to the page's primary object name when meta.json is missing/
    unreadable/pre-format — every page stored before text-native downloads is
    an HTML page, and a text-only page's r2_key points at its text object.
    """
    stored = (meta or {}).get("content_formats") or []
    formats = [fmt for fmt in _CONTENT_FORMATS if fmt in stored]
    if formats:
        return formats
    primary = (r2_key or "").rsplit("/", 1)[-1]
    for fmt, (object_name, _content_type) in _CONTENT_OBJECTS.items():
        if primary == object_name:
            return [fmt]
    return ["html"]


def _pages_manifest_from_meta(meta: dict | None) -> list[dict]:
    """Pages manifest entries for one page (multipage-download-fixes D7).

    Returns plain dicts (path/title/url/content_format): the JSON cache
    stores them as-is and _dict_to_page_response converts them to PageSummary.
    Tolerant by design — a legacy page has no manifest (empty list), and
    malformed entries or paths failing the shared hardening are skipped
    rather than failing the page read.
    """
    entries = (meta or {}).get("pages") or []
    if not isinstance(entries, list):
        return []
    summaries: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = _normalize_archive_rel_path(str(entry.get("path") or ""))
        if path is None:
            continue  # unsafe/empty path in a stored manifest — never surface
        summaries.append({
            "path": path,
            "title": str(entry.get("title") or ""),
            "url": str(entry.get("url") or ""),
            "content_format": str(entry.get("content_format") or ""),
        })
    return summaries


class ArchiveServicer(archive_pb2_grpc.ArchiveServiceServicer):
    def __init__(self):
        self.engine = get_engine()
        self.r2 = R2Client()
        # fix-quota-meter-drift D6/D9: identity of THIS process, stamped on
        # every reservation row it creates. Boot reclaim releases rows whose
        # instance_id differs (left by a crashed/replaced process); the
        # shutdown release targets rows carrying this instance's id.
        self.instance_id = str(uuid.uuid4())
        # fix-quota-meter-drift D8: the process-wide ingest memory budget
        # (a byte semaphore shared by every handler thread). Tests replace
        # it per-instance by assigning this attribute.
        self.ingest_budget = INGEST_BUDGET

    def _index_page_with_retry(self, stub, *, page_id, user_id, url, title, body_text):
        """Deliver one page to the search service with bounded retries.

        Returns True once IndexPage succeeds. Backoff sleeps between attempts;
        the final failure is logged loudly and reflected by the caller (the
        row's durable search_indexed=False pending flag).
        """
        req = search_pb2.IndexPageRequest(
            page_id=page_id,
            user_id=user_id,
            url=url,
            title=title,
            # Byte-safe truncation (2.5/D7): a character slice overflows the
            # MEDIUMTEXT byte limit for CJK text and can split a multi-byte
            # sequence ("Data too long" → permanent preview-only index).
            body_text=truncate_utf8(body_text, _SEARCH_BODY_LIMIT_BYTES),
        )
        for attempt in range(len(_INDEX_RETRY_BACKOFF_SECONDS) + 1):
            try:
                stub.IndexPage(req, timeout=_RPC_TIMEOUT_SECONDS)
                return True
            except grpc.RpcError as exc:
                if attempt < len(_INDEX_RETRY_BACKOFF_SECONDS):
                    logger.warning(
                        "IndexPage attempt %d failed for page %s: %s — retrying",
                        attempt + 1, page_id, exc,
                    )
                    time.sleep(_INDEX_RETRY_BACKOFF_SECONDS[attempt])
                else:
                    logger.error(
                        "IndexPage failed permanently for page %s after %d attempts: %s "
                        "(pending re-index via RetryPendingIndexing)",
                        page_id, attempt + 1, exc,
                    )
            except Exception as exc:  # transport-level errors must not kill ingest
                logger.error(
                    "IndexPage raised for page %s: %s (pending re-index via RetryPendingIndexing)",
                    page_id, exc,
                )
                return False
        return False

    def _cleanup_failed_ingest(self, prefix: str) -> None:
        """Best-effort R2 cleanup for a failed ingest attempt (2.9).

        Never raises: cleanup failure is logged with the orphaned prefix and
        the prefix stays eligible for SweepOrphanR2Objects.
        """
        try:
            self.r2.delete_prefix(prefix)
            logger.info("Cleaned up R2 prefix %s after failed ingest", prefix)
        except Exception as exc:
            logger.error(
                "Failed to clean up R2 prefix %s after failed ingest "
                "(eligible for orphan sweep): %s", prefix, exc,
            )

    def _release_reservation(
        self, user_id: str, request_size: int, reservation_id: str = "",
    ) -> None:
        """Best-effort release of a quota reservation (2.14). Never raises.

        fix-quota-meter-drift D3: the release runs through the reservation
        ledger (quota.release_reservation) — the counters are decremented by
        the amounts stored in the ledger row, only when its DELETE removed a
        row, so this can never double-decrement and is a no-op for an
        already-confirmed reservation.

        A failed release must stay visible (fix-quota-meter-drift D11): it is
        logged at ERROR with the literal ``quota_refund_failed`` marker, the
        reservation id (= the ingest's page id), the 8-char user-id prefix,
        and the byte amount. The exception is still swallowed — the ingest
        continues its abort path — and because the ledger row survives a
        failed release, the sweeper/boot reclaim retries it: a refund failure
        is now self-healing rather than permanent. ``user_id`` and
        ``request_size`` are for that failure log only.
        """
        try:
            with db_session(self.engine) as session:
                release_reservation(session, reservation_id)
        except Exception as exc:
            logger.error(
                "quota_refund_failed: release of reservation %s "
                "(user %s, %d bytes) failed: %s",
                reservation_id, user_id[:8], request_size, exc,
            )

    def reclaim_reservations(self, predicate, limit: int = _RECLAIM_DEFAULT_LIMIT) -> dict:
        """Release pending reservations matching ``predicate`` (D6/D9).

        One function serves boot reclaim (``QuotaReservation.instance_id !=
        self.instance_id`` — rows left by a crashed/replaced process), the
        shutdown release (``instance_id == self.instance_id`` — ingests cut
        off by the drain) and the stale-reservation sweeper
        (``created_at < cutoff``). ``predicate`` is a SQLAlchemy criterion
        over QuotaReservation; rows are released oldest first, at most
        ``limit`` per pass.

        Each row is released in its OWN transaction via quota.
        release_reservation (idempotent — amounts come from the ledger row)
        and its R2 prefix ``{user_id}/{id}/`` is then deleted best-effort:
        no pages row can exist for a pending reservation (confirm deletes
        the ledger row in the page-insert transaction), so the cleanup can
        never destroy a live page. One row's failure never stops the reclaim
        (D11): the error is collected, the ledger row survives and a later
        pass retries it.

        Returns ``{"released", "bytes_released", "errors"}``.
        """
        with db_session(self.engine) as session:
            rows = session.execute(
                select(QuotaReservation)
                .where(predicate)
                .order_by(QuotaReservation.created_at.asc())
                .limit(limit)
            ).scalars().all()
            # Read before the session closes (commit expires instances).
            candidates = [(r.id, r.user_id, r.bytes, r.created_at) for r in rows]

        now = datetime.now(UTC).replace(tzinfo=None)
        released = 0
        bytes_released = 0
        errors: list[str] = []
        for reservation_id, user_id, row_bytes, created_at in candidates:
            try:
                with db_session(self.engine) as session:
                    released_bytes = release_reservation(session, reservation_id)
            except Exception as exc:
                errors.append(f"{reservation_id}: {exc}")
                logger.error(
                    "quota_refund_failed: release of reservation %s "
                    "(user %s, %d bytes) failed: %s",
                    reservation_id, user_id[:8], row_bytes, exc,
                )
                continue
            if released_bytes is None:
                continue  # raced a confirm/release — already handled (D3)
            released += 1
            bytes_released += released_bytes
            logger.warning(
                "quota_reservation_swept: reservation %s (user %s) released, "
                "%d bytes, age %.0fs",
                reservation_id, user_id[:8], released_bytes,
                max(0.0, (now - created_at).total_seconds()),
            )
            # Best-effort R2 cleanup — a failure only leaves the prefix
            # eligible for SweepOrphanR2Objects (logged, never fatal).
            self._cleanup_failed_ingest(f"{user_id}/{reservation_id}/")

        return {
            "released": released,
            "bytes_released": bytes_released,
            "errors": errors,
        }

    def _handle_ingest_race(
        self, exc, *, user_id, extension_job_id, prefix, request_size,
        reservation_id="",
    ):
        """Lost the (user_id, extension_job_id) unique-index race (2.1/D5).

        A concurrent ingest of the same job committed its page row first, so
        this attempt's insert failed at flush/commit. Roll back, re-select the
        winner, release this attempt's now-dead reservation, clean up its
        just-uploaded R2 prefix, and return an idempotent success carrying the
        winner's page_id — never gRPC UNKNOWN/HTTP 500, never a duplicate row.
        """
        winner_id = None
        if extension_job_id:
            with db_session(self.engine) as session:
                row = session.execute(
                    select(Page).where(
                        Page.extension_job_id == extension_job_id,
                        Page.user_id == user_id,
                    )
                ).scalar_one_or_none()
                if row is not None:
                    winner_id = row.id  # read before the session closes

        # This attempt is dead either way: release its reservation and clean
        # up its uploaded prefix (both best-effort, sweep-eligible on failure).
        self._release_reservation(user_id, request_size, reservation_id=reservation_id)
        self._cleanup_failed_ingest(prefix)

        if winner_id is None:
            raise exc  # not the idempotency race — surface the real error

        cache_invalidate_pattern(pattern_pages(user_id))
        logger.info(
            "Ingest race for job %s (user %s): converged on existing page %s",
            extension_job_id, user_id, winner_id,
        )
        return archive_pb2.IngestPageResponse(success=True, page_id=winner_id)

    def IngestPage(self, request, context):
        user_id = request.user_id
        extension_job_id = request.extension_job_id
        plan = request.plan or "free"  # deprecated-but-honored (5.2)

        # Service-side guard (2.1, defense in depth — the gateway also
        # validates): a malformed job id must be INVALID_ARGUMENT, never a
        # column-overflow 500.
        if extension_job_id and not _EXTENSION_JOB_ID_RE.fullmatch(extension_job_id):
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(
                "extension_job_id must be 1-36 characters of [A-Za-z0-9._:-]"
            )
            return archive_pb2.IngestPageResponse()

        # Over-long URL guard (D2): the url column is TEXT — at most 65,535
        # bytes. The URL is identity data, so it is rejected rather than
        # truncated, BEFORE anything is reserved or uploaded: a pathological
        # url is INVALID_ARGUMENT (same error style as the job-id guard),
        # never a column-overflow DataError mid-ingest that leaks the
        # reservation.
        if len(request.url.encode("utf-8")) > _URL_MAX_BYTES:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(
                f"url must be at most {_URL_MAX_BYTES} UTF-8 bytes"
            )
            return archive_pb2.IngestPageResponse()

        # Text-native downloads (D4): the request must carry at least one
        # content document (html_content or content_documents). Checked before
        # anything is reserved or uploaded, with the same INVALID_ARGUMENT
        # error style as the extension_job_id guard above.
        documents = _collect_content_documents(request, context)
        if documents is None:
            return archive_pb2.IngestPageResponse()

        # Multipage downloads (D7): optional per-page documents, validated
        # with the same archive-path hardening as every read-side path,
        # before anything is reserved or uploaded.
        pages = _collect_page_documents(request, context)
        if pages is None:
            return archive_pb2.IngestPageResponse()

        html_data = next((data for fmt, data in documents if fmt == "html"), None)

        # Title resolution moved into the refunding envelope below
        # (fix-quota-meter-drift D8): the <title> fallback now comes from the
        # SINGLE sanitise-and-rewrite parse instead of a separate
        # BeautifulSoup pass over the (possibly very large) HTML document.
        # The fallback chain is unchanged: caller title → HTML <title> → url.

        # Build asset map and calculate size. D9 (size/meter honesty): every
        # stored content document and every asset counts toward size_bytes —
        # and every per-page document too (D7 quota honesty).
        page_id = str(uuid.uuid4())
        asset_map = {}
        total_size = sum(len(data) for _fmt, data in documents)
        total_size += sum(len(p.data) for p in pages)

        for asset in request.assets:
            asset_map[asset.filename] = f"assets/{asset.filename}"
            total_size += len(asset.data)

        # Byte-budget admission gate (fix-quota-meter-drift D8): acquire
        # min(total_size, budget) BEFORE the quota reserve, so no reservation
        # (and no ledger row) is held while waiting and the quota counters
        # are untouched when admission fails. total_size comes from the
        # payload field sums above — NEVER request.ByteSize(), which on a
        # ~150 MB upb message does a serialization-like pass transiently
        # allocating ~2x the payload (3.1 benchmark). A single ingest larger
        # than the budget acquires the whole budget and runs alone.
        try:
            admission = self.ingest_budget.acquire(
                total_size,
                wait_seconds=_admission_wait_for(
                    context, self.ingest_budget.wait_seconds
                ),
            )
        except AdmissionTimeout as exc:
            logger.warning(
                "ingest admission timed out: user %s requested %d bytes with "
                "%d/%d budget bytes held; %.1fs wait cap exhausted — returning "
                "retryable UNAVAILABLE (quota counters untouched)",
                user_id[:8], total_size, self.ingest_budget.held_bytes,
                self.ingest_budget.budget_bytes, exc.waited_seconds,
            )
            context.set_code(grpc.StatusCode.UNAVAILABLE)
            context.set_details(
                f"ingest memory budget busy after {exc.waited_seconds:.0f}s; retry"
            )
            return archive_pb2.IngestPageResponse()
        if admission.waited_seconds > WAIT_LOG_THRESHOLD_SECONDS:
            logger.warning(
                "ingest admission waited %.1fs for the memory budget "
                "(user %s, %d bytes granted of %d budget)",
                admission.waited_seconds, user_id[:8],
                admission.granted_bytes, self.ingest_budget.budget_bytes,
            )

        prefix = f"{user_id}/{page_id}"
        # Everything from here to the end of the handler — reserve, upload,
        # confirm, indexing, every early return and abort — releases the
        # admission grant when it ends (D8).
        try:
            # Quota reserve in a SHORT transaction (2.14): replay check + check
            # and increment of both counters + the reservation ledger row
            # (fix-quota-meter-drift D3 — same transaction, same FOR UPDATE
            # lock), committed immediately — the lock is released before any R2
            # upload, so overlapping ingests never hit the 50 s lock-wait timeout
            # (design note e). The ledger row is keyed by this ingest's page_id
            # and stamped with this process's instance id (D6/D9 reclaim keys).
            with db_session(self.engine) as session:
                # Idempotency check — scoped to THIS user (2.6): the same job id
                # from a different user is a brand-new ingest, never a replay.
                if extension_job_id:
                    existing = session.execute(
                        select(Page).where(
                            Page.extension_job_id == extension_job_id,
                            Page.user_id == user_id,
                        )
                    ).scalar_one_or_none()
                    if existing:
                        return archive_pb2.IngestPageResponse(success=True, page_id=existing.id)

                error = reserve_quota(
                    session,
                    user_id,
                    plan,
                    total_size,
                    reservation_id=page_id,
                    job_id=extension_job_id or None,
                    instance_id=self.instance_id,
                )
                if error:
                    context.set_code(grpc.StatusCode.RESOURCE_EXHAUSTED)
                    context.set_details(error)
                    return archive_pb2.IngestPageResponse()

            # D1 (fix-quota-meter-drift): ONE refunding envelope around everything
            # after the reserve commit — sanitise/extract, R2 uploads, meta.json,
            # confirm+insert, and the post-commit indexing below. Any exception
            # other than the idempotency-race IntegrityError releases the
            # reservation and best-effort cleans up the attempt's R2 prefix before
            # the error is surfaced, so no failure path can leak the reservation.
            over_quota_error = None
            finalised = False  # True only once the confirm transaction commits
            try:
                # Sanitise and rewrite the HTML document ONLY (D4): text documents
                # are stored verbatim — never sanitized, never asset-rewritten.
                # D8: this is now the ONLY parse — it also yields the <title>
                # fallback (replacing the separate BeautifulSoup pass this
                # method used to start with) and decomposes its lxml tree
                # before the upload phase begins.
                title_fallback = None
                if html_data is not None:
                    rewritten_html, title_fallback, preview_text, body_text = (
                        sanitise_and_rewrite(html_data, asset_map)
                    )
                else:
                    rewritten_html = None
                    # Search/preview text derives from the text document itself (D4).
                    preview_text, body_text = _text_document_extract(documents[0][1])

                # Title fallback chain — unchanged order: caller title → HTML
                # <title> → url — with the <title> from the single sanitise
                # parse (D8). title_fallback is None when the document has no
                # title text (URL fallback); a whitespace-only <title> stays
                # "" exactly as the separate parse produced it.
                if request.title:
                    title = request.title
                elif title_fallback is not None:
                    title = title_fallback
                else:
                    title = request.url

                # Fit the resolved title to the pages.title column (D2): strip,
                # truncate to TITLE_MAX_CHARS characters, ellipsis only when
                # cut. This one fitted value is stored in the pages row, in
                # meta.json, and sent to IndexPage so all three agree and the
                # column can never overflow.
                title = _fit_title(title)

                # content_formats in canonical order html → markdown → text (D1/D4):
                # recorded in meta.json and echoed on the ingest response.
                content_formats = [
                    fmt for fmt in _CONTENT_FORMATS
                    if any(doc_fmt == fmt for doc_fmt, _ in documents)
                ]

                # Primary document (D4): index.html when present, else the first
                # text document — the page row's r2_key. Captured now because
                # the payload references are dropped after the uploads (D8).
                r2_key = f"{prefix}/{_CONTENT_OBJECTS[documents[0][0]][0]}"

                # D7: pushes carrying per-page documents record the pages
                # manifest in meta.json (path/title/url/content_format) — the
                # metadata is captured before `pages` is dropped (D8).
                pages_manifest = [
                    {
                        "path": p.path,
                        "title": p.title,
                        "url": p.url,
                        "content_format": p.content_format,
                    }
                    for p in pages
                ]

                # D8 (bind bytes once — measured): each payload is materialised
                # from the protobuf message exactly ONCE — at its upload — and
                # the spec references are dropped as their futures complete.
                # upb materialises a FRESH bytes object on every `.data`
                # access, but it does not cache them: pre-binding every
                # payload into a local list was measured (3.6) to add ~115 MB
                # of steady RSS (a second full copy of the payload alongside
                # the upb message's own), so the binding happens per-upload
                # instead and at most _R2_UPLOAD_CONCURRENCY payload copies
                # are alive at any moment.
                upload_specs = [
                    (
                        f"{prefix}/assets/{a.filename}",
                        a,
                        a.content_type or "application/octet-stream",
                        a.filename,
                    )
                    for a in request.assets
                ]
                # Per-page documents (D7): stored verbatim at pages/<path> under
                # the page prefix — never sanitized, never asset-rewritten. The
                # content type is pinned from the path extension (the same shared
                # serving map the /f/{path} routes use when delivering the file).
                upload_specs += [
                    (
                        f"{prefix}/pages/{p.path}",
                        p,
                        content_type_for_path(p.path),
                        f"pages/{p.path}",
                    )
                    for p in pages
                ]

                def _upload_blob(spec):
                    key, message, content_type, label = spec
                    try:
                        # D8: the payload bytes are bound ONCE here — one
                        # materialisation per upload — and released when this
                        # upload finishes.
                        self.r2.upload(key, message.data, content_type)
                    except Exception as exc:
                        return f"{label}: {exc}"
                    return None

                # Upload to R2 (parallel for throughput) — lock-free: the quota row
                # lock was released with the reserve transaction (2.14). D8: the
                # pool is the env-tunable _R2_UPLOAD_CONCURRENCY (default 4).
                upload_errors = []
                with ThreadPoolExecutor(max_workers=_R2_UPLOAD_CONCURRENCY) as pool:
                    pending = {
                        pool.submit(_upload_blob, spec): i
                        for i, spec in enumerate(upload_specs)
                    }
                    for future in as_completed(pending):
                        upload_specs[pending[future]] = None  # uploaded — drop the reference
                        err = future.result()
                        if err:
                            upload_errors.append(err)

                if upload_errors:
                    raise RuntimeError(f"R2 upload failures: {'; '.join(upload_errors)}")

                # One R2 object per content document (D1/D4): index.html beside
                # index.md / index.txt, each with its pinned content type. HTML is
                # stored sanitized/rewritten; text documents verbatim.
                for fmt, data in documents:
                    object_name, content_type = _CONTENT_OBJECTS[fmt]
                    if fmt == "html":
                        data = rewritten_html
                    self.r2.upload(f"{prefix}/{object_name}", data, content_type)

                # Upload meta.json — gains content_formats (D1): html first when
                # present, then markdown, then text. D7: pushes carrying per-page
                # documents also record the pages manifest (path/title/url/
                # content_format); a legacy ingest writes exactly the keys above.
                meta_payload = {
                    "title": title,
                    "url": request.url,
                    "archived_at": datetime.now(UTC).isoformat(),
                    "size_bytes": total_size,
                    "content_formats": content_formats,
                }
                if pages_manifest:
                    meta_payload["pages"] = pages_manifest
                meta = json.dumps(meta_payload)
                self.r2.upload(f"{prefix}/meta.json", meta.encode(), "application/json")

                # D8 (release early): every payload is now in R2 — drop ALL
                # large local references (the upload specs, the rewritten
                # HTML, the request's document/page payload bindings) so the
                # confirm and indexing phases do not keep the payload alive.
                # body_text is the only large value still needed afterwards
                # (and it is truncated for search anyway).
                del upload_specs, rewritten_html, html_data, documents, pages
                title_fallback = None

                # Confirm the reservation + insert the page row (2.14): the
                # ledger DELETE + limit re-check + INSERT are one transaction.
                # search_indexed=False is the durable pending index record (3.8).
                with db_session(self.engine) as session:
                    error = confirm_quota(session, user_id, plan, page_id)
                    if error == RESERVATION_EXPIRED:
                        # fix-quota-meter-drift D3/D6: the reservation was already
                        # released by the stale sweeper or the boot reclaim — the
                        # counters were decremented by whoever released it, so
                        # there is nothing left to refund and inserting the page
                        # row would double-count. Abort cleanly (ABORTED,
                        # "reservation expired"): no page row, the just-uploaded
                        # prefix is cleaned best-effort, and server-app retries
                        # as a fresh ingest. Returned from inside the try — a
                        # return never triggers the refunding envelope below.
                        self._cleanup_failed_ingest(prefix)
                        context.set_code(grpc.StatusCode.ABORTED)
                        context.set_details(RESERVATION_EXPIRED)
                        return archive_pb2.IngestPageResponse()
                    if error:
                        # The reservation was already released inside
                        # confirm_quota (both counters, by the ledger's stored
                        # amounts); the uploaded R2 objects are cleaned up
                        # right after the envelope below.
                        over_quota_error = error
                    else:
                        page = Page(
                            id=page_id,
                            user_id=user_id,
                            url=request.url,
                            title=title,
                            preview_text=preview_text,
                            r2_key=r2_key,
                            size_bytes=total_size,
                            extension_job_id=extension_job_id or None,
                            search_indexed=False,
                        )
                        session.add(page)

                # D1: the confirm transaction committed — the reservation is now
                # confirmed (it backs the page row) or released (inside
                # confirm_quota). No failure after this point may release again.
                finalised = True

                if over_quota_error:
                    self._cleanup_failed_ingest(prefix)
                    context.set_code(grpc.StatusCode.RESOURCE_EXHAUSTED)
                    context.set_details(over_quota_error)
                    return archive_pb2.IngestPageResponse()

                # Reliable search indexing (3.8): attempt delivery now with bounded
                # retries; on failure the committed search_indexed=False row is
                # retried later via RetryPendingIndexing — never silently dropped.
                # Post-commit (finalised): any failure here propagates WITHOUT
                # releasing the reservation — the page row already exists (D1).
                search_stub = _get_search_stub()
                if search_stub:
                    indexed = self._index_page_with_retry(
                        search_stub,
                        page_id=page_id,
                        user_id=user_id,
                        url=request.url,
                        title=title,
                        body_text=body_text,
                    )
                    if indexed:
                        try:
                            with db_session(self.engine) as session:
                                page_row = session.execute(
                                    select(Page).where(Page.id == page_id)
                                ).scalar_one_or_none()
                                if page_row is not None and not page_row.search_indexed:
                                    page_row.search_indexed = True
                        except Exception:
                            logger.warning(
                                "Could not mark page %s as indexed; RetryPendingIndexing will re-index it",
                                page_id,
                            )

                cache_invalidate_pattern(pattern_pages(user_id))
            except IntegrityError as exc:
                return self._handle_ingest_race(
                    exc,
                    user_id=user_id,
                    extension_job_id=extension_job_id,
                    prefix=prefix,
                    request_size=total_size,
                    reservation_id=page_id,
                )
            except Exception:
                if finalised:
                    # D1: the page row is committed — a post-commit indexing or
                    # cache-invalidation error must never release the reservation.
                    raise
                # Failed ingest after the reserve (2.14/D1): release the
                # reservation first, then best-effort delete everything this
                # attempt uploaded. The exception keeps propagating so the caller
                # sees the original failure.
                self._release_reservation(user_id, total_size, reservation_id=page_id)
                self._cleanup_failed_ingest(prefix)
                raise

            return archive_pb2.IngestPageResponse(
                success=True, page_id=page_id, content_formats=content_formats,
            )
        finally:
            # fix-quota-meter-drift D8: the admission grant is released on
            # EVERY exit — success, quota rejections, the ABORTED
            # reservation-expired path, failures and the race-convergence
            # return — so a waiting ingest is never blocked by a dead one.
            self.ingest_budget.release(admission.granted_bytes)

    def _read_page_meta(self, user_id: str, page_id: str) -> dict | None:
        """Best-effort meta.json read for the page-read path (GetPage).

        Returns the parsed meta dict, or None when the object is missing,
        unreadable, or not valid JSON (pre-format pages) — a storage failure
        must never fail the page read. One read serves both the content
        formats (text-native-downloads D4) and the pages manifest (D7).
        """
        try:
            response = self.r2.client.get_object(
                Bucket=self.r2.bucket, Key=f"{user_id}/{page_id}/meta.json"
            )
            return json.loads(response["Body"].read().decode("utf-8"))
        except Exception as exc:
            logger.warning(
                "Could not read meta.json for page %s: %s", page_id, exc,
            )
            return None

    def GetPage(self, request, context):
        ck = key_page(request.page_id)
        cached = cache_get(ck)
        if cached and cached.get("user_id") == request.user_id:
            return _dict_to_page_response(cached)

        with db_session(self.engine) as session:
            page = session.execute(
                select(Page).where(Page.id == request.page_id)
            ).scalar_one_or_none()

            if not page or page.user_id != request.user_id:
                context.set_code(grpc.StatusCode.NOT_FOUND)
                context.set_details("Page not found")
                return archive_pb2.PageResponse()

            data = _page_to_dict(page)
            # Text-native downloads (D4): the page read reports the stored
            # formats (from meta.json); list responses leave the field empty.
            # Multipage downloads (D7): the read also reports the pages
            # manifest (empty for legacy pages) — one meta.json read for both.
            meta = self._read_page_meta(page.user_id, page.id)
            data["content_formats"] = _content_formats_from_meta(meta, page.r2_key)
            data["pages"] = _pages_manifest_from_meta(meta)
            cache_set(ck, data, TTL_MEDIUM)
            return _dict_to_page_response(data)

    def ListPages(self, request, context):
        sort_by = request.sort_by or "archived_at"
        page_num = max(request.page, 1)
        page_size = max(min(request.page_size or 20, 100), 1)
        offset = (page_num - 1) * page_size

        collection_page_ids = None
        coll_id = request.collection_id or ""

        # If collection_id is set, resolve page IDs from library service.
        # Outage semantics (2.11/D8): a FILTERED listing that cannot be
        # resolved fails with UNAVAILABLE (gateway → 503 + Retry-After). It
        # never degrades to an empty set — that would hide the user's pages
        # AND write a poisoned empty result into the cache — and the log
        # always states the true cause (library unavailability).
        if request.collection_id:
            stub = _get_library_stub()
            resp = None
            if stub is not None:
                try:
                    resp = stub.ListCollectionPageIds(
                        library_pb2.ListCollectionPageIdsRequest(
                            collection_id=request.collection_id,
                            user_id=request.user_id,
                        ),
                        timeout=_RPC_TIMEOUT_SECONDS,
                    )
                except grpc.RpcError as exc:
                    logger.warning(
                        "Collection filter unavailable: ListCollectionPageIds failed "
                        "for collection %s (user %s): %s",
                        request.collection_id, request.user_id, exc,
                    )
            else:
                logger.warning(
                    "Collection filter unavailable: LIBRARY_SERVICE_ADDR is not "
                    "configured, so collection %s (user %s) cannot be resolved",
                    request.collection_id, request.user_id,
                )
            if resp is None:
                context.set_code(grpc.StatusCode.UNAVAILABLE)
                context.set_details("Collection filter temporarily unavailable")
                return archive_pb2.ListPagesResponse()
            collection_page_ids = set(resp.page_ids)

        ck = key_pages_list(request.user_id, page_num, page_size, sort_by, coll_id)
        cached = cache_get(ck)
        if cached is not None:
            return archive_pb2.ListPagesResponse(
                pages=[_dict_to_page_response(p) for p in cached["pages"]],
                total=cached["total"],
            )

        with db_session(self.engine) as session:
            query = select(Page).where(Page.user_id == request.user_id)
            count_q = select(func.count()).select_from(Page).where(Page.user_id == request.user_id)

            if collection_page_ids is not None:
                query = query.where(Page.id.in_(collection_page_ids))
                count_q = count_q.where(Page.id.in_(collection_page_ids))

            if sort_by == "title":
                query = query.order_by(Page.title.asc())
            else:
                query = query.order_by(Page.archived_at.desc())

            total = session.execute(count_q).scalar()
            rows = session.execute(query.offset(offset).limit(page_size)).scalars().all()

            pages = [_page_to_dict(p) for p in rows]
            cache_set(ck, {"pages": pages, "total": total}, TTL_SHORT)

            return archive_pb2.ListPagesResponse(
                pages=[_dict_to_page_response(p) for p in pages],
                total=total,
            )

    def GetPageContent(self, request, context):
        # Mandatory ownership (2.3): an empty user_id is a hard error, never
        # a wildcard. Share flows resolve the owner at ValidateToken and pass
        # it explicitly.
        if not request.user_id:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("user_id is required")
            return archive_pb2.PageContentResponse()

        with db_session(self.engine) as session:
            page = session.execute(
                select(Page).where(Page.id == request.page_id)
            ).scalar_one_or_none()

            if not page or page.user_id != request.user_id:
                context.set_code(grpc.StatusCode.NOT_FOUND)
                context.set_details("Page not found")
                return archive_pb2.PageContentResponse()

        # Presigned URLs removed (D4/5.1): this RPC no longer mints or returns
        # an R2 presigned GET URL (the signed_url field's tag is reserved).
        # Archived content is delivered exclusively via the sandboxed
        # asset-serving path; ownership validation remains the gate here.
        return archive_pb2.PageContentResponse()

    def GetArchiveFile(self, request, context):
        file_path = request.file_path

        # Mandatory ownership (2.3): an empty user_id is a hard error, never
        # a wildcard. Share flows resolve the owner at ValidateToken.
        if not request.user_id:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("user_id is required")
            return archive_pb2.ArchiveFileResponse()

        # Security (2.8): normalize the path and reject anything that escapes
        # the page's archive root (see _normalize_archive_rel_path).
        normalized = _normalize_archive_rel_path(file_path)
        if normalized is None:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Invalid file path")
            return archive_pb2.ArchiveFileResponse()

        with db_session(self.engine) as session:
            page = session.execute(
                select(Page).where(Page.id == request.page_id)
            ).scalar_one_or_none()

            if not page or page.user_id != request.user_id:
                context.set_code(grpc.StatusCode.NOT_FOUND)
                context.set_details("Page not found")
                return archive_pb2.ArchiveFileResponse()

            user_id = page.user_id
            page_id = page.id

        r2_key = f"{user_id}/{page_id}/{normalized}"

        try:
            response = self.r2.client.get_object(Bucket=self.r2.bucket, Key=r2_key)
            data = response["Body"].read()
            content_type = response.get("ContentType", "application/octet-stream")
            return archive_pb2.ArchiveFileResponse(data=data, content_type=content_type)
        except Exception as exc:
            # Classified mapping (2.13/design note f): only genuine
            # missing-object errors are NOT_FOUND (so the gateway's assets/
            # fallback fires solely for real 404s); storage overload is
            # UNAVAILABLE (503 + Retry-After), never "file not found".
            code = _classify_r2_error(exc)
            context.set_code(code)
            context.set_details(
                "File not found" if code == grpc.StatusCode.NOT_FOUND else "Storage error"
            )
            return archive_pb2.ArchiveFileResponse()

    def ListPageImages(self, request, context):
        """Image-asset listing for one page (gallery-lightbox 1.1/D1).

        Ownership is enforced exactly like GetArchiveFile (missing and
        foreign pages are the same NOT_FOUND — no existence leak). The R2
        assets/ prefix listing is the source of truth (no manifest needed —
        same reasoning as ExportPage's D2); non-image extensions and unsafe
        keys are skipped, and the result is sorted by path ascending so the
        lightbox order matches the monolith gallery push deterministically.
        Paths are page-relative INCLUDING the assets/ prefix, so the
        existing /f/{path} file routes resolve them without mapping.
        """
        # Mandatory ownership (2.3): an empty user_id is a hard error, never
        # a wildcard. Share flows resolve the owner at ValidateToken.
        if not request.user_id:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("user_id is required")
            return archive_pb2.ListPageImagesResponse()

        with db_session(self.engine) as session:
            page = session.execute(
                select(Page).where(Page.id == request.page_id)
            ).scalar_one_or_none()

            if not page or page.user_id != request.user_id:
                context.set_code(grpc.StatusCode.NOT_FOUND)
                context.set_details("Page not found")
                return archive_pb2.ListPageImagesResponse()

            # Read before the session closes (commit would expire instances).
            user_id = page.user_id
            page_id = page.id
            is_gallery = _is_image_gallery_title(page.title)

        assets_prefix = f"{user_id}/{page_id}/assets/"

        # D2: prefix listing over {user_id}/{page_id}/assets/ — the thumbnail
        # ({user_id}/{page_id}.webp) sits outside it and is excluded
        # naturally. Size comes straight from the listing (no per-object
        # HEAD round trip).
        try:
            listed: list[tuple[str, int]] = []  # (relative asset path, size)
            paginator = self.r2.client.get_paginator("list_objects_v2")
            for page_of in paginator.paginate(Bucket=self.r2.bucket, Prefix=assets_prefix):
                for obj in page_of.get("Contents", []):
                    rel = obj["Key"][len(assets_prefix):]
                    listed.append((rel, int(obj.get("Size") or 0)))
        except Exception as exc:
            code = _classify_r2_error(exc)
            logger.error("ListPageImages: R2 listing failed for %s: %s", assets_prefix, exc)
            context.set_code(code)
            context.set_details("Storage error")
            return archive_pb2.ListPageImagesResponse()

        # Path safety first (2.8): a listed key that cannot be represented as
        # a safe page-relative path is skipped — never surfaced to clients.
        # Then keep image extensions only, with the shared serving map's
        # content type (shared/content_types.py — single source of truth).
        images: list[archive_pb2.PageImage] = []
        for rel, size in listed:
            if not rel or _normalize_archive_rel_path(rel) != rel:
                logger.warning("ListPageImages: skipping unsafe object key %s%s", assets_prefix, rel)
                continue
            ext = os.path.splitext(rel)[1].lower()
            if ext not in IMAGE_EXTENSIONS:
                continue
            images.append(archive_pb2.PageImage(
                path=f"assets/{rel}",
                content_type=content_type_for_path(rel),
                size_bytes=size,
            ))

        images.sort(key=lambda image: image.path)

        return archive_pb2.ListPageImagesResponse(
            images=images,
            is_image_gallery=is_gallery,
        )

    def ExportPage(self, request, context):
        """Stream one archived page as a zip64 ZIP (add-page-export-zip, D1–D3).

        All R2 work (prefix listing, object reads, spool assembly) happens
        BEFORE the first chunk is yielded, so listing/read failures classify
        into a clean gRPC status instead of killing a half-sent stream. The
        spool keeps service RAM flat — only one object is decompressed-in/
        compressed-out at a time, and past 64 MB the ZIP itself lives on pod
        disk; the returned generator merely slices the spool.
        """
        # Mandatory ownership (2.3): an empty user_id is a hard error, never
        # a wildcard (same contract as GetArchiveFile).
        if not request.user_id:
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("user_id is required")
            return iter(())

        with db_session(self.engine) as session:
            page = session.execute(
                select(Page).where(Page.id == request.page_id)
            ).scalar_one_or_none()

            # Identical answer for missing and foreign pages — no existence
            # leak (Export Authorization spec scenario).
            if not page or page.user_id != request.user_id:
                context.set_code(grpc.StatusCode.NOT_FOUND)
                context.set_details("Page not found")
                return iter(())

            # Read before the session closes (commit would expire instances).
            user_id = page.user_id
            page_id = page.id

        page_prefix = f"{user_id}/{page_id}/"

        # D2: the R2 prefix listing is the source of truth — works for every
        # existing page with no asset manifest and no backfill. The thumbnail
        # ({user_id}/{page_id}.webp) sits OUTSIDE the prefix and is excluded
        # naturally.
        try:
            listed_keys: list[str] = []
            paginator = self.r2.client.get_paginator("list_objects_v2")
            for listed in paginator.paginate(Bucket=self.r2.bucket, Prefix=page_prefix):
                listed_keys.extend(obj["Key"] for obj in listed.get("Contents", []))
        except Exception as exc:
            code = _classify_r2_error(exc)
            logger.error("ExportPage: R2 listing failed for %s: %s", page_prefix, exc)
            context.set_code(code)
            context.set_details("Storage error")
            return iter(())

        # Zip entries must be safe relative paths: a listed key that cannot be
        # represented as one (e.g. contains '..') is skipped — never shipped in
        # a downloadable artifact (zip-slip guard), logged for visibility.
        entries: list[tuple[str, str]] = []  # (zip-relative name, R2 key)
        for key in listed_keys:
            rel = key[len(page_prefix):]
            if not rel or _normalize_archive_rel_path(rel) != rel:
                logger.warning("ExportPage: skipping unsafe object key %s", key)
                continue
            entries.append((rel, key))

        # D3 deterministic order: index.html, meta.json, then assets sorted by
        # key; any other object sorts after assets. Stable archives, happy tests.
        def _entry_order(item: tuple[str, str]) -> tuple[int, str]:
            rel = item[0]
            if rel == "index.html":
                return (0, rel)
            if rel == "meta.json":
                return (1, rel)
            if rel.startswith("assets/"):
                return (2, rel)
            return (3, rel)

        entries.sort(key=_entry_order)

        # SIM115: the spool's lifetime intentionally spans the streaming
        # generator returned below; it is closed in that generator's finally.
        spool = tempfile.SpooledTemporaryFile(  # noqa: SIM115
            max_size=_EXPORT_SPOOL_MAX_BYTES,
            mode="w+b",
            prefix="pagepocket-export-",
        )
        key = ""  # bound for the failure log before the first loop iteration
        try:
            with zipfile.ZipFile(
                spool,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=_EXPORT_ZIP_COMPRESS_LEVEL,
                allowZip64=True,  # D3: zip64 — per-page archives can outgrow 32-bit bounds
            ) as zf:
                for _rel, key in entries:
                    # Path hardening reuse: entry names came from the normalized
                    # listing above; reads target the listed key verbatim.
                    response = self.r2.client.get_object(Bucket=self.r2.bucket, Key=key)
                    body = response["Body"]
                    try:
                        with zf.open(_rel, "w") as entry:
                            # Stream the object through in bounded pieces — the
                            # whole archive is never held in RAM (spec scenario).
                            shutil.copyfileobj(body, entry, length=_EXPORT_CHUNK_BYTES)
                    finally:
                        body.close()
        except Exception as exc:
            spool.close()
            # Classified mapping (2.13/design note f): R2 read/listing causes
            # surface as NOT_FOUND/UNAVAILABLE, everything else (zip assembly
            # itself) as INTERNAL — and all of it BEFORE the first chunk is
            # yielded, never a half-streamed "success".
            code = _classify_r2_error(exc)
            logger.error(
                "ExportPage: export of %s/%s failed (while reading %s): %s",
                user_id, page_id, key, exc,
            )
            context.set_code(code)
            context.set_details("Storage error")
            return iter(())

        spool.seek(0)

        def _chunks():
            try:
                while True:
                    data = spool.read(_EXPORT_CHUNK_BYTES)
                    if not data:
                        return
                    yield archive_pb2.ExportPageChunk(data=data)
            finally:
                spool.close()

        return _chunks()

    def DeletePage(self, request, context):
        # Tombstone-then-delete (2.2/D6): commit the row deletion + quota
        # decrement FIRST. A crash before the R2 deletions then leaves a
        # consistent state — the page is gone from the user's view (no
        # zombie) and the leftover objects are plain sweepable orphans. The
        # old order (R2 deletes inside the open transaction) could crash into
        # an unrecoverable zombie page whose objects were already gone.
        with db_session(self.engine) as session:
            # Plain SELECT for the ownership check (D7 lock ordering): no
            # locks, and nothing is staged yet, so no autoflush can precede
            # the quota lock below.
            page = session.execute(
                select(Page).where(Page.id == request.page_id)
            ).scalar_one_or_none()

            if not page or page.user_id != request.user_id:
                return common_pb2.StatusResponse(success=False, message="not found")

            size = page.size_bytes
            user_id = page.user_id

            # D7 (fix-quota-meter-drift): take the quota row lock BEFORE the
            # page delete is staged or flushed — the same quota-first order
            # the ingest confirm/refund transactions use, so a concurrent
            # delete and ingest of the same user cannot deadlock. Nothing is
            # pending at this point, so the FOR UPDATE is issued unmodified.
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == request.user_id).with_for_update()
            ).scalar_one_or_none()

            # Staged only after the quota lock: the DELETE FROM pages is
            # flushed at commit, never before the lock above.
            session.delete(page)

            # Decrement quota in the SAME committed transaction
            if quota:
                quota.total_bytes = max(0, quota.total_bytes - size)

        cache_delete(key_page(request.page_id))
        cache_invalidate_pattern(pattern_pages(user_id))

        # Deletion is durable — now remove the R2 objects. Failures leave
        # sweepable orphans, not zombies; logged, never fatal.
        prefix = f"{user_id}/{request.page_id}"
        try:
            self.r2.delete_prefix(prefix)
        except Exception as exc:
            logger.error(
                "DeletePage: R2 prefix deletion failed for %s "
                "(left as sweepable orphan): %s", prefix, exc,
            )

        # Thumbnail (best-effort — a missing/failing thumbnail must not fail
        # the delete; a failure is visible in the logs).
        try:
            self.r2.delete(f"{user_id}/{request.page_id}.webp")
        except Exception as exc:
            logger.warning(
                "Could not delete thumbnail %s/%s.webp during page delete: %s",
                user_id, request.page_id, exc,
            )

        # Downstream cleanup (2.4): search removal + share-link revocation +
        # library link purge. Best-effort with explicit deadlines — each
        # failure only leaves bounded, loggable drift.
        self._notify_removal(request.page_id, request.user_id)

        return common_pb2.StatusResponse(success=True)

    def _notify_removal(self, page_id: str, user_id: str) -> None:
        """Best-effort downstream cleanup after a committed page delete (2.4).

        Every call carries an explicit deadline; a failure is logged and
        never fails the delete.
        """
        search_stub = _get_search_stub()
        if search_stub:
            try:
                search_stub.RemovePage(
                    search_pb2.RemovePageRequest(page_id=page_id, user_id=user_id),
                    timeout=_RPC_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                logger.warning(
                    "RemovePage failed for page %s (user %s): %s "
                    "— search index may hold a stale entry",
                    page_id, user_id, exc,
                )

        share_stub = _get_share_stub()
        if share_stub:
            try:
                share_stub.RevokeLinksForPage(
                    share_pb2.RevokeLinksForPageRequest(page_id=page_id),
                    timeout=_RPC_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                logger.warning(
                    "RevokeLinksForPage failed for page %s (user %s): %s "
                    "— share links may dangle",
                    page_id, user_id, exc,
                )

        library_stub = _get_library_stub()
        if library_stub:
            try:
                library_stub.PurgePageLinks(
                    library_pb2.PurgePageLinksRequest(page_id=page_id),
                    timeout=_RPC_TIMEOUT_SECONDS,
                )
            except Exception as exc:
                logger.warning(
                    "PurgePageLinks failed for page %s (user %s): %s "
                    "— collection counts may drift",
                    page_id, user_id, exc,
                )

    def GetStorageUsage(self, request, context):
        """Read-only storage-usage snapshot for the meter (storage-usage-display).

        D4: deliberately NOT the ``FOR UPDATE`` path quota.py uses for
        reserve/confirm — this is a display read, so there is no row lock and
        no monthly-rollover mutation (rollover stays an ingest-time concern).
        D2: the transactionally maintained ``user_quotas`` counters are
        trusted as-is; a missing row (fresh user) simply yields zeros, never
        an insert.
        """
        limits = PLAN_LIMITS.get(request.plan, PLAN_LIMITS["free"])

        with db_session(self.engine) as session:
            quota = session.execute(
                select(UserQuota).where(UserQuota.user_id == request.user_id)
            ).scalar_one_or_none()

            if quota is None:
                return archive_pb2.GetStorageUsageResponse(
                    total_bytes=0,
                    pages_this_month=0,
                    quota_reset_at="",
                    storage_limit_bytes=limits["max_bytes"],
                    page_limit_monthly=limits["pages_per_month"],
                    plan=request.plan,
                )

            # Read the values before the session's commit expires instances.
            return archive_pb2.GetStorageUsageResponse(
                total_bytes=quota.total_bytes,
                pages_this_month=quota.pages_this_month,
                quota_reset_at=quota.quota_reset_at.isoformat(),
                storage_limit_bytes=limits["max_bytes"],
                page_limit_monthly=limits["pages_per_month"],
                plan=request.plan,
            )

    # ------------------------------------------------------------------
    # Maintenance RPCs (internal only — not proxied by the gateway)
    # ------------------------------------------------------------------

    def _load_page_html(self, user_id: str, page_id: str) -> bytes | None:
        """Fetch the page's authoritative index.html from R2 (2.6/D7)."""
        try:
            response = self.r2.client.get_object(
                Bucket=self.r2.bucket, Key=f"{user_id}/{page_id}/index.html"
            )
            return response["Body"].read()
        except Exception as exc:
            logger.warning(
                "Could not read %s/%s/index.html from R2: %s", user_id, page_id, exc,
            )
            return None

    def _load_retry_body_text(self, user_id: str, page_id: str) -> str | None:
        """Body text for a pending re-index (2.6/D7 + text-native D4).

        HTML pages: extracted from the authoritative index.html. Text-only
        pages (no index.html): the text document verbatim — so a text-only
        page whose ingest-time indexing failed can still be re-indexed instead
        of pending forever. None when no content object can be read.
        """
        html = self._load_page_html(user_id, page_id)
        if html is not None:
            try:
                # Index 3 = body_text (D8 single-parse signature:
                # (rewritten, title_fallback, preview_text, body_text)).
                return sanitise_and_rewrite(html, {})[3]
            except Exception as exc:
                logger.warning(
                    "RetryPendingIndexing: body re-extraction failed for page %s: %s "
                    "— left pending", page_id, exc,
                )
                return None

        # Text-only page: index.md, then index.txt.
        for object_name in ("index.md", "index.txt"):
            try:
                response = self.r2.client.get_object(
                    Bucket=self.r2.bucket, Key=f"{user_id}/{page_id}/{object_name}"
                )
                return response["Body"].read().decode("utf-8", errors="replace")
            except Exception as exc:
                logger.debug(
                    "RetryPendingIndexing: no %s in R2 for page %s: %s",
                    object_name, page_id, exc,
                )
                continue
        logger.warning(
            "RetryPendingIndexing: no content object in R2 for page %s "
            "— page purged or storage unavailable; left pending",
            page_id,
        )
        return None

    def RetryPendingIndexing(self, request, context):
        """Re-deliver pages whose search indexing previously failed (3.8).

        Intended to be scheduled periodically by ops (cron/grpcurl against
        the internal service network). Returns counts for observability.
        """
        limit = request.limit or 100
        retried = 0
        succeeded = 0

        stub = _get_search_stub()
        if stub is None:
            logger.warning("RetryPendingIndexing: SEARCH_SERVICE_ADDR not configured")
            return archive_pb2.RetryPendingIndexingResponse(retried=0, succeeded=0)

        with db_session(self.engine) as session:
            pending = session.execute(
                select(Page)
                .where(Page.search_indexed.is_(False))
                .order_by(Page.archived_at.asc())
                .limit(limit)
            ).scalars().all()

            for page in pending:
                retried += 1
                # Re-read the authoritative content from R2 (2.6/D7): the
                # 500-char preview_text is not the page — re-indexing it
                # would permanently bake a truncated entry into the index.
                body_text = self._load_retry_body_text(page.user_id, page.id)
                if body_text is None:
                    continue
                ok = self._index_page_with_retry(
                    stub,
                    page_id=page.id,
                    user_id=page.user_id,
                    url=page.url,
                    title=page.title,
                    body_text=body_text,
                )
                if ok:
                    page.search_indexed = True
                    succeeded += 1

        if retried:
            logger.info(
                "RetryPendingIndexing: retried %d pending pages, %d succeeded",
                retried, succeeded,
            )
        return archive_pb2.RetryPendingIndexingResponse(
            retried=retried, succeeded=succeeded,
        )

    def SweepOrphanR2Objects(self, request, context):
        """Delete R2 objects whose page row is gone, older than a grace period (5.9).

        Scans `{user_id}/{page_id}/` prefixes and `{user_id}/{page_id}.webp`
        thumbnails against archive_db.pages. Objects younger than the grace
        period (default 7 days) are never touched — that covers in-flight
        ingests, which upload to R2 before inserting the row. Quota counters
        are NOT modified: orphans were never counted.
        """
        grace = request.grace_period_seconds or _ORPHAN_GRACE_PERIOD_SECONDS
        cutoff_ts = time.time() - grace
        scanned = 0
        deleted_prefixes = 0
        deleted_objects = 0
        errors: list[str] = []

        def _epoch(ts_dt: datetime) -> float:
            # boto3 returns tz-aware UTC; treat naive values as UTC so
            # .timestamp() never misinterprets them as local time.
            if ts_dt.tzinfo is None:
                ts_dt = ts_dt.replace(tzinfo=UTC)
            return ts_dt.timestamp()

        def _uuid_or_none(value: str):
            try:
                return str(uuid.UUID(value))
            except (ValueError, AttributeError):
                return None

        try:
            paginator = self.r2.client.get_paginator("list_objects_v2")
            user_prefixes = []
            for page in paginator.paginate(
                Bucket=self.r2.bucket, Delimiter="/", PaginationConfig={"PageSize": _ORPHAN_SCAN_BATCH}
            ):
                user_prefixes.extend(p.get("Prefix", "") for p in page.get("CommonPrefixes", []))
            if request.max_prefixes > 0:
                user_prefixes = user_prefixes[: request.max_prefixes]
        except Exception as exc:
            logger.error("Orphan sweep: failed to list user prefixes: %s", exc)
            return archive_pb2.SweepOrphanR2ObjectsResponse(errors=[f"list user prefixes: {exc}"])

        for user_prefix in user_prefixes:
            scanned += 1
            page_prefixes: list[str] = []   # candidate {user}/{page}/ prefixes
            thumbnails: list[str] = []      # candidate {user}/{page}.webp keys
            try:
                for page in paginator.paginate(
                    Bucket=self.r2.bucket,
                    Prefix=user_prefix,
                    Delimiter="/",
                    PaginationConfig={"PageSize": _ORPHAN_SCAN_BATCH},
                ):
                    page_prefixes.extend(p.get("Prefix", "") for p in page.get("CommonPrefixes", []))
                    thumbnails.extend(
                        obj["Key"] for obj in page.get("Contents", [])
                        if obj["Key"].endswith(".webp")
                    )
            except Exception as exc:
                errors.append(f"list {user_prefix}: {exc}")
                continue

            # Collect candidate page ids with their object keys/ages.
            candidates: dict[str, list[dict]] = {}
            for prefix in page_prefixes:
                page_id = _uuid_or_none(prefix.rstrip("/").rsplit("/", 1)[-1])
                if page_id is None:
                    continue  # not a page prefix — never touch
                candidates.setdefault(page_id, []).append({"prefix": prefix, "keys": []})

            for key in thumbnails:
                stem = key.rsplit("/", 1)[-1][: -len(".webp")]
                page_id = _uuid_or_none(stem)
                if page_id is None:
                    continue
                candidates.setdefault(page_id, []).append({"prefix": None, "keys": [key]})

            if not candidates:
                continue

            with db_session(self.engine) as session:
                existing_ids = set(
                    session.execute(
                        select(Page.id).where(Page.id.in_(list(candidates)))
                    ).scalars().all()
                )

            for page_id, locations in candidates.items():
                if page_id in existing_ids:
                    continue  # row exists — live page, never swept here

                keys: list[str] = []
                prefix_to_delete = None
                newest_ts = 0.0
                try:
                    for loc in locations:
                        if loc["prefix"]:
                            prefix_to_delete = loc["prefix"]
                            for page in paginator.paginate(
                                Bucket=self.r2.bucket, Prefix=loc["prefix"],
                                PaginationConfig={"PageSize": _ORPHAN_SCAN_BATCH},
                            ):
                                for obj in page.get("Contents", []):
                                    keys.append(obj["Key"])
                                    newest_ts = max(newest_ts, _epoch(obj["LastModified"]))
                        else:
                            keys.extend(loc["keys"])
                            for page in paginator.paginate(
                                Bucket=self.r2.bucket, Prefix=loc["keys"][0],
                                PaginationConfig={"PageSize": _ORPHAN_SCAN_BATCH},
                            ):
                                for obj in page.get("Contents", []):
                                    newest_ts = max(newest_ts, _epoch(obj["LastModified"]))

                    if not keys or newest_ts >= cutoff_ts:
                        continue  # in-flight or nothing to delete — leave in place

                    # Quota-neutral by design: orphaned objects were never
                    # counted against any user's quota.
                    self.r2.client.delete_objects(
                        Bucket=self.r2.bucket,
                        Delete={"Objects": [{"Key": k} for k in keys]},
                    )
                    deleted_objects += len(keys)
                    if prefix_to_delete:
                        deleted_prefixes += 1
                    logger.info(
                        "Orphan sweep: deleted %d objects under %s (no pages row, older than grace)",
                        len(keys), prefix_to_delete or keys[0],
                    )
                except Exception as exc:
                    errors.append(f"sweep {page_id}: {exc}")
                    logger.error("Orphan sweep: failed for page %s: %s", page_id, exc)

        logger.info(
            "Orphan sweep summary: scanned=%d user prefixes, deleted=%d prefixes / %d objects, errors=%d",
            scanned, deleted_prefixes, deleted_objects, len(errors),
        )
        return archive_pb2.SweepOrphanR2ObjectsResponse(
            scanned_prefixes=scanned,
            deleted_prefixes=deleted_prefixes,
            deleted_objects=deleted_objects,
            errors=errors,
        )

    def SweepStaleReservations(self, request, context):
        """Release pending quota reservations older than stale_after (D6).

        fix-quota-meter-drift D6: a reservation whose ledger row outlives
        this threshold belongs to an ingest that crashed/OOMed between
        reserve and confirm — its counters are restored and its R2 prefix
        deleted. Scheduled periodically by the archive-maintenance sidecar
        (RESERVATION_SWEEP_INTERVAL_SECONDS / RESERVATION_STALE_SECONDS); a
        live-but-slow ingest whose row is swept anyway hits the
        ``rowcount == 0`` abort at confirm (one retry, never corrupt
        counters).

        Rows are processed oldest first, one release per transaction; one
        row's failure never stops the sweep (each error is collected and
        reported, and the ledger row survives for the next pass — D11).
        Per-row ``quota_reservation_swept`` WARNING logs come from
        reclaim_reservations, which this RPC delegates to.
        """
        stale_after = request.stale_after_seconds or _SWEEP_STALE_DEFAULT_SECONDS
        limit = request.limit or _SWEEP_STALE_DEFAULT_LIMIT
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=stale_after)

        summary = self.reclaim_reservations(
            QuotaReservation.created_at < cutoff,
            limit=limit,
        )

        logger.info(
            "SweepStaleReservations summary: released=%d bytes_released=%d "
            "errors=%d (stale_after=%ds limit=%d)",
            summary["released"], summary["bytes_released"], len(summary["errors"]),
            stale_after, limit,
        )
        return archive_pb2.SweepStaleReservationsResponse(
            released=summary["released"],
            bytes_released=summary["bytes_released"],
            errors=summary["errors"],
        )
