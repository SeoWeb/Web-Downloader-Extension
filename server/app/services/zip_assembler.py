"""ZIP Assembly Service: create ZIP archives or single-file HTML from session data.

Orchestrates the full assembly pipeline:
1. Merge HTML chunks (via HtmlMergerService)
2. Convert URLs in merged HTML (via HtmlConverterService)
3. Convert CSS file url() references (via HtmlConverterService)
4. Assemble ZIP with correct directory structure, or produce single-file HTML

Tasks covered:
  6.1 – ZIP creation using DEFLATE compression level 6
  6.2 – Merged HTML as index.html, resources at designated paths, linked pages in pages/
  6.3 – content.txt inclusion (skip if not uploaded)
  6.4 – Safe ZIP filename generation, path traversal sanitization
  6.5 – Single-file HTML mode with streaming base64 inlining
  6.6 – Assembly error handling (missing resources skipped, unrecoverable → failed)
  6.7 – Assembly progress updates (assembly_phase, assembly_progress_pct in DB)
"""

import asyncio
import dataclasses
import hashlib
import html
import logging
import os
import re
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Mapping, Optional
from urllib.parse import quote, urlparse

from app.config import settings
from app.services.html_converter import (
    MIME_TO_IMAGE_EXTENSION,
    generate_page_filename,
    html_converter_service,
)
from app.services.html_merger import MergeResult, html_merger_service
from app.services.markdown_converter import convert_html_to_markdown
from app.services.path_safety import sanitize_archive_path

logger = logging.getLogger(__name__)

# User-facing failure messages. Raw exception text (paths, SQL, library
# internals) is logged server-side only and never stored in fields the
# status API returns (error_message / cloud_error).
ASSEMBLY_FAILED_ERROR = "Assembly failed due to an internal error"
CLOUD_PUSH_FAILED_ERROR = "Cloud upload failed due to an internal error"

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ZIP_COMPRESSION_LEVEL = 6          # DEFLATE level per spec
MAX_FILENAME_LENGTH = 200          # Max chars for ZIP filename
CONTENT_TXT_MAX_SIZE = 1 * 1024 * 1024  # 1 MB cap for single-file content embedding

# server-runtime-reliability D6: how often the async shell polls the zip
# worker's thread-safe progress counter to persist progress on the event
# loop while the worker thread writes/compresses the archive. The DB write
# cadence is NOT governed by this interval — it stays exactly the
# "Batched Assembly Progress Updates" cadence (flush every 10 steps and at
# phase boundaries), carried per step in the plan's checkpoints.
ZIP_PROGRESS_POLL_SECONDS = 0.05

# text-native-downloads D1: MIME types for raw single-file text delivery
# (output_type "file"). `.html` is absent on purpose — singleFile HTML keeps
# its legacy "html" output type and needs no filename/content-type fields.
OUTPUT_CONTENT_TYPES = {
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}

# Cloud push read envelope (6.2): asset files are read from disk in
# bounded-parallel batches — at most CLOUD_ASSET_READ_CONCURRENCY files in
# flight, and batches whose combined size stays under
# CLOUD_ASSET_READ_BATCH_BYTES so a read wave never materializes more than
# that in transient buffers. The IngestPage contract is a single unary
# message, so the assembled asset list itself is unavoidable; the batching
# bounds the build phase and cuts wall time versus serial reads.
CLOUD_ASSET_READ_CONCURRENCY = 8
CLOUD_ASSET_READ_BATCH_BYTES = 32 * 1024 * 1024

# Progress surfaced while the gRPC push is in flight so status polls can
# distinguish an actively progressing push from a stalled one (6.1/6.2).
CLOUD_PUSH_PROGRESS_PCT = 50

# Round 8: a cloud session with no pushable document AND no image resources
# has no representation in the archive (the data model requires
# html_content or a text document) — fail with this explicit, stable error.
CLOUD_NOTHING_TO_PUSH_ERROR = (
    "nothing to push: no HTML/text/markdown selected and no images captured"
)

# Round 9: the local counterpart of CLOUD_NOTHING_TO_PUSH_ERROR. A non-cloud
# session whose options select no document format (HTML off, no markdown, no
# text) and that captured no image resources has no representable artifact —
# fail with this explicit, stable error. Aligned with the cloud wording
# (replaces the classic "Text-only download produced no text content": that
# message was misleading for an images-capable session that simply selected
# no text format).
LOCAL_NOTHING_TO_ASSEMBLE_ERROR = (
    "nothing to download: no HTML/text/markdown selected and no images captured"
)


# ---------------------------------------------------------------------------
# Assembly integrity accounting (server-assembly-honesty D1)
# ---------------------------------------------------------------------------


class AssemblyIntegrity:
    """Mutable integrity accumulator for one assembly pipeline run (D1).

    Skips and failures are counted at the exact site they happen and the
    totals are persisted on the session options JSON ``integrity`` object
    when the session is marked ready (merged — finalize-owned
    ``discovered_deficit`` / ``capture_failed`` fields are never touched):

    - ``missing`` — resources absent from the artifact: file missing on
      disk, blank ``local_path`` / sanitized archive path (task 1.1).
    - ``late`` — post-snapshot late arrivals recorded after the artifact
      build (task 3.2); folded into the persisted ``assembly_missing``.
    - ``failed`` — resources whose bytes could not be added to the
      artifact (``zf.write`` failures, cloud asset read failures).
    """

    def __init__(self) -> None:
        self.missing = 0
        self.failed = 0
        self.late = 0

    def count_missing(self, n: int = 1) -> None:
        self.missing += n

    def count_failed(self, n: int = 1) -> None:
        self.failed += n

    @property
    def total_missing(self) -> int:
        """Everything absent from the artifact: skips + late arrivals."""
        return self.missing + self.late

    def archive_warning(self) -> Optional[str]:
        """Human-readable summary, or None when nothing is missing/failed."""
        parts: list[str] = []
        if self.missing:
            parts.append(f"{self.missing} resource(s) missing from archive")
        if self.failed:
            parts.append(f"{self.failed} resource(s) failed to write")
        if self.late:
            parts.append(
                f"{self.late} resource(s) arrived after assembly started "
                f"and are not in the archive"
            )
        return "; ".join(parts) if parts else None


class SiblingConversionError(RuntimeError):
    """A parallel conversion sibling failed (D8 gather isolation).

    Raised only after a ``return_exceptions=True`` gather has completed, so
    every sibling has finished and none can flush the shared assembly
    session anymore. Carries the FIRST sibling failure (each failure is
    logged with its resource/page identity before raising) and propagates
    to ``assemble_session``'s mainline handler, which marks the session
    failed via a fresh database session.
    """


# ---------------------------------------------------------------------------
# Threaded archive writer (server-runtime-reliability D6)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _ZipWriteAction:
    """One archive write the sync zip worker performs.

    ``storage_path`` set → ``zf.write()`` that disk file into the archive;
    otherwise ``payload`` is written with ``zf.writestr()``. Both are fully
    resolved before the worker starts: the worker never touches the
    database session or ORM objects.
    """

    arcname: str
    storage_path: Optional[str] = None
    payload: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class _ZipProgressAction:
    """A progress step marker interleaved with the plan's writes."""

    steps_done: int


@dataclasses.dataclass(frozen=True)
class _ZipWritePlan:
    """Immutable assembly plan handed to the threaded zip writer (D6).

    Everything the worker needs is frozen up front by the async gather
    phase in ``_build_zip_plan``: the output path, every write in order,
    and the progress checkpoints (``steps_done → (pct, flush)``) that
    reproduce the batched progress cadence of the
    "Batched Assembly Progress Updates" requirement. The worker MUST NOT
    use the database session — all DB reads happened in the gather phase
    and all progress persistence happens in the async shell on the event
    loop.
    """

    session_id: str
    zip_path: str
    actions: tuple  # tuple[_ZipWriteAction | _ZipProgressAction, ...]
    checkpoints: Mapping[int, tuple[int, bool]]  # steps_done → (pct, flush)
    total_steps: int


class _ZipPlanBuilder:
    """Accumulates ordered write actions and progress checkpoints (D6).

    Shared plan-building machinery of every ZIP-writing branch
    (``_assemble_zip``, ``_assemble_images_only_zip``, the multi-file
    ``_assemble_text_only`` branch) so the progress accounting — the pct
    math, the batched flush flags and the silent-step handling for
    skipped resources — stays identical across branches. The built
    ``_ZipWritePlan`` is immutable and self-contained: the worker thread
    never needs the DB session or the ORM objects.
    """

    def __init__(self, total_steps: int) -> None:
        self._total_steps = max(total_steps, 1)
        self._steps_done = 0
        self.actions: list = []
        self.checkpoints: dict[int, tuple[int, bool]] = {}

    def write(
        self,
        arcname: str,
        *,
        storage_path: Optional[str] = None,
        payload: Optional[str] = None,
    ) -> None:
        """Queue one archive write (disk file or text payload)."""
        self.actions.append(_ZipWriteAction(
            arcname=arcname, storage_path=storage_path, payload=payload,
        ))

    def progress(self, *, flush: bool) -> None:
        """Record a reported progress step (batched flush cadence)."""
        self._steps_done += 1
        pct = int(self._steps_done / self._total_steps * 100)
        self.checkpoints[self._steps_done] = (pct, flush)
        self.actions.append(_ZipProgressAction(steps_done=self._steps_done))

    def silent_step(self) -> None:
        """Advance the step counter without reporting progress.

        Used for resources skipped while freezing the plan (missing on
        disk, blank/unsafe path): they consumed a step in the original
        inline loops but never updated the progress field.
        """
        self._steps_done += 1

    def build(self, *, session_id: str, zip_path: str) -> _ZipWritePlan:
        return _ZipWritePlan(
            session_id=session_id,
            zip_path=zip_path,
            actions=tuple(self.actions),
            checkpoints=MappingProxyType(dict(self.checkpoints)),
            total_steps=self._total_steps,
        )


class _ProgressBridge:
    """Thread-safe progress counter bridging the sync writer to the loop (D6).

    The worker thread calls :meth:`report` with ``steps_done`` — never the
    database. The async shell drains the reported steps each poll tick and
    persists the corresponding progress updates on the event loop, using
    the batched flush flags precomputed in the plan.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reported: list[int] = []

    def report(self, steps_done: int) -> None:
        """Record a completed step (called from the worker thread only)."""
        with self._lock:
            self._reported.append(steps_done)

    def drain(self) -> list[int]:
        """Atomically take all steps reported so far (event-loop side)."""
        with self._lock:
            reported = self._reported
            self._reported = []
            return reported


def _write_zip(plan: _ZipWritePlan, progress_cb) -> int:
    """Pure synchronous ZIP writer, executed off the event loop (D6).

    Writes and compresses every action in the immutable ``plan`` and
    reports each completed step through ``progress_cb(steps_done)`` (the
    thread-safe counter — never the DB session). Per-resource write
    failures are logged, counted in the return value and are not fatal
    (6.6 / assembly-honesty D1); every other exception propagates to
    ``_assemble_zip``'s existing error handling unchanged (session marked
    failed, partial archive removed).

    Returns the number of resource writes that failed.
    """
    failed_writes = 0
    with zipfile.ZipFile(
        plan.zip_path, "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=ZIP_COMPRESSION_LEVEL,
    ) as zf:
        for action in plan.actions:
            if isinstance(action, _ZipProgressAction):
                progress_cb(action.steps_done)
                continue
            if action.storage_path is not None:
                try:
                    zf.write(action.storage_path, action.arcname)
                except Exception as exc:
                    failed_writes += 1
                    logger.warning(
                        "Failed to add resource to ZIP: session=%s path=%s exc=%s",
                        plan.session_id, action.arcname, exc,
                    )
            else:
                zf.writestr(action.arcname, action.payload)
    return failed_writes


def _consume_writer_outcome(task: "asyncio.Task") -> None:
    """Retrieve an abandoned zip-writer task's outcome (D6).

    When the assembly coroutine is cancelled mid-write, the worker thread
    cannot be interrupted and runs to completion; this done callback
    retrieves its result/exception so the abandoned task never logs a
    spurious "Task exception was never retrieved" warning.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.info(
            "ZIP writer thread finished after assembly was abandoned: %r", exc,
        )


# ---------------------------------------------------------------------------
# ZipAssemblerService
# ---------------------------------------------------------------------------


class ZipAssemblerService:
    """Assemble ZIP archives or single-file HTML from session data."""

    def __init__(self, storage_root: Optional[str] = None) -> None:
        self.storage_root = storage_root or settings.storage_root

    # ------------------------------------------------------------------
    # Main entry point (called as background task)
    # ------------------------------------------------------------------

    async def assemble_session(
        self,
        session_id: str,
        db_session_factory,
    ) -> None:
        """Run the full assembly pipeline for a session.

        This method is designed to be run as an asyncio.Task (registered
        with AssemblyTaskManager).  It updates assembly_phase and
        assembly_progress_pct in the database after each major step.

        Args:
            session_id: The session to assemble.
            db_session_factory: Callable that returns a new AsyncSession.
        """
        from app.services.assembly_manager import assembly_task_manager

        try:
            async with db_session_factory() as db:
                # SQLAlchemy AsyncSession is not safe for concurrent use.
                # The parallel CSS and linked-page conversion phases below use
                # asyncio.gather + Semaphore(10), so multiple coroutines could
                # otherwise enter db.flush() at the same time, producing
                # `InvalidRequestError: Session is already flushing`.  A single
                # lock serializes flushes across this one session without
                # removing the conversion parallelism (the actual CPU-bound
                # work runs via asyncio.to_thread and is not affected).
                db_flush_lock = asyncio.Lock()

                # D1: integrity accounting for this pipeline run. The
                # resource snapshot below defines archive membership (D3);
                # skips/failures during assembly and post-snapshot late
                # arrivals are counted here and persisted on the session
                # options JSON when the session is marked ready (1.2/1.6).
                integrity = AssemblyIntegrity()

                session = await self._get_session(db, session_id)
                if session is None:
                    logger.error("Assembly: session %s not found", session_id)
                    return

                tab_url = session.url
                filename_map = session.filename_map or {}
                is_single_file = bool(session.options and session.options.get("singleFile"))
                # text-native-downloads 3.1: format-selection options. Absent
                # keys keep the legacy behavior for old session payloads:
                # HTML on, both text flags off (backward-compatible defaults).
                options = session.options or {}
                # singleFile produces a single self-contained HTML file, so it
                # implies HTML delivery: a singleFile session must never fall
                # into text-only assembly, even if the client wrongly sent
                # downloadHtml=false (as current extension builds do — see
                # filterStore singleFile branch bug).
                download_html = (
                    bool(options.get("downloadHtml", True)) or is_single_file
                )
                markdown_on = bool(options.get("downloadContentAsMarkdown"))
                text_on = bool(options.get("downloadContentAsText"))

                # ---- Phase 1: Merging HTML ----
                await self._update_progress(db, session, "merging_html", 0)
                # Run synchronous merge in a thread to avoid blocking the
                # asyncio event loop.  With large pages (100K+ elements),
                # merge_session() can take tens of seconds, during which the
                # server would be unable to respond to GET /status polls.
                merge_results = await asyncio.to_thread(
                    html_merger_service.merge_session, session_id,
                )
                await self._update_progress(db, session, "merging_html", 100)

                # Recover page URLs the in-memory/disk job rebuild could not
                # know (jobs rebuilt after a restart carry page_url=None):
                # the upload route stored them on every html_chunks row.
                await self._backfill_linked_page_urls(db, session_id, merge_results)

                # Get main page merged HTML
                main_result = merge_results.get("main")
                if not main_result or not main_result.success:
                    await self._mark_failed(
                        db, session,
                        main_result.reason if main_result else "No main page HTML found",
                    )
                    return

                main_html = main_result.html
                if not main_html:
                    await self._mark_failed(db, session, "Main page HTML is empty")
                    return

                # ---- Phase 2: Converting URLs ----
                await self._update_progress(db, session, "converting_urls", 0)

                # Build content-type map from uploaded resources for
                # extension-aware fallback when filename map misses.
                all_resources = await self._get_all_resources(db, session_id)
                # D3: this snapshot defines archive membership. Resources
                # committing after it are late arrivals — accounted after
                # the artifact build (3.2).
                snapshot_count = len(all_resources)
                content_type_map: dict[str, str] = {
                    r.original_url: r.content_type
                    for r in all_resources
                    if r.content_type
                }

                # Fix F: seed the conversion filename map with EVERY stored
                # resource's original_url → local_path.  The extension only
                # uploads filename-map entries for images, so stylesheet /
                # script / preload URLs used to miss the map and fall back to
                # the legacy basename convention (styles/<basename>.css) —
                # which 404s, because storage keeps buildArchivePath's full
                # nested path + hash (styles/wp-content/.../<name>_<hash8>.css).
                # Existing image entries stay authoritative (the extension map
                # wins on conflict), and resolve_archive_path_collisions()
                # below rewrites any seeded entry whose resource loses a path
                # collision (3.7).  A new dict avoids mutating the ORM-loaded
                # session.filename_map in place.
                resource_url_paths: dict[str, str] = {
                    r.original_url: r.local_path
                    for r in all_resources
                    if r.original_url and r.local_path
                }
                filename_map = {**resource_url_paths, **filename_map}

                # Build local_path → storage_path mapping for disk lookups.
                # Resources are stored with UUID filenames on disk, but the
                # HTML references them by local_path (e.g., "styles/main.css").
                local_path_to_storage: dict[str, str] = {
                    r.local_path: r.storage_path
                    for r in all_resources
                    if r.local_path and r.storage_path
                }

                # Build filename-ext map from local_path values as a safety net.
                # When the content_type_map lookup misses (e.g., filename map fails for
                # a CSS background image), this map lets the converter find the correct
                # extension from the file that already exists on disk with the right name.
                filename_ext_map: dict[str, str] = {}
                for r in all_resources:
                    if (r.local_path and r.local_path.startswith("images/")
                            and r.content_type):
                        base = os.path.splitext(os.path.basename(r.local_path))[0]
                        clean_mime = r.content_type.split(";")[0].strip().lower()
                        ext = MIME_TO_IMAGE_EXTENSION.get(clean_mime)
                        if ext:
                            filename_ext_map[base] = ext

                # 3.7 — deterministic dedup of colliding archive paths. Must
                # run BEFORE URL conversion so HTML/CSS references are written
                # to the (possibly hash-suffixed) final archive paths.
                (
                    archive_path_by_resource_id,
                    conv_filename_map,
                    conv_local_path_to_storage,
                    conv_filename_ext_map,
                ) = resolve_archive_path_collisions(
                    all_resources,
                    filename_map,
                    local_path_to_storage,
                    filename_ext_map,
                )

                # Build page_filename_map BEFORE converting main HTML so that
                # convert_html() can rewrite intra-site links to linked pages.
                linked_results: dict[str, MergeResult] = {
                    page_hash: result
                    for page_hash, result in merge_results.items()
                    if page_hash != "main" and result.success and result.html
                }

                page_filename_map: dict[str, str] = {}
                used_filenames: set[str] = set()
                page_hash_to_filename: dict[str, str] = {}  # page_hash → final filename
                for page_hash, lp_result in linked_results.items():
                    if not lp_result.page_url:
                        page_hash_to_filename[page_hash] = f"{page_hash}.html"
                        continue
                    base_filename = generate_page_filename(lp_result.page_url)
                    filename = base_filename
                    if filename in used_filenames:
                        name_base = base_filename.rsplit(".", 1)[0]
                        hash_suffix = page_hash[:4]
                        filename = f"{name_base}-{hash_suffix}.html"
                    used_filenames.add(filename)
                    page_filename_map[lp_result.page_url] = filename
                    page_hash_to_filename[page_hash] = filename

                # ---- Phase 1b: Markdown conversion (download-as-markdown D2) ----
                # Convert the MERGED documents BEFORE any Phase-2 URL rewriting
                # (the conversion call below is what rewrites `main_html`; the
                # linked pages here are read from the merge output that Phase 2b
                # also consumes) so EVERY produced markdown file's links/images
                # carry original absolute URLs: the main page resolves against
                # the session's original URL, each linked page against its
                # stored page URL. Failure isolation (D6): a conversion error
                # only omits that markdown output — assembly never fails because
                # of markdown. Consumers: the multi-file ZIP branch, the
                # text-only branch, and the cloud push (text-native-downloads
                # 4.1 — same shared converter, still pre-URL-rewrite).
                # Single-file HTML intentionally skips markdown (D7): a
                # single-file HTML artifact never embeds it.
                content_md: Optional[str] = None
                page_md_list: dict[str, str] = {}
                if markdown_on:
                    try:
                        content_md = await asyncio.to_thread(
                            convert_html_to_markdown, main_html, tab_url,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Markdown conversion failed (omitting content.md): "
                            "session=%s exc=%s",
                            session_id, exc,
                        )
                        content_md = None

                    for page_hash, lp_result in linked_results.items():
                        page_md = await self._convert_linked_page_markdown(
                            lp_result.html, lp_result.page_url, session_id,
                        )
                        if page_md is not None:
                            page_md_list[page_hash] = page_md

                main_html = await asyncio.to_thread(
                    html_converter_service.convert_html,
                    main_html, tab_url,
                    conv_filename_map,  # collision-rewritten filename map (3.7)
                    False,              # is_linked_page
                    None,               # path
                    page_filename_map, # page_filename_map (positional)
                    content_type_map,  # content_type_map (positional)
                    conv_filename_ext_map,  # collision-rewritten ext map (3.7)
                )
                await self._update_progress(db, session, "converting_urls", 100)

                # ---- Phase 2b: Convert linked pages ----
                # merge_session() already merged ALL pages (main + linked) and
                # cleaned up chunk files / removed in-memory jobs.  The linked
                # page results are already inside merge_results — extract them
                # here instead of trying to re-merge (which would fail because
                # chunks are already deleted).
                linked_page_htmls: dict[str, str] = {}
                linked_page_urls: dict[str, str] = {}  # page_hash → page_url mapping
                if linked_results:
                    total_linked = len(linked_results)
                    lp_sem = asyncio.Semaphore(10)
                    lp_completed = 0

                    async def _convert_linked_page_one(page_hash: str, lp_result):
                        nonlocal lp_completed
                        async with lp_sem:
                            if lp_result.success and lp_result.html:
                                converted = await asyncio.to_thread(
                                    html_converter_service.convert_linked_page_html,
                                    lp_result.html, tab_url, conv_filename_map, page_filename_map,
                                    content_type_map, conv_filename_ext_map,
                                )
                                linked_page_htmls[page_hash] = converted
                                if lp_result.page_url:
                                    linked_page_urls[page_hash] = lp_result.page_url
                            lp_completed += 1
                            pct = int(lp_completed / max(total_linked, 1) * 100)
                            should_flush = lp_completed % 10 == 0 or lp_completed == total_linked
                            await self._update_progress(
                                db, session, "converting_urls", pct,
                                flush=should_flush,
                                lock=db_flush_lock,
                            )

                    # D8 (9.5): return_exceptions=True so every sibling runs
                    # to completion — when failure handling begins below, no
                    # sibling can still flush the shared session, and every
                    # exception is retrieved (none abandoned).
                    lp_outcomes = await asyncio.gather(
                        *[
                            _convert_linked_page_one(ph, lr)
                            for ph, lr in linked_results.items()
                        ],
                        return_exceptions=True,
                    )
                    lp_failures: list[tuple[str, BaseException]] = [
                        (page_hash, outcome)
                        for (page_hash, _lr), outcome in zip(
                            linked_results.items(), lp_outcomes,
                        )
                        if isinstance(outcome, BaseException)
                    ]
                    # Log EACH sibling failure with its page identity before
                    # marshaling the first one into the mainline failure path.
                    for page_hash, exc in lp_failures:
                        logger.error(
                            "Linked-page conversion failed: session=%s "
                            "page_hash=%s page_url=%s exc=%s",
                            session_id, page_hash,
                            getattr(linked_results[page_hash], "page_url", None),
                            exc,
                        )
                    if lp_failures:
                        first_hash, first_exc = lp_failures[0]
                        raise SiblingConversionError(
                            f"linked page conversion failed for page "
                            f"{first_hash} "
                            f"({getattr(linked_results[first_hash], 'page_url', None)})"
                        ) from first_exc

                # ---- Phase 3: Converting CSS files (parallel) ----
                await self._update_progress(db, session, "converting_css", 0)
                css_resources = await self._get_resources_by_prefix(db, session_id, "styles/")
                total_css = len(css_resources)
                if css_resources:
                    css_sem = asyncio.Semaphore(10)
                    css_completed = 0

                    async def _convert_css_one(resource):
                        nonlocal css_completed
                        async with css_sem:
                            await self._convert_css_resource(
                                resource, tab_url, conv_filename_map, session_id,
                                content_type_map, conv_filename_ext_map,
                            )
                            css_completed += 1
                            pct = int(css_completed / max(total_css, 1) * 100)
                            should_flush = css_completed % 10 == 0 or css_completed == total_css
                            await self._update_progress(
                                db, session, "converting_css", pct,
                                flush=should_flush,
                                lock=db_flush_lock,
                            )

                    # D8 (9.5): same isolation contract as the linked-page
                    # fan-out — all siblings finish, each exception is
                    # retrieved and logged with its resource identity, and
                    # the first failure is marshaled to the mainline path.
                    css_outcomes = await asyncio.gather(
                        *[_convert_css_one(r) for r in css_resources],
                        return_exceptions=True,
                    )
                    css_failures: list[tuple[object, BaseException]] = [
                        (resource, outcome)
                        for resource, outcome in zip(css_resources, css_outcomes)
                        if isinstance(outcome, BaseException)
                    ]
                    for resource, exc in css_failures:
                        logger.error(
                            "CSS conversion failed: session=%s local_path=%s "
                            "storage=%s exc=%s",
                            session_id,
                            getattr(resource, "local_path", None),
                            getattr(resource, "storage_path", None),
                            exc,
                        )
                    if css_failures:
                        first_resource, first_exc = css_failures[0]
                        raise SiblingConversionError(
                            f"CSS conversion failed for resource "
                            f"{getattr(first_resource, 'local_path', None)}"
                        ) from first_exc
                await self._update_progress(db, session, "converting_css", 100)

                # ---- Phase 3b: Inline CSS into HTML for file:// compatibility ----
                if not is_single_file:
                    await self._update_progress(db, session, "inlining_css", 0)
                    main_html = await asyncio.to_thread(
                        html_converter_service.inline_css_into_html,
                        main_html, self.storage_root, session_id, conv_filename_map, "./",
                        conv_local_path_to_storage,
                    )
                    # Also inline CSS into linked pages (using ../ path prefix)
                    for page_hash, page_html in linked_page_htmls.items():
                        linked_page_htmls[page_hash] = await asyncio.to_thread(
                            html_converter_service.inline_css_into_html,
                            page_html, self.storage_root, session_id, conv_filename_map, "../",
                            conv_local_path_to_storage,
                        )
                    await self._update_progress(db, session, "inlining_css", 100)

                # ---- Cloud-only assembly branch ----
                # text-native-downloads 4.1 (D5): the cloud push mirrors the
                # local format selection — markdown enabled → the Phase-1b
                # document (same shared converter, still pre-URL-rewrite) is
                # pushed as a markdown document; content-as-text enabled → the
                # uploaded content.txt is pushed as a text document;
                # downloadHtml=false → text-only push (empty html_content, no
                # HTML assets).
                cloud_zip_fallback = False
                if session.pagepocket_user_id:
                    await self._update_progress(db, session, "assembling_zip", 0)
                    # 3.2 — plan comes from the server-side binding stamped on
                    # the session (fallback "free", never omitted).
                    push_plan = getattr(session, "pagepocket_plan", None) or "free"

                    markdown_push = content_md
                    text_push = (
                        self._read_content_txt(session_id) if text_on else None
                    )
                    # multipage-download-fixes 7.1: per-page texts stored by
                    # the POST /content/pages endpoint, keyed by
                    # page_url_hash (literal "main" = main page). The main
                    # entry folds into text_push exactly like the local
                    # branch folds it into content_text — the per-page store
                    # wins when a mixed-version session holds both — so the
                    # main text document survives the extension's switch to
                    # per-page streaming (§3). The remaining linked-page
                    # entries are pushed as PageDocuments.
                    cloud_page_texts: dict[str, str] = {}
                    if text_on:
                        cloud_page_texts = self._read_content_pages(session_id)
                        main_page_text = cloud_page_texts.pop("main", None)
                        if main_page_text is not None:
                            text_push = main_page_text

                    if is_single_file and download_html:
                        # Single-file cloud: produce inlined HTML, push without assets
                        content_text = self._read_content_txt(session_id)
                        html_path = await self._assemble_single_file(
                            session_id, db, session,
                            main_html, tab_url, conv_filename_map, content_text,
                            conv_local_path_to_storage,
                        )
                        if html_path is None:
                            return

                        # Read inlined HTML from disk
                        with open(html_path, "rb") as f:
                            html_bytes = f.read()

                        # Push to cloud with no assets (all inlined)
                        from app.services.archive_client import push_to_archive
                        title = self._extract_title(html_bytes)
                        session.cloud_status = "pending"
                        session.cloud_error = None
                        await db.flush()

                        try:
                            result = await asyncio.to_thread(
                                push_to_archive,
                                user_id=session.pagepocket_user_id,
                                session_id=session_id,
                                url=session.url,
                                title=title,
                                html_content=html_bytes,
                                assets=[],
                                plan=push_plan,
                                markdown_content=(
                                    markdown_push.encode("utf-8")
                                    if markdown_push else None
                                ),
                                text_content=(
                                    text_push.encode("utf-8")
                                    if text_push else None
                                ),
                            )
                            if result.page_id:
                                session.cloud_status = "success"
                                session.cloud_page_id = result.page_id
                                session.cloud_error = None
                                session.cloud_error_code = None
                            else:
                                self._set_cloud_failed(
                                    session, result.error,
                                    getattr(result, "error_code", None),
                                )
                        except Exception as cloud_exc:
                            logger.exception(
                                "Cloud push failed for session %s: %s",
                                session_id, cloud_exc,
                            )
                            self._set_cloud_failed(session, CLOUD_PUSH_FAILED_ERROR)

                        # The inlined HTML is only a push payload; the raw
                        # session resources (kept until expires_at) are what
                        # the fallback ZIP build below regenerates from, so
                        # removing the temp file is safe in both outcomes.
                        try:
                            os.remove(html_path)
                        except OSError:
                            pass

                        if session.cloud_status == "failed":
                            # Cloud-failure ZIP fallback: fall through to the
                            # normal (non-cloud) Phase 4 assembly below.
                            cloud_zip_fallback = True
                        else:
                            session.status = "ready"
                            session.assembly_phase = None
                            session.assembly_progress_pct = None
                            session.zip_path = None
                            # 1.2/1.6/3.2: a single-file cloud push inlines
                            # the snapshot's resources — account late
                            # arrivals and persist the integrity object
                            # before marking ready.
                            await self._account_and_persist_integrity(
                                db, session, session_id, snapshot_count, integrity,
                                include_resources=True,
                            )
                            await db.flush()
                            logger.info(
                                "Cloud single-file assembly complete: session=%s cloud_status=%s",
                                session_id, session.cloud_status,
                            )
                    else:
                        # Multi-file cloud: push processed HTML + assets.
                        # Text-only cloud (downloadHtml=false with singleFile
                        # unset — singleFile implies HTML delivery, so it can
                        # no longer land here) pushes only the text documents
                        # from here.
                        try:
                            await self._assemble_cloud_push(
                                session_id, db, session,
                                main_html, linked_page_htmls, page_hash_to_filename,
                                plan=push_plan,
                                archive_paths=archive_path_by_resource_id,
                                download_html=download_html,
                                markdown_content=markdown_push,
                                text_content=text_push,
                                integrity=integrity,
                                snapshot_resources=all_resources,
                                page_md_list=page_md_list,
                                page_text_list=cloud_page_texts,
                                linked_results=linked_results,
                                zip_fallback=True,
                            )
                        except Exception as cloud_exc:
                            # Unexpected failure while preparing/pushing the
                            # cloud payload: treat as a failed push and fall
                            # back to the local ZIP instead of failing the
                            # whole session.
                            logger.exception(
                                "Cloud push preparation failed for session %s: %s",
                                session_id, cloud_exc,
                            )
                            self._set_cloud_failed(session, CLOUD_PUSH_FAILED_ERROR)
                        if session.cloud_status == "failed":
                            cloud_zip_fallback = True
                        # 1.6/3.2: persist integrity after the push. This
                        # covers every _assemble_cloud_push outcome (success,
                        # push failure, and its early pre-flight /
                        # nothing-to-push returns — each already marked the
                        # session ready and flushed): the merge below updates
                        # the options JSON and the flush persists it, without
                        # touching cloud_status semantics. Whether resources
                        # are represented at all follows the push shape:
                        # HTML pushes assets, a gallery push pushes images,
                        # a text-only push represents no resources by design.
                        if cloud_zip_fallback:
                            # The fallback ZIP assembly (Phase 4) accounts
                            # integrity for the artifact it actually builds.
                            pass
                        else:
                            if download_html:
                                includes_resources = True
                            elif (
                                content_md is None
                                and text_push is None
                                and not page_md_list
                                and not cloud_page_texts
                            ):
                                # No document at all → the images-only/gallery
                                # shape represents its image resources. A push
                                # carrying per-page documents (7.1) is a
                                # text/markdown push: no resources by design.
                                includes_resources = bool(self._image_resources(
                                    all_resources, archive_path_by_resource_id,
                                ))
                            else:
                                includes_resources = False
                            await self._account_and_persist_integrity(
                                db, session, session_id, snapshot_count, integrity,
                                include_resources=includes_resources,
                            )
                            await db.flush()
                    if not cloud_zip_fallback:
                        return
                    logger.warning(
                        "Cloud push failed (%s) — building fallback ZIP: session=%s",
                        session.cloud_error_code, session_id,
                    )

                # ---- Phase 4: Assembling output (non-cloud) ----
                await self._update_progress(db, session, "assembling_zip", 0)

                # Read content.txt if present
                content_text = self._read_content_txt(session_id)

                # multipage-download-fixes 2.2: per-page texts stored by the
                # POST /content/pages endpoint, keyed by page_url_hash
                # ("main" = main page). Loaded only when text output is on —
                # HTML-mode artifacts are unchanged by this feature.
                page_text_list: dict[str, str] = {}
                if text_on:
                    page_text_list = self._read_content_pages(session_id)
                    # The main page's text lives under the "main" key and is
                    # the same document the legacy append endpoint stored as
                    # content.txt — fold it into content_text so the raw
                    # single-file delivery and downstream consumers see one
                    # main-text value. Prefer the per-page store when a
                    # mixed-version session somehow holds both.
                    main_page_text = page_text_list.pop("main", None)
                    if main_page_text is not None:
                        content_text = main_page_text

                # Does the artifact represent resources at all? Single-file
                # output inlines them; text-only output (below) excludes
                # resources by design, so post-snapshot late arrivals are
                # not "missing" there (3.2).
                artifact_includes_resources = True
                if not download_html:
                    # text-native-downloads 3.2: text-only assembly — no
                    # index.html and no HTML-only extras. Applies only when
                    # HTML is off and singleFile is not set (singleFile
                    # implies HTML delivery, see the options coercion above).
                    #
                    # Round 9: a session with NO text document at all but
                    # captured image resources is images-only, not empty —
                    # build a local gallery ZIP instead of failing in
                    # text-only assembly (the local mirror of the Round 8
                    # cloud gallery push). Only the truly-nothing case (no
                    # documents AND no image resources) falls through to the
                    # text-only failure path.
                    has_text_document = (
                        content_md is not None
                        or content_text is not None
                        or bool(page_md_list)
                        or bool(page_text_list)
                    )
                    # Images-only ZIP represents its image resources;
                    # text-only output excludes resources by design, so
                    # post-snapshot late arrivals are not "missing" there.
                    artifact_includes_resources = False
                    image_resources = (
                        self._image_resources(
                            all_resources, archive_path_by_resource_id,
                            integrity=integrity,
                        )
                        if not has_text_document
                        else []
                    )
                    if image_resources:
                        output_path = await self._assemble_images_only_zip(
                            session_id, db, session,
                            main_html=main_html,
                            image_resources=image_resources,
                            archive_paths=archive_path_by_resource_id,
                            integrity=integrity,
                        )
                    else:
                        output_path = await self._assemble_text_only(
                            session_id, db, session,
                            content_md=content_md,
                            content_text=content_text,
                            page_md_list=page_md_list,
                            page_hash_to_filename=page_hash_to_filename,
                            page_text_list=page_text_list,
                        )
                elif is_single_file:
                    # v1 (download-as-markdown D7): single-file output does not
                    # embed markdown — the option is forced off under singleFile
                    # by the extension's validation and is intentionally ignored
                    # here, so `content_md` (if computed) is never consumed.
                    output_path = await self._assemble_single_file(
                        session_id, db, session,
                        main_html, tab_url, conv_filename_map, content_text,
                        conv_local_path_to_storage,
                    )
                else:
                    output_path = await self._assemble_zip(
                        session_id, db, session,
                        main_html, linked_page_htmls, linked_page_urls,
                        page_hash_to_filename, conv_filename_map, content_text,
                        all_resources,
                        archive_paths=archive_path_by_resource_id,
                        content_md=content_md,
                        page_md_list=page_md_list,
                        integrity=integrity,
                    )

                if output_path is None:
                    return  # already marked failed

                # 1.2/3.2: account post-snapshot late arrivals and merge the
                # integrity object into the session options JSON before the
                # session is marked ready (finalize-owned fields preserved).
                await self._account_and_persist_integrity(
                    db, session, session_id, snapshot_count, integrity,
                    include_resources=artifact_includes_resources,
                )

                # Mark session as ready
                session.status = "ready"
                session.zip_path = output_path
                session.assembly_phase = None
                session.assembly_progress_pct = None
                await db.flush()

                # Per-client quota: the final ZIP / single-file output is
                # stored bytes too — bill it to sessions.total_size (the
                # session row delete/eviction releases it).
                try:
                    from app.services.quota import add_session_bytes
                    output_bytes = os.path.getsize(output_path)
                    await add_session_bytes(db, session_id, output_bytes)
                except Exception:  # noqa: BLE001 - accounting must not fail assembly
                    logger.warning(
                        "Could not account assembled output for quota: %s",
                        output_path, exc_info=True,
                    )

                logger.info(
                    "Assembly complete: session=%s output=%s",
                    session_id, output_path,
                )

        except asyncio.CancelledError:
            logger.info("Assembly cancelled for session %s", session_id)
            # Clean up partial output
            await self._cleanup_on_cancel(session_id, db_session_factory)
            raise
        except Exception as exc:
            logger.exception("Assembly failed for session %s: %s", session_id, exc)
            try:
                async with db_session_factory() as db:
                    session = await self._get_session(db, session_id)
                    if session:
                        # Sibling-conversion messages name only the failing
                        # resource/page (the raw cause is logged above);
                        # anything else is replaced by a generic message.
                        reason = (
                            str(exc)
                            if isinstance(exc, SiblingConversionError)
                            else ASSEMBLY_FAILED_ERROR
                        )
                        await self._mark_failed(db, session, reason)
            except Exception:
                logger.exception(
                    "Failed to mark session %s as failed after assembly error",
                    session_id,
                )
        finally:
            assembly_task_manager.unregister(session_id)

    # ------------------------------------------------------------------
    # ZIP assembly (6.1, 6.2, 6.3)
    # ------------------------------------------------------------------

    async def _assemble_zip(
        self,
        session_id: str,
        db,
        session,
        main_html: str,
        linked_page_htmls: dict[str, str],
        linked_page_urls: dict[str, str],
        page_hash_to_filename: dict[str, str],
        filename_map: dict[str, str],
        content_text: Optional[str],
        all_resources: list | None = None,
        archive_paths: Optional[dict[str, str]] = None,
        content_md: Optional[str] = None,
        page_md_list: Optional[dict[str, str]] = None,
        integrity: Optional[AssemblyIntegrity] = None,
    ) -> Optional[str]:
        """Assemble a ZIP archive with the correct directory structure.

        Structure:
          index.html          – merged main page
          content.txt         – text content (if uploaded)
          content.md          – main page markdown (when the
                                downloadContentAsMarkdown option is on)
          images/             – image resources
          styles/             – CSS files
          scripts/            – JS files
          fonts/              – font files
          documents/          – document resources
          pages/              – linked page HTML files (+ .md when the
                                markdown option is on)

        ``archive_paths`` (3.7): resource id → final archive path from
        ``resolve_archive_path_collisions``; colliding paths carry a stable
        hash suffix so no resource silently overwrites another and the HTML
        references (already rewritten by the same pass) still resolve.

        server-runtime-reliability D6: the event loop never performs
        archive writing or compression. This coroutine gathers every input
        up front into an immutable :class:`_ZipWritePlan` (DB reads,
        resource membership, already-converted HTML/text payloads), runs
        the pure sync :func:`_write_zip` via ``asyncio.to_thread``, and
        polls the worker's thread-safe progress counter to persist the
        progress updates on the event loop with the same batched flush
        cadence as before.
        """
        session_dir = os.path.join(self.storage_root, session_id)
        zip_filename = generate_safe_filename(session.url, ".zip")
        zip_path = os.path.join(session_dir, zip_filename)

        # D1 (1.1): every silent skip below is counted, never fatal — a
        # partial archive stays a valid artifact. Callers that don't pass
        # an accumulator get a throwaway one so the counting is uniform.
        integrity = integrity or AssemblyIntegrity()

        # ---- Gather phase (event loop): DB reads + plan freeze (D6) ----
        resources = all_resources if all_resources is not None else await self._get_all_resources(db, session_id)
        plan = self._build_zip_plan(
            session_id=session_id,
            zip_path=zip_path,
            main_html=main_html,
            resources=resources,
            linked_page_htmls=linked_page_htmls,
            page_hash_to_filename=page_hash_to_filename,
            archive_paths=archive_paths,
            content_text=content_text,
            content_md=content_md,
            page_md_list=page_md_list,
            integrity=integrity,
        )

        try:
            # ---- Write phase (worker thread, server-runtime-reliability D6) ----
            # Propagates a worker exception to the error handling below
            # unchanged (6.6): session marked failed, partial file removed.
            failed_writes = await self._run_zip_writer(db, session, plan)
            if failed_writes:
                integrity.count_failed(failed_writes)

            await self._update_progress(db, session, "assembling_zip", 100)
            return zip_path

        except Exception as exc:
            # Clean up partial ZIP (6.6)
            if os.path.exists(zip_path):
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
            logger.error("ZIP assembly error: session=%s exc=%r", session_id, exc)
            await self._mark_failed(db, session, "ZIP assembly failed")
            return None

    async def _run_zip_writer(self, db, session, plan: _ZipWritePlan) -> int:
        """Shared write phase of every ZIP branch (server-runtime-reliability D6).

        Runs the pure sync :func:`_write_zip` in a worker thread via
        ``asyncio.to_thread``, polls the thread-safe progress counter while
        it writes and performs the batched DB progress updates ON THE EVENT
        LOOP with the plan's precomputed flush flags ("Batched Assembly
        Progress Updates" cadence unchanged — flush every 10 steps and at
        phase boundaries; the DB session is never touched in the worker).

        Returns the worker's failed-resource-write count (counted, never
        fatal). A worker exception propagates to the caller's existing
        error handling unchanged (6.6): session marked failed, partial
        archive removed.
        """
        bridge = _ProgressBridge()
        writer_task = asyncio.create_task(
            asyncio.to_thread(_write_zip, plan, bridge.report),
        )
        # If this coroutine is abandoned mid-write (e.g. assembly
        # cancellation), the worker thread still runs to completion;
        # the done callback retrieves its outcome so an unretrieved
        # task exception can never be logged as a spurious warning.
        writer_task.add_done_callback(_consume_writer_outcome)

        while True:
            writer_done = writer_task.done()
            for steps_done in bridge.drain():
                checkpoint = plan.checkpoints.get(steps_done)
                if checkpoint is None:  # pragma: no cover — plan invariant
                    continue
                pct, flush = checkpoint
                await self._update_progress(
                    db, session, "assembling_zip", pct,
                    flush=flush,
                )
            if writer_done:
                break
            await asyncio.sleep(ZIP_PROGRESS_POLL_SECONDS)

        return writer_task.result()

    def _build_zip_plan(
        self,
        *,
        session_id: str,
        zip_path: str,
        main_html: str,
        resources: list,
        linked_page_htmls: dict[str, str],
        page_hash_to_filename: dict[str, str],
        archive_paths: Optional[dict[str, str]],
        content_text: Optional[str],
        content_md: Optional[str],
        page_md_list: Optional[dict[str, str]],
        integrity: AssemblyIntegrity,
    ) -> _ZipWritePlan:
        """Freeze the full archive plan before the worker thread starts (D6).

        Mirrors the write order and progress accounting of the previous
        inline loop exactly: membership decisions (blank local path,
        unsafe/blank sanitized path, missing file on disk) are made here
        on the event loop — counted as missing, never fatal (D1/1.1,
        6.6) — and every remaining write is captured as a resolved action
        with its progress checkpoint (pct + batched flush flag). The
        worker thread receives the immutable result and never touches the
        DB session or the ORM objects again.
        """
        builder = _ZipPlanBuilder(
            total_steps=len(resources) + len(linked_page_htmls) + 2,  # +index.html +content.txt
        )

        # 1. Write index.html
        builder.write("index.html", payload=main_html)
        builder.progress(flush=True)

        # 2. Write content.txt if present (6.3)
        if content_text is not None:
            builder.write("content.txt", payload=content_text)
            builder.progress(flush=True)

        # 2b. Write content.md if the markdown option produced one
        # (download-as-markdown): main-page markdown in the ZIP root,
        # next to content.txt. When the option is off (or conversion
        # failed per that change's D6) `content_md` is None and nothing
        # is written.
        if content_md is not None:
            builder.write("content.md", payload=content_md)
            builder.progress(flush=True)

        # 3. Plan resources at their designated paths (6.2)
        batch_size = 10
        for i, resource in enumerate(resources):
            local_path = resource.local_path
            if not local_path:
                # Skip resources without a local path — counted
                # as missing from the archive (D1/1.1).
                integrity.count_missing()
                builder.silent_step()  # silent step: no progress update
                continue

            # Final archive path (3.7 collision dedup when provided),
            # sanitized to prevent path traversal (6.4)
            preresolved = (archive_paths or {}).get(
                getattr(resource, "id", ""), None
            )
            safe_path = sanitize_zip_path(preresolved or local_path)
            if not safe_path:
                # Blank/unsafe sanitized path — same missing class.
                integrity.count_missing()
                builder.silent_step()
                continue

            storage_path = resource.storage_path
            if not os.path.isfile(storage_path):
                # Missing resource — skip with warning (6.6),
                # counted as missing (D1/1.1).
                integrity.count_missing()
                logger.warning(
                    "Missing resource file skipped: session=%s path=%s storage=%s",
                    session_id, safe_path, storage_path,
                )
                builder.silent_step()
                continue

            builder.write(safe_path, storage_path=storage_path)
            builder.progress(
                flush=(i + 1) % batch_size == 0 or (i + 1) == len(resources),
            )

        # 4. Plan linked pages in pages/ directory (6.2)
        # Use pre-computed filenames (with collision dedup) from assemble_session()
        for j, (page_hash, page_html) in enumerate(linked_page_htmls.items()):
            filename = page_hash_to_filename.get(page_hash, f"{page_hash}.html")
            page_filename = sanitize_zip_path(f"pages/{filename}")
            if page_filename:
                builder.write(page_filename, payload=page_html)
            # 4b. Per-page markdown beside the .html (download-as-markdown
            # D4): same hash/filename mapping with a .md extension. The
            # markdown strings are PRE-CONVERTED in assemble_session()
            # from the pre-rewrite page HTML (that change's D2 — original
            # absolute URLs, never archive-relative paths). Per-page
            # failure isolation: a page whose conversion failed has no
            # entry in `page_md_list`, so only its .md is omitted.
            page_md = (page_md_list or {}).get(page_hash)
            if page_md is not None and page_filename:
                md_filename = markdown_zip_path_for(page_filename)
                if md_filename:
                    builder.write(md_filename, payload=page_md)
            builder.progress(
                flush=(j + 1) % batch_size == 0 or (j + 1) == len(linked_page_htmls),
            )

        return builder.build(session_id=session_id, zip_path=zip_path)

    # ------------------------------------------------------------------
    # Images-only local assembly (Round 9)
    # ------------------------------------------------------------------

    @staticmethod
    def _image_resources(
        resources: list,
        archive_paths: Optional[dict],
        integrity: Optional[AssemblyIntegrity] = None,
    ) -> list:
        """Filter a session's image resources (Round 9).

        Same predicate as the Round 8 cloud gallery filter: the final
        archive path sits under ``images/`` or the declared content type
        is an image MIME. ``archive_paths`` is the 3.7 resource id →
        final archive path map, so collision-suffixed entries are judged
        by the path that would actually be written to the artifact.
        Resources without a local path or storage path can never be
        written and are excluded up front — counted as missing from the
        artifact when an ``integrity`` accumulator is provided (D1/1.1;
        image-MIME only, since non-images are excluded by design here).
        """
        image_resources: list = []
        for r in resources:
            if not r.local_path or not r.storage_path:
                if integrity is not None and (r.content_type or "").lower().startswith("image/"):
                    integrity.count_missing()
                continue
            archive_name = (
                (archive_paths or {}).get(getattr(r, "id", ""), None)
                or r.local_path
            )
            content_type = (r.content_type or "").lower()
            if content_type.startswith("image/") or archive_name.startswith("images/"):
                image_resources.append(r)
        return image_resources

    async def _assemble_images_only_zip(
        self,
        session_id: str,
        db,
        session,
        *,
        main_html: str,
        image_resources: list,
        archive_paths: Optional[dict[str, str]] = None,
        integrity: Optional[AssemblyIntegrity] = None,
    ) -> Optional[str]:
        """Assemble a local images-only artifact (Round 9).

        A session with ``downloadHtml=false`` that produced no text
        document but DID capture image resources builds a browsable ZIP
        instead of failing in text-only assembly: a generated gallery
        ``index.html`` at the ZIP root (the same ``_build_gallery_html`` /
        ``_gallery_title`` pair as the Round 8 cloud gallery push) plus
        every image resource at its regular archive path — the exact
        ``sanitize_zip_path(preresolved or local_path)`` entries the
        ``_assemble_zip`` resource pass would write (``images/`` tree,
        3.7 collision dedup applied), so the gallery ``<img src>``
        references resolve inside the archive with no path logic of its
        own. Missing/unreadable files are skipped with the same 6.6 rule
        as ``_assemble_zip``. The caller only routes sessions that have
        image resources, and the gallery document itself is always
        written, so an empty artifact is not possible here.
        """
        session_dir = os.path.join(self.storage_root, session_id)
        zip_filename = generate_safe_filename(session.url, ".zip")
        zip_path = os.path.join(session_dir, zip_filename)

        # D1 (1.1): same honesty accounting as _assemble_zip — skips are
        # counted, never fatal.
        integrity = integrity or AssemblyIntegrity()

        # Resolve final archive entries up front so the gallery <img> srcs
        # and the written ZIP entries can never drift apart. Stable
        # ordering: sort by archive path (same rule as the cloud gallery).
        entries: list[tuple[str, str]] = []  # (archive_path, storage_path)
        for resource in image_resources:
            preresolved = (archive_paths or {}).get(
                getattr(resource, "id", ""), None
            )
            safe_path = sanitize_zip_path(preresolved or resource.local_path)
            if not safe_path:
                integrity.count_missing()
                continue
            if not os.path.isfile(resource.storage_path):
                integrity.count_missing()
                logger.warning(
                    "Missing resource file skipped: session=%s path=%s storage=%s",
                    session_id, safe_path, resource.storage_path,
                )
                continue
            entries.append((safe_path, resource.storage_path))
        entries.sort(key=lambda entry: entry[0])

        gallery_title = self._gallery_title(main_html, session.url)
        gallery_html = self._build_gallery_html(
            gallery_title, [path for path, _storage in entries],
        )

        # server-runtime-reliability D6: freeze the archive plan on the
        # event loop and hand it to the threaded writer — the same plan/
        # worker/progress-bridge machinery as `_assemble_zip` (task 4.1).
        plan = self._build_images_only_zip_plan(
            session_id=session_id,
            zip_path=zip_path,
            gallery_html=gallery_html,
            entries=entries,
        )

        try:
            # A worker exception propagates to the error handling below
            # unchanged (6.6): session marked failed, partial file removed.
            failed_writes = await self._run_zip_writer(db, session, plan)
            if failed_writes:
                integrity.count_failed(failed_writes)

            await self._update_progress(db, session, "assembling_zip", 100)
            return zip_path

        except Exception as exc:
            # Clean up partial ZIP (6.6)
            if os.path.exists(zip_path):
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
            logger.error("Images-only ZIP assembly error: session=%s exc=%r", session_id, exc)
            await self._mark_failed(db, session, "Images-only ZIP assembly failed")
            return None

    def _build_images_only_zip_plan(
        self,
        *,
        session_id: str,
        zip_path: str,
        gallery_html: str,
        entries: list[tuple[str, str]],
    ) -> _ZipWritePlan:
        """Freeze the images-only (gallery) archive plan (D6 threaded writer).

        Mirrors the previous inline loop exactly: the gallery
        ``index.html`` first (boundary flush), then one progress step per
        image entry with a DB flush every 10 entries and at the last one.
        Entry resolution and its missing-skip accounting already happened
        in the gather phase above, so the worker only reads bytes from
        disk — never the DB session or ORM objects.
        """
        builder = _ZipPlanBuilder(total_steps=len(entries) + 1)  # +index.html

        # 1. The gallery index.html
        builder.write("index.html", payload=gallery_html)
        builder.progress(flush=True)

        # 2. Image resources at their designated paths (6.2)
        batch_size = 10
        for i, (safe_path, storage_path) in enumerate(entries):
            builder.write(safe_path, storage_path=storage_path)
            builder.progress(
                flush=(i + 1) % batch_size == 0 or (i + 1) == len(entries),
            )

        return builder.build(session_id=session_id, zip_path=zip_path)

    # ------------------------------------------------------------------
    # Text-only assembly (text-native-downloads 3.2)
    # ------------------------------------------------------------------

    async def _assemble_text_only(
        self,
        session_id: str,
        db,
        session,
        *,
        content_md: Optional[str],
        content_text: Optional[str],
        page_md_list: dict[str, str],
        page_hash_to_filename: dict[str, str],
        page_text_list: Optional[dict[str, str]] = None,
    ) -> Optional[str]:
        """Assemble a text-only artifact — no index.html, no HTML-only extras.

        ``downloadHtml=false`` (text-native-downloads): the artifact contains
        one file per produced text document — ``content.md`` (markdown
        option), ``content.txt`` (uploaded extracted text), a
        ``pages/<name>.md`` sibling per linked page whose markdown conversion
        succeeded, and — multipage-download-fixes 2.4 (D6) — a
        ``pages/<name>.txt`` per linked page with stored per-page text, plus
        the main page's text as ``index.txt`` once linked-page texts exist
        (legacy runs without per-page texts keep the ``content.txt`` name).
        ``pages/<name>.txt`` reuses the collision-resolved filename the
        linked-page HTML loop produced for the page (``text_zip_path_for``
        extension swap), so ``pages/about.html`` / ``pages/about.md`` /
        ``pages/about-c3d4.txt`` share the slug base; a page with no captured
        URL falls back to ``pages/<page_url_hash>.txt``. Images/styles/
        scripts are HTML-rendering extras and are excluded, as are the linked
        pages' HTML documents.

        Output shape (design D3): exactly one document → raw file on disk
        (plus ``outputFilename`` / ``outputContentType`` recorded on the
        session options so result/status payloads report
        ``output_type="file"``); more than one → ZIP as usual. A text-only
        session that produced no text document at all (markdown conversion
        failed per D6 and nothing was uploaded) fails with a clear error —
        delivering an empty artifact would be silently wrong.
        """
        page_text_list = page_text_list or {}
        files: list[tuple[str, str]] = []
        if content_md is not None:
            files.append(("content.md", content_md))
        if content_text is not None:
            # D6: with linked-page texts present, the main page's text ships
            # as ``index.txt`` (one file per page model). Sessions without
            # per-page texts — every legacy run — keep ``content.txt``.
            main_name = "index.txt" if page_text_list else "content.txt"
            files.append((main_name, content_text))
        for page_hash, page_md in page_md_list.items():
            page_filename = page_hash_to_filename.get(page_hash, f"{page_hash}.html")
            md_path = markdown_zip_path_for(f"pages/{page_filename}")
            if md_path:
                files.append((md_path, page_md))
        for page_hash, page_text in page_text_list.items():
            page_filename = page_hash_to_filename.get(page_hash, f"{page_hash}.html")
            txt_path = text_zip_path_for(f"pages/{page_filename}")
            if txt_path:
                files.append((txt_path, page_text))

        if not files:
            # Round 9: with the images-only branch handled by the caller's
            # routing, reaching this guard means the session selected no
            # document format AND captured no image resources — fail with
            # the cloud-aligned explicit error.
            await self._mark_failed(
                db, session, LOCAL_NOTHING_TO_ASSEMBLE_ERROR,
            )
            return None

        session_dir = os.path.join(self.storage_root, session_id)

        # Single document → raw file delivery (design D3). A linked-page
        # ``pages/<name>.md`` is delivered flattened (basename) — the session
        # directory holds exactly one file, so no collision is possible.
        if len(files) == 1:
            archive_name, text = files[0]
            flat_name = os.path.basename(archive_name)
            out_path = os.path.join(session_dir, flat_name)
            try:
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(text)
            except OSError as exc:
                logger.error("Text-only assembly error: session=%s exc=%r", session_id, exc)
                await self._mark_failed(
                    db, session, "Text-only assembly failed"
                )
                return None
            session.options = {
                **(session.options or {}),
                "outputFilename": flat_name,
                "outputContentType": output_content_type_for(flat_name),
            }
            await self._update_progress(db, session, "assembling_zip", 100)
            return out_path

        # Multiple documents → ZIP (same compression envelope as the HTML
        # zip). server-runtime-reliability D6: the archive writes run in
        # the shared threaded writer. This branch reports no step-wise
        # progress — exactly as before, only the final boundary flush
        # after the archive is written.
        zip_filename = generate_safe_filename(session.url, ".zip")
        zip_path = os.path.join(session_dir, zip_filename)
        plan = self._build_text_zip_plan(
            session_id=session_id,
            zip_path=zip_path,
            files=files,
        )
        try:
            # A worker exception propagates to the error handling below
            # unchanged (6.6): session marked failed, partial file removed.
            await self._run_zip_writer(db, session, plan)
        except Exception as exc:
            if os.path.exists(zip_path):
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
            logger.error("Text-only ZIP assembly error: session=%s exc=%r", session_id, exc)
            await self._mark_failed(
                db, session, "Text-only ZIP assembly failed"
            )
            return None
        await self._update_progress(db, session, "assembling_zip", 100)
        return zip_path

    def _build_text_zip_plan(
        self,
        *,
        session_id: str,
        zip_path: str,
        files: list[tuple[str, str]],
    ) -> _ZipWritePlan:
        """Freeze the text-only multi-document archive plan (D6 threaded writer).

        Mirrors the previous inline loop exactly: one ``writestr`` per
        text document at its sanitized archive path; a document whose
        sanitized path is blank is skipped silently (no integrity
        counting in this branch, as before). No progress checkpoints —
        the branch never updates progress during writing; the final
        100% boundary flush stays in the caller.
        """
        builder = _ZipPlanBuilder(total_steps=len(files))
        for archive_name, text in files:
            safe_name = sanitize_zip_path(archive_name)
            if safe_name:
                builder.write(safe_name, payload=text)
        return builder.build(session_id=session_id, zip_path=zip_path)

    # ------------------------------------------------------------------
    # Single-file HTML assembly (6.5)
    # ------------------------------------------------------------------

    async def _assemble_single_file(
        self,
        session_id: str,
        db,
        session,
        main_html: str,
        tab_url: str,
        filename_map: dict[str, str],
        content_text: Optional[str],
        local_path_to_storage: Optional[dict[str, str]] = None,
    ) -> Optional[str]:
        """Assemble a single self-contained HTML file with all resources inlined.

        Per spec (6.5):
        - Read resources from disk, inline all CSS/JS/images/fonts as base64
        - Ignore linked pages
        - Escape '--' in content.txt before injecting as HTML comment
        - Output .html instead of .zip
        - Use streaming/generator assembly to prevent RAM spikes
        """
        session_dir = os.path.join(self.storage_root, session_id)
        html_filename = generate_safe_filename(session.url, ".html")
        html_path = os.path.join(session_dir, html_filename)

        try:
            # Write single-file HTML to disk using streaming writer
            # This avoids holding both the soup tree and the full output
            # string in memory simultaneously (6.5 streaming requirement).
            await asyncio.to_thread(
                html_converter_service.write_single_file_to_disk,
                main_html, tab_url, self.storage_root, session_id,
                html_path, filename_map, local_path_to_storage,
            )
            await self._update_progress(db, session, "assembling_zip", 50)

            # Embed content.txt if present (6.5 spec). The read-modify-write
            # of the (possibly large) inlined HTML is synchronous file I/O,
            # so it runs in a worker thread like the main single-file write
            # above — the event loop never performs the file writes
            # (server-runtime-reliability D6, task 4.3).
            if content_text is not None:
                await asyncio.to_thread(
                    self._embed_content_txt, html_path, content_text,
                )

            await self._update_progress(db, session, "assembling_zip", 100)

            return html_path

        except Exception as exc:
            if os.path.exists(html_path):
                try:
                    os.remove(html_path)
                except OSError:
                    pass
            logger.error("Single-file assembly error: session=%s exc=%r", session_id, exc)
            await self._mark_failed(db, session, "Single-file assembly failed")
            return None

    # ------------------------------------------------------------------
    # Cloud-only assembly (replaces ZIP for cloud sessions)
    # ------------------------------------------------------------------

    @staticmethod
    def _set_cloud_failed(
        session, error: Optional[str], code: Optional[str] = None,
    ) -> None:
        """Record a failed cloud push: status, user-safe message and class."""
        session.cloud_status = "failed"
        session.cloud_error = error
        session.cloud_error_code = code or "upload_failed"

    async def _finish_cloud_failure(self, db, session, zip_fallback: bool) -> None:
        """Settle a failed cloud push.

        Without ``zip_fallback`` the session is marked ready with no output
        (legacy push-only behaviour). With it the session stays in assembly
        so the caller builds the fallback ZIP and only then goes ready.
        """
        if not zip_fallback:
            session.status = "ready"
            session.assembly_phase = None
            session.assembly_progress_pct = None
            session.zip_path = None
        await db.flush()

    async def _assemble_cloud_push(
        self,
        session_id: str,
        db,
        session,
        main_html: str,
        linked_page_htmls: dict[str, str],
        page_hash_to_filename: dict[str, str],
        plan: Optional[str] = None,
        archive_paths: Optional[dict[str, str]] = None,
        download_html: bool = True,
        markdown_content: Optional[str] = None,
        text_content: Optional[str] = None,
        integrity: Optional[AssemblyIntegrity] = None,
        snapshot_resources: Optional[list] = None,
        page_md_list: Optional[dict[str, str]] = None,
        page_text_list: Optional[dict[str, str]] = None,
        linked_results: Optional[dict] = None,
        zip_fallback: bool = False,
    ) -> None:
        """Push processed HTML + assets to PagePocket cloud (no local file).

        ``zip_fallback=True`` (production path): on ANY failure the session is
        left in ``assembling`` (cloud_status="failed" + cloud_error_code set)
        so the caller can build the normal ZIP; it is not marked ready here.

        Encodes main_html as UTF-8, builds asset list from session
        resources, appends linked page HTMLs, calls push_to_archive(),
        and updates session cloud fields.

        ``plan`` (3.2) comes from the server-side client binding and is
        always forwarded — never omitted, never client-supplied. When the
        caller does not pass one, it is resolved from the binding stamped on
        the session, falling back to "free".

        text-native-downloads 4.1 (D5): ``markdown_content`` (the Phase-1b
        document, pre-URL-rewrite) and ``text_content`` (the uploaded
        content.txt) are pushed as text documents when the matching format
        is selected. ``download_html=False`` means a text-only push: empty
        ``html_content`` and no HTML assets (assets and linked-page HTML
        documents exist solely to render HTML).

        Round 8 (images-only cloud sessions): a push with no document at
        all (``download_html=False``, no markdown, no text) that DID
        capture image resources pushes a generated gallery page instead —
        a self-contained inline-styled grid with one ``<img>`` per pushed
        image asset, each ``src`` matching the pushed asset filename
        exactly (percent-encoded for URL/attribute safety). Only when
        there are neither documents nor images does the push fail, with
        ``CLOUD_NOTHING_TO_PUSH_ERROR``. The gallery is push-only: the
        cloud branch still never builds a local ZIP.

        6.2 hardening: the push payload is accounted BEFORE assets are read
        from disk (stat-only manifest + in-RAM HTML sizes), so an oversize
        session fails in milliseconds with a precise quota-style error
        instead of materializing the whole payload and dying after
        3 × 600 s of deterministic message-size retries. Assets are then
        read in bounded-parallel batches, and the in-flight push is
        surfaced via the existing assembly progress mechanism.

        D1 (1.6): when the caller supplies ``integrity`` +
        ``snapshot_resources`` (the production path), resources that
        cannot become pushed assets are counted — blank local/storage
        path and missing file as ``assembly_missing``, read-phase
        failures (candidate files minus built assets) as
        ``assembly_failed`` — without touching ``cloud_status``
        semantics. The caller persists the totals after this returns,
        which also covers the early pre-flight returns below.

        multipage-download-fixes 7.1 (D7): ``page_md_list`` (linked-page
        markdown keyed by page_url_hash) and ``page_text_list`` (per-page
        texts from the POST /content/pages store) travel as per-page
        ``PageDocument`` entries — path/title/url/content_format/data —
        in EVERY mode where they exist, including ``download_html=False``
        runs whose push previously carried no subpage content at all.
        Pages are DOCUMENTS, not assets: the ``CLOUD_MAX_ASSETS`` count
        and its pre-flight rejection are unaffected, while their bytes
        DO count toward the payload-size pre-flight. ``linked_results``
        (the merge results) supply each page's original URL and merged
        HTML — the HTML is the manifest title source (7.2), falling back
        to the page's slug base name.
        """
        from app.services import archive_client as archive_client_mod
        from app.services.archive_client import (
            CloudPayloadTooLargeError,
            format_mb,
            push_to_archive,
        )

        push_plan = plan or getattr(session, "pagepocket_plan", None) or "free"

        # D1 (1.6): callers without an accumulator (unit tests calling this
        # method directly) get a throwaway one — counting stays uniform and
        # persistence stays with the caller.
        integrity = integrity or AssemblyIntegrity()

        # text-native-downloads 4.1: HTML off ⇒ text-only push (empty
        # html_content, no assets). The page title comes from the HTML when
        # present, else from the markdown's first H1.
        html_bytes = main_html.encode("utf-8") if download_html else b""
        title = self._extract_title(html_bytes)
        if not title:
            title = self._extract_title_from_markdown(markdown_content)

        markdown_bytes = markdown_content.encode("utf-8") if markdown_content else None
        text_bytes = text_content.encode("utf-8") if text_content else None

        # multipage-download-fixes 7.1: build the per-page document set.
        # Linked-page markdown maps to pages/<slug>.md and per-page texts
        # to pages/<slug>.txt over the collision-resolved HTML filenames —
        # the same slug bases as the local zip layouts. Built in every
        # mode where the documents exist (when HTML is on they accompany
        # the html assets).
        page_documents = self._build_cloud_page_documents(
            page_md_list, page_text_list, page_hash_to_filename,
            linked_results,
        )

        # Zero-document guard (Round 8): with no HTML/markdown/text document
        # the archive data model has nothing to store — UNLESS the session
        # captured image resources, in which case a self-contained gallery
        # page is pushed instead (push-only: the cloud branch never builds
        # a local ZIP), or per-page documents exist (7.1 — subpage content
        # alone is a valid push). With neither documents nor images, fail
        # here with a precise error instead of burning the retry budget on
        # an ingest the archive service rejects deterministically.
        gallery_assets: Optional[list[tuple[str, str, bytes]]] = None
        if (
            not download_html
            and not markdown_bytes
            and not text_bytes
            and not page_documents
        ):
            # D1 (1.6): stat-level skips among the gallery's image
            # candidates are counted before the build; the read-phase
            # delta is derived after it.
            image_candidates = await self._count_cloud_asset_skips(
                session_id, snapshot_resources, archive_paths, integrity,
                images_only=True,
            )
            try:
                built_assets = await self._build_cloud_assets(
                    session_id, db, archive_paths,
                )
            except CloudPayloadTooLargeError as exc:
                logger.error(
                    "Cloud push pre-flight rejected (gallery assets): "
                    "session=%s %s",
                    session_id, exc,
                )
                self._set_cloud_failed(session, str(exc))
                await self._finish_cloud_failure(db, session, zip_fallback)
                return

            image_assets = [
                (name, content_type, data)
                for name, content_type, data in built_assets
                if content_type.lower().startswith("image/")
                or name.startswith("images/")
            ]
            # Read-phase failures: image candidates that passed the stat
            # scan but produced no built asset (vanished between stat and
            # read). Never negative — late arrivals can only add assets.
            if snapshot_resources is not None:
                integrity.count_failed(
                    max(0, image_candidates - len(image_assets))
                )
            if not image_assets:
                logger.error(
                    "Cloud push rejected (nothing to push): session=%s "
                    "(HTML off, no text/markdown document, no images)",
                    session_id,
                )
                self._set_cloud_failed(session, CLOUD_NOTHING_TO_PUSH_ERROR)
                await self._finish_cloud_failure(db, session, zip_fallback)
                return

            # Images-only session → gallery page push. Stable ordering:
            # sort by asset path so the <img> sequence and the pushed
            # asset list are deterministic regardless of DB order.
            image_assets.sort(key=lambda asset: asset[0])
            gallery_assets = image_assets
            gallery_title = self._gallery_title(main_html, session.url)
            html_bytes = self._build_gallery_html(
                gallery_title,
                [name for name, _ct, _data in gallery_assets],
            ).encode("utf-8")
            title = gallery_title

        linked_assets: list[tuple[str, str, bytes]] = []
        if download_html:
            for page_hash, page_html in linked_page_htmls.items():
                filename = page_hash_to_filename.get(page_hash, f"{page_hash}.html")
                linked_assets.append((f"pages/{filename}", "text/html", page_html.encode("utf-8")))
        limit = archive_client_mod.CLOUD_PUSH_MAX_PAYLOAD_BYTES

        # Pre-flight layer 1: HTML + linked pages + text documents +
        # per-page documents (all already in RAM) are checked before any
        # disk reads or asset building. Page document bytes count here
        # (7.1) even though they never count as assets.
        known_bytes = (
            len(html_bytes)
            + sum(len(data) for _n, _ct, data in linked_assets)
            + (len(markdown_bytes) if markdown_bytes else 0)
            + (len(text_bytes) if text_bytes else 0)
            + sum(len(doc_data) for *_doc_head, doc_data in page_documents)
        )
        if known_bytes > limit:
            error = archive_client_mod.cloud_size_error(known_bytes, limit)
            logger.error(
                "Cloud push pre-flight rejected (HTML/linked pages/page "
                "documents): session=%s payload=%s limit=%s",
                session_id, format_mb(known_bytes), format_mb(limit),
            )
            self._set_cloud_failed(session, error)
            await self._finish_cloud_failure(db, session, zip_fallback)
            return

        # Pre-flight layer 2: _build_cloud_assets stats the resource files
        # (no reads) and raises CloudPayloadTooLargeError if the assets
        # alone exceed the cap — before a single byte is read from disk.
        # Skipped for a gallery push (its image assets were already read
        # and sized in the zero-document guard above) and for a text-only
        # push: no assets are pushed there.
        if gallery_assets is not None:
            # Gallery push: the sorted image assets are already in RAM —
            # the gallery <img> srcs reference exactly these filenames.
            assets = gallery_assets
        elif download_html:
            # D1 (1.6): stat-level skips across ALL asset candidates, then
            # the read-phase delta after the build (before linked pages
            # are appended — they are documents, not snapshot assets).
            asset_candidates = await self._count_cloud_asset_skips(
                session_id, snapshot_resources, archive_paths, integrity,
                images_only=False,
            )
            try:
                assets = await self._build_cloud_assets(session_id, db, archive_paths)
            except CloudPayloadTooLargeError as exc:
                logger.error(
                    "Cloud push pre-flight rejected (assets): session=%s %s",
                    session_id, exc,
                )
                self._set_cloud_failed(session, str(exc))
                await self._finish_cloud_failure(db, session, zip_fallback)
                return

            if snapshot_resources is not None:
                integrity.count_failed(max(0, asset_candidates - len(assets)))

            assets.extend(linked_assets)
        else:
            assets = []

        session.cloud_status = "pending"
        session.cloud_error = None
        session.cloud_error_code = None
        await db.flush()
        # Surface the push phase: status polls now see "pushing_cloud" with
        # progress instead of a silent hang during the long unary RPC.
        await self._update_progress(
            db, session, "pushing_cloud", CLOUD_PUSH_PROGRESS_PCT,
        )

        try:
            result = await asyncio.to_thread(
                push_to_archive,
                user_id=session.pagepocket_user_id,
                session_id=session_id,
                url=session.url,
                title=title,
                html_content=html_bytes,
                assets=assets,
                plan=push_plan,
                markdown_content=markdown_bytes,
                text_content=text_bytes,
                pages=page_documents or None,
            )
            if result.page_id:
                session.cloud_status = "success"
                session.cloud_page_id = result.page_id
                session.cloud_error = None
                session.cloud_error_code = None
            else:
                self._set_cloud_failed(
                    session, result.error, getattr(result, "error_code", None),
                )
        except Exception as cloud_exc:
            logger.exception(
                "Cloud push failed for session %s: %s",
                session_id, cloud_exc,
            )
            self._set_cloud_failed(session, CLOUD_PUSH_FAILED_ERROR)

        if session.cloud_status == "failed":
            await self._finish_cloud_failure(db, session, zip_fallback)
        else:
            session.status = "ready"
            session.assembly_phase = None
            session.assembly_progress_pct = None
            session.zip_path = None
            await db.flush()

        logger.info(
            "Cloud assembly complete: session=%s cloud_status=%s page_id=%s",
            session_id, session.cloud_status, session.cloud_page_id,
        )

    # ------------------------------------------------------------------
    # CSS file conversion (Phase 3 helper)
    # ------------------------------------------------------------------

    async def _convert_css_resource(
        self,
        resource,
        tab_url: str,
        filename_map: dict[str, str],
        session_id: str,
        content_type_map: Optional[dict[str, str]] = None,
        filename_ext_map: Optional[dict[str, str]] = None,
    ) -> None:
        """Rewrite url() references in a CSS resource file on disk.

        D10 (9.3): both file reads and the rewrite write run inside
        ``asyncio.to_thread`` alongside the conversion call — no
        synchronous disk I/O on the event loop.
        """
        storage_path = resource.storage_path
        if not os.path.isfile(storage_path):
            return

        try:
            css_content = await asyncio.to_thread(
                self._read_storage_text, storage_path,
            )

            converted = await asyncio.to_thread(
                html_converter_service.convert_css_file,
                css_content, tab_url, filename_map,
                self.storage_root, session_id,
                content_type_map, filename_ext_map,
            )

            # Only rewrite if changed
            if converted != css_content:
                await asyncio.to_thread(
                    self._write_storage_text, storage_path, converted,
                )
                logger.debug(
                    "CSS file rewritten: session=%s path=%s",
                    session_id, resource.local_path,
                )
        except Exception as exc:
            logger.warning(
                "Failed to convert CSS file: session=%s path=%s exc=%s",
                session_id, resource.local_path, exc,
            )

    @staticmethod
    def _read_storage_text(path: str) -> str:
        """Read a UTF-8 text file (runs inside ``asyncio.to_thread``)."""
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    @staticmethod
    def _write_storage_text(path: str, text: str) -> None:
        """Write a UTF-8 text file (runs inside ``asyncio.to_thread``)."""
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    # ------------------------------------------------------------------
    # Markdown conversion helpers (download-as-markdown)
    # ------------------------------------------------------------------

    async def _convert_linked_page_markdown(
        self,
        page_html: str,
        page_url: Optional[str],
        session_id: str,
    ) -> Optional[str]:
        """Convert one linked page to stamped Markdown (download-as-markdown D4).

        Called from ``assemble_session`` (Phase 1b) on the PRE-rewrite page
        HTML — the same merge output Phase 2b consumes — so the markdown's
        links/images reference original absolute URLs, resolved against the
        page's original URL. The result begins with
        ``<!-- source: <original-url> -->`` followed by the page title as an
        H1 when a title is available, then the converted markdown. Conversion
        runs off the event loop.

        Failure isolation (D6): returns ``None`` on any conversion error —
        the page gets no ``page_md_list`` entry, so the ZIP omits only this
        page's ``.md`` file and the rest of the archive is unaffected.
        """
        try:
            page_md = await asyncio.to_thread(
                convert_html_to_markdown, page_html, page_url or "",
            )
        except Exception as exc:
            logger.warning(
                "Linked-page markdown conversion failed (omitting this .md): "
                "session=%s url=%s exc=%s",
                session_id, page_url, exc,
            )
            return None

        if not page_md:
            # Conversion succeeded but produced empty markdown (e.g. a page
            # with only non-content elements) — still emit the stamped file
            # so every pages/<hash>.html has its pages/<hash>.md sibling.
            page_md = ""

        parts: list[str] = []
        if page_url:
            parts.append(f"<!-- source: {page_url} -->")
        title = self._extract_title(page_html.encode("utf-8"))
        if title:
            parts.append(f"# {title}")
        if page_md:
            parts.append(page_md)
        return "\n\n".join(parts)

    # ------------------------------------------------------------------
    # Database helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _get_session(db, session_id: str):
        """Load a session from the database."""
        from sqlalchemy import select

        from app.models.session import Session
        stmt = select(Session).where(Session.id == session_id)
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    async def _backfill_linked_page_urls(db, session_id: str, merge_results) -> None:
        """Fill ``MergeResult.page_url`` from the persisted chunk rows.

        Without the URL a linked page is stored under its hash filename and
        no link to it is rewritten, so every link in the archive dangles.
        """
        missing = [
            h for h, r in merge_results.items()
            if h != "main" and not r.page_url
        ]
        if not missing:
            return
        from sqlalchemy import select

        from app.models.html_chunk import HtmlChunk
        stmt = (
            select(HtmlChunk.page_url_hash, HtmlChunk.page_url)
            .where(
                HtmlChunk.session_id == session_id,
                HtmlChunk.page_url_hash.in_(missing),
                HtmlChunk.page_url.is_not(None),
            )
            .distinct()
        )
        for page_hash, page_url in (await db.execute(stmt)).all():
            if page_url and not merge_results[page_hash].page_url:
                merge_results[page_hash].page_url = page_url

    @staticmethod
    async def _get_all_resources(db, session_id: str) -> list:
        """Get all resources for a session."""
        from sqlalchemy import select

        from app.models.resource import Resource
        stmt = select(Resource).where(Resource.session_id == session_id)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def _get_resources_by_prefix(db, session_id: str, prefix: str) -> list:
        """Get resources whose local_path starts with a given prefix."""
        from sqlalchemy import select

        from app.models.resource import Resource
        stmt = (
            select(Resource)
            .where(Resource.session_id == session_id)
            .where(Resource.local_path.startswith(prefix))
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def _update_progress(
        db, session, phase: str, pct: int, *,
        flush: bool = True,
        lock: Optional[asyncio.Lock] = None,
    ) -> None:
        """Update assembly progress in the database.

        When flush=False, only update in-memory session fields without
        calling db.flush(). Caller is responsible for flushing later
        (e.g. at batch boundaries).

        When ``lock`` is provided and ``flush`` is True, the flush call is
        serialized through the lock.  This is required when the caller
        fans out work via ``asyncio.gather`` (SQLAlchemy's AsyncSession is
        not safe for concurrent use).  In-memory field assignment remains
        outside the lock because last-writer-wins is already the expected
        semantics for progress updates.
        """
        session.assembly_phase = phase
        session.assembly_progress_pct = max(0, min(100, pct))
        if flush:
            if lock is not None:
                async with lock:
                    await db.flush()
            else:
                await db.flush()

    @staticmethod
    async def _mark_failed(db, session, reason: str) -> None:
        """Mark a session as failed with an error message."""
        from app.models.session import SessionStatus
        session.status = SessionStatus.FAILED
        session.error_message = reason
        session.assembly_phase = None
        session.assembly_progress_pct = None
        await db.flush()
        logger.error("Session marked as failed: id=%s reason=%s", session.id, reason)

    async def _cleanup_on_cancel(self, session_id: str, db_session_factory) -> None:
        """Clean up partial output after assembly cancellation."""
        try:
            async with db_session_factory() as db:
                session_obj = await self._get_session(db, session_id)
                if session_obj and session_obj.zip_path and os.path.exists(session_obj.zip_path):
                    os.remove(session_obj.zip_path)
        except Exception:
            logger.exception("Failed to clean up after cancellation for session %s", session_id)

    # ------------------------------------------------------------------
    # Integrity accounting helpers (server-assembly-honesty D1/D3)
    # ------------------------------------------------------------------

    async def _account_and_persist_integrity(
        self,
        db,
        session,
        session_id: str,
        snapshot_count: Optional[int],
        integrity: AssemblyIntegrity,
        *,
        include_resources: bool,
    ) -> None:
        """Account post-snapshot late arrivals and persist ``integrity`` (1.2/3.2).

        Task 3.2: archive membership was defined by the resource snapshot
        taken at pipeline start. A fresh live resource list taken AFTER the
        artifact build therefore reveals late arrivals — rows present in
        the session's totals but absent from the artifact. They are folded
        into ``integrity.late`` (persisted as part of
        ``integrity.assembly_missing``) and the archive warning.

        Skipped for artifacts that represent no resources at all
        (``include_resources=False`` — text-only output and text-only cloud
        pushes exclude resources by design, so arrivals are not "missing"
        there and a complete session still reports zeros).

        Task 1.2: the totals are MERGED into the session options JSON
        ``integrity`` object — finalize-owned fields
        (``discovered_deficit`` / ``capture_failed``) are preserved; only
        the assembly-owned fields are updated. The caller flushes.
        """
        if include_resources and snapshot_count is not None:
            live_resources = await self._get_all_resources(db, session_id)
            live_count = len(live_resources)
            if live_count > snapshot_count:
                integrity.late += live_count - snapshot_count
                logger.warning(
                    "%d resource(s) arrived after assembly started and are "
                    "not in the archive: session_id=%s snapshot=%d live=%d",
                    live_count - snapshot_count,
                    session_id, snapshot_count, live_count,
                )
        self._merge_integrity_options(session, integrity)

    @staticmethod
    def _merge_integrity_options(session, integrity: AssemblyIntegrity) -> None:
        """Merge assembly integrity totals into the session options JSON (1.2).

        Follows the established no-migration options-JSON stash pattern
        (``resourcesFailed``): the existing ``integrity`` object is read
        first and only the assembly-owned fields are updated, so counters
        written by finalize accounting (``discovered_deficit``,
        ``capture_failed``) are never overwritten. The whole options dict
        is reassigned because plain JSON columns don't track in-place
        mutation. ``archive_warning`` is None whenever both counts are 0.
        """
        options = dict(session.options or {})
        existing = options.get("integrity")
        merged: dict = dict(existing) if isinstance(existing, dict) else {}
        merged.update({
            "assembly_missing": integrity.total_missing,
            "assembly_failed": integrity.failed,
            "archive_warning": integrity.archive_warning(),
        })
        options["integrity"] = merged
        session.options = options

    async def _count_cloud_asset_skips(
        self,
        session_id: str,
        snapshot_resources: Optional[list],
        archive_paths: Optional[dict[str, str]],
        integrity: AssemblyIntegrity,
        *,
        images_only: bool,
    ) -> int:
        """Count snapshot resources that cannot become pushed assets (1.6).

        Mirrors the ``_cloud_resource_manifest`` skip rules — blank
        ``local_path``/``storage_path``, file missing on disk — counted as
        ``assembly_missing``, plus the gallery push's image-only filter
        (non-images are excluded by design there, not skipped). Returns the
        number of candidate files that passed the scan so the caller can
        derive read-phase failures by comparing against the number of built
        assets. Returns 0 (counting nothing) when the caller supplied no
        snapshot — direct unit-test calls with stubbed builders.

        The stat scan runs in a thread (one ``isfile`` per candidate) to
        keep the event loop free.
        """
        if snapshot_resources is None:
            return 0

        def _scan() -> int:
            candidates = 0
            for r in snapshot_resources:
                content_type = (getattr(r, "content_type", None) or "").lower()
                archive_name = (
                    (archive_paths or {}).get(getattr(r, "id", ""), None)
                    or getattr(r, "local_path", None)
                )
                if images_only and not (
                    content_type.startswith("image/")
                    or (archive_name or "").startswith("images/")
                ):
                    continue
                if (
                    not getattr(r, "local_path", None)
                    or not getattr(r, "storage_path", None)
                ):
                    integrity.count_missing()
                    continue
                if not os.path.isfile(r.storage_path):
                    integrity.count_missing()
                    continue
                candidates += 1
            return candidates

        return await asyncio.to_thread(_scan)

    # ------------------------------------------------------------------
    # Cloud push helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_title(html_bytes: bytes) -> str:
        """Extract <title> text from HTML bytes."""
        import re
        m = re.search(rb"<title[^>]*>(.*?)</title>", html_bytes, re.IGNORECASE | re.DOTALL)
        if m:
            try:
                return m.group(1).decode("utf-8", errors="replace").strip()[:500]
            except Exception:
                pass
        return ""

    @staticmethod
    def _extract_title_from_markdown(markdown_text: Optional[str]) -> str:
        """Extract a page title from a markdown document (text-native-downloads 4.1).

        Text-only cloud pushes have no HTML to extract ``<title>`` from; the
        first ATX H1 line stands in. Returns "" when there is none.
        """
        if not markdown_text:
            return ""
        m = re.search(r"^#\s+(.+?)\s*$", markdown_text, re.MULTILINE)
        return m.group(1).strip()[:500] if m else ""

    @staticmethod
    def _linked_page_title(linked_html: Optional[str], fallback: str) -> str:
        """Title for a cloud per-page document (multipage-download-fixes 7.2).

        Extracts ``<title>`` from the linked page's MERGED HTML — the merge
        runs unconditionally, so the document exists in every output mode.
        Failure-isolated per page: any extraction error simply falls back
        to ``fallback`` (the page's slug base name — the collision-resolved
        archive filename without its extension); a per-page manifest entry
        is never worth failing the push over.
        """
        try:
            if linked_html:
                title = ZipAssemblerService._extract_title(
                    linked_html.encode("utf-8"),
                )
                if title:
                    return title
        except Exception:
            pass
        return fallback

    def _build_cloud_page_documents(
        self,
        page_md_list: Optional[dict[str, str]],
        page_text_list: Optional[dict[str, str]],
        page_hash_to_filename: dict[str, str],
        linked_results: Optional[dict] = None,
    ) -> list[tuple[str, str, str, str, bytes]]:
        """Build the cloud push's per-page ``PageDocument`` payloads (7.1).

        One ``(path, title, url, content_format, data)`` tuple per linked
        page whose markdown/text exists: linked-page markdown maps to
        ``pages/<slug>.md`` (content_format "markdown") via
        :func:`markdown_zip_path_for`, per-page text to
        ``pages/<slug>.txt`` (content_format "text") via
        :func:`text_zip_path_for` — both over the SAME collision-resolved
        slug bases the linked-page HTML loop produced, so one page's
        ``.html``/``.md``/``.txt`` files share the slug base (naming
        invariant D5). A page without a captured URL falls back to its
        ``<page_url_hash>`` name, mirroring the local layouts. Titles come
        from the merged linked HTML ``<title>`` (7.2), falling back to the
        slug base name; ``url`` is the page's original URL ("" when none
        was captured). These are DOCUMENTS, not assets: the result never
        enters the ``CLOUD_MAX_ASSETS`` count or the pre-flight asset
        rejection — only the payload-size pre-flight.
        """
        documents: list[tuple[str, str, str, str, bytes]] = []
        merges = linked_results or {}
        for page_hash, page_md in (page_md_list or {}).items():
            filename = page_hash_to_filename.get(page_hash, f"{page_hash}.html")
            md_path = markdown_zip_path_for(f"pages/{filename}")
            if not md_path:
                continue
            lp_result = merges.get(page_hash)
            documents.append((
                md_path,
                self._linked_page_title(
                    getattr(lp_result, "html", None),
                    filename.rsplit(".", 1)[0],
                ),
                getattr(lp_result, "page_url", None) or "",
                "markdown",
                page_md.encode("utf-8"),
            ))
        for page_hash, page_text in (page_text_list or {}).items():
            filename = page_hash_to_filename.get(page_hash, f"{page_hash}.html")
            txt_path = text_zip_path_for(f"pages/{filename}")
            if not txt_path:
                continue
            lp_result = merges.get(page_hash)
            documents.append((
                txt_path,
                self._linked_page_title(
                    getattr(lp_result, "html", None),
                    filename.rsplit(".", 1)[0],
                ),
                getattr(lp_result, "page_url", None) or "",
                "text",
                page_text.encode("utf-8"),
            ))
        return documents

    @staticmethod
    def _gallery_title(main_html: str, url: str) -> str:
        """Title for an images-only gallery push (Round 8).

        Prefers the ``<title>`` of the merged main HTML — the merge runs
        before the cloud branch even when HTML delivery is off, so the
        captured page title is available here. Falls back to the source
        URL hostname when the document has none. The gallery suffix is
        appended whenever a base title exists.
        """
        base = ZipAssemblerService._extract_title(main_html.encode("utf-8"))
        if not base:
            base = urlparse(url).hostname or ""
        if not base:
            return "Image Gallery"
        return f"{base} — Image Gallery"

    @staticmethod
    def _build_gallery_html(title: str, image_paths: list) -> str:
        """Build a self-contained gallery document for an images-only push.

        A minimal inline-styled grid with one ``<img>`` per pushed image
        asset — no external references, no scripts. ``src`` values are
        percent-encoded (spaces/unicode become valid URL text that
        resolves back to the pushed asset filename) and attribute-escaped;
        ``alt`` is the asset basename. Ordering follows ``image_paths``
        (the caller sorts by path for stability).
        """
        rows = []
        for path in image_paths:
            src = html.escape(quote(path, safe="/"), quote=True)
            alt = html.escape(PurePosixPath(path).name or path, quote=True)
            rows.append(f'<img src="{src}" alt="{alt}" loading="lazy">')
        title_attr = html.escape(title, quote=True)
        title_body = html.escape(title)
        imgs = "\n".join(rows)
        return (
            "<!DOCTYPE html>\n"
            "<html>\n"
            "<head>\n"
            '<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>{title_attr}</title>\n"
            "<style>\n"
            "body{margin:0;font-family:system-ui,sans-serif;background:#fafafa;"
            "color:#111}\n"
            "h1{font-size:1.25rem;margin:1rem}\n"
            ".gallery{display:grid;grid-template-columns:"
            "repeat(auto-fill,minmax(200px,1fr));gap:8px;padding:0 1rem 1rem}\n"
            ".gallery img{width:100%;height:200px;object-fit:cover;display:block;"
            "border-radius:4px;background:#e5e5e5}\n"
            "</style>\n"
            "</head>\n"
            "<body>\n"
            f"<h1>{title_body}</h1>\n"
            '<div class="gallery">\n'
            f"{imgs}\n"
            "</div>\n"
            "</body>\n"
            "</html>\n"
        )

    @staticmethod
    async def _cloud_resource_manifest(
        session_id: str,
        db,
        archive_paths: Optional[dict[str, str]] = None,
    ) -> list[tuple[str, str, str, int]]:
        """Build a stat-only asset manifest for the cloud push (6.2).

        Returns (archive_name, content_type, storage_path, size_bytes) per
        readable resource. No file bytes are read: this lets callers account
        the push payload (pre-flight size gate) before anything is
        materialized in RAM.

        ``archive_paths`` (3.7): resource id → final archive path, applied so
        cloud-push asset filenames match the references written into the HTML
        (collision-suffixed when applicable).
        """
        from sqlalchemy import select

        from app.models.resource import Resource

        stmt = select(Resource).where(Resource.session_id == session_id)
        result = await db.execute(stmt)
        resources = list(result.scalars().all())

        manifest: list[tuple[str, str, str, int]] = []
        for r in resources:
            if not r.local_path or not r.storage_path:
                continue
            try:
                size = os.path.getsize(r.storage_path)
            except OSError:
                continue  # missing/unreadable — same skip rule as the reader
            asset_name = (archive_paths or {}).get(r.id, r.local_path)
            manifest.append((
                asset_name,
                r.content_type or "application/octet-stream",
                r.storage_path,
                size,
            ))
        return manifest

    @staticmethod
    def _read_asset_batches(
        manifest: list[tuple[str, str, str, int]],
        session_id: str,
    ) -> list[tuple[str, str, bytes]]:
        """Read asset files from disk in bounded-parallel batches (6.2).

        The manifest is split into batches whose combined size stays under
        ``CLOUD_ASSET_READ_BATCH_BYTES`` (a single oversized file still gets
        its own batch), and each batch is read with a bounded thread pool of
        ``CLOUD_ASSET_READ_CONCURRENCY`` workers — cutting wall time versus
        the previous serial read of every file while bounding transient
        buffers. Results are collected position-indexed, so output order
        always equals manifest order regardless of read completion order.

        Files that disappear or error between stat and read are skipped with
        a warning (same rule as the previous serial implementation).
        """
        batches: list[list[int]] = []
        current: list[int] = []
        current_bytes = 0
        for idx, entry in enumerate(manifest):
            size = entry[3]
            if current and current_bytes + size > CLOUD_ASSET_READ_BATCH_BYTES:
                batches.append(current)
                current = []
                current_bytes = 0
            current.append(idx)
            current_bytes += size
        if current:
            batches.append(current)

        def _read_one(idx: int):
            name, content_type, storage_path, _size = manifest[idx]
            try:
                with open(storage_path, "rb") as f:
                    return idx, name, content_type, f.read()
            except OSError:
                logger.warning(
                    "Skipping cloud asset (read error): session=%s path=%s",
                    session_id, name,
                )
                return idx, None, None, None

        results: list[Optional[tuple[str, str, bytes]]] = [None] * len(manifest)
        with ThreadPoolExecutor(max_workers=CLOUD_ASSET_READ_CONCURRENCY) as pool:
            for batch in batches:
                futures = [pool.submit(_read_one, i) for i in batch]
                for future in as_completed(futures):
                    idx, name, content_type, data = future.result()
                    if name is not None:
                        results[idx] = (name, content_type, data)
        return [r for r in results if r is not None]

    @staticmethod
    async def _build_cloud_assets(
        session_id: str,
        db,
        archive_paths: Optional[dict[str, str]] = None,
    ) -> list[tuple[str, str, bytes]]:
        """Build (filename, content_type, data) tuples from session resources.

        ``archive_paths`` (3.7): resource id → final archive path, applied so
        cloud-push asset filenames match the references written into the HTML
        (collision-suffixed when applicable).

        6.2: raises ``CloudPayloadTooLargeError`` when the asset bytes alone
        exceed the cloud push message cap — raised BEFORE any file is read,
        so an oversize session never materializes its payload. Otherwise the
        files are read from disk in bounded-parallel batches (see
        ``_read_asset_batches``).
        """
        from app.services.archive_client import CLOUD_PUSH_MAX_PAYLOAD_BYTES, CloudPayloadTooLargeError

        manifest = await ZipAssemblerService._cloud_resource_manifest(
            session_id, db, archive_paths,
        )
        if not manifest:
            return []

        total_bytes = sum(entry[3] for entry in manifest)
        if total_bytes > CLOUD_PUSH_MAX_PAYLOAD_BYTES:
            raise CloudPayloadTooLargeError(total_bytes)

        return await asyncio.to_thread(
            ZipAssemblerService._read_asset_batches, manifest, session_id,
        )

    # ------------------------------------------------------------------
    # File helpers
    # ------------------------------------------------------------------

    def _read_content_txt(self, session_id: str) -> Optional[str]:
        """Read content.txt if it exists for a session."""
        content_path = os.path.join(self.storage_root, session_id, "content.txt")
        if os.path.isfile(content_path):
            try:
                with open(content_path, "r", encoding="utf-8") as f:
                    return f.read()
            except OSError as exc:
                logger.warning(
                    "Failed to read content.txt: session=%s exc=%s",
                    session_id, exc,
                )
        return None

    def _read_content_pages(self, session_id: str) -> dict[str, str]:
        """Read the session's per-page texts stored by the
        ``POST /content/pages`` endpoint (multipage-download-fixes 2.2).

        Returns a mapping keyed by ``page_url_hash`` — the SAME hash space
        the HTML chunk route derives from ``sha256(page_url)[:16]``, plus the
        literal ``"main"`` key for the main page — so the assembler joins
        hash → page URL through the linked merge results (the
        ``page_hash_to_filename`` loop reads ``lp_result.page_url`` from the
        same derivation) and slug naming has the URL available.

        A missing ``content_pages`` directory (legacy sessions that never
        used the endpoint, or HTML-mode sessions) yields an empty dict —
        assembly is unchanged for those.
        """
        pages_dir = os.path.join(self.storage_root, session_id, "content_pages")
        if not os.path.isdir(pages_dir):
            return {}
        texts: dict[str, str] = {}
        try:
            entries = sorted(os.listdir(pages_dir))
        except OSError as exc:
            logger.warning(
                "Failed to list content_pages: session=%s exc=%s",
                session_id, exc,
            )
            return {}
        for entry in entries:
            if not entry.endswith(".txt"):
                continue
            page_path = os.path.join(pages_dir, entry)
            if not os.path.isfile(page_path):
                continue
            try:
                with open(page_path, "r", encoding="utf-8") as f:
                    texts[entry[: -len(".txt")]] = f.read()
            except OSError as exc:
                # Failure isolation: a single unreadable page text only
                # omits that document — assembly never fails because of it
                # (same posture as _read_content_txt).
                logger.warning(
                    "Failed to read content page %s: session=%s exc=%s",
                    entry, session_id, exc,
                )
        return texts

    def _embed_content_txt(self, html_path: str, content_text: str) -> None:
        """Embed content.txt into an existing single-file HTML on disk.

        Reads the file, injects the content as an HTML comment before
        </body>, and writes it back.  Uses chunked write to avoid
        holding the entire file as both a string and encoded bytes
        simultaneously.

        Per spec (6.5):
        - Escape '--' in content to prevent breaking HTML comment
        - Cap at 1MB; truncate if exceeded
        """
        # Escape '--' to prevent breaking HTML comment
        safe_content = content_text.replace("--", "&#45;&#45;")
        # Cap at 1MB
        if len(safe_content.encode("utf-8")) > CONTENT_TXT_MAX_SIZE:
            safe_content = safe_content[:CONTENT_TXT_MAX_SIZE] + "\n[content truncated at 1MB limit]"
            safe_content = safe_content.replace("--", "&#45;&#45;")

        content_block = (
            f"\n<!-- content-txt-start -->\n{safe_content}\n<!-- content-txt-end -->\n"
        )

        # Read the existing file
        with open(html_path, "r", encoding="utf-8") as f:
            html = f.read()

        # Insert before </body> or append at end
        if "</body>" in html:
            html = html.replace("</body>", f"{content_block}</body>", 1)
        else:
            html += content_block

        # Write back in chunks, freeing the string after encoding
        encoded = html.encode("utf-8")
        del html  # Free the string — only hold encoded bytes
        chunk_size = 256 * 1024  # 256 KB
        with open(html_path, "wb") as f:
            offset = 0
            while offset < len(encoded):
                f.write(encoded[offset : offset + chunk_size])
                offset += chunk_size


# ---------------------------------------------------------------------------
# Module-level utility functions
# ---------------------------------------------------------------------------


def generate_safe_filename(url: str, extension: str) -> str:
    """Generate a safe filename from a URL (6.4).

    Format: hostname-path-timestamp, max 200 chars.
    Special characters in hostname → underscores; in path → hyphens.

    Args:
        url: The original page URL.
        extension: File extension including dot (e.g. ".zip", ".html").

    Returns:
        A sanitized filename string.
    """
    parsed = urlparse(url)
    hostname = parsed.hostname or "download"
    path = parsed.path.strip("/")

    # Replace special chars in hostname with underscores
    safe_hostname = re.sub(r"[^\w.\-]", "_", hostname)

    # Replace path separators with hyphens, other special chars with underscores
    if path:
        path_parts = path.split("/")
        safe_path = "-".join(re.sub(r"[^\w.\-]", "_", p) for p in path_parts if p)
    else:
        safe_path = ""

    base = f"{safe_hostname}-{safe_path}" if safe_path else safe_hostname

    # Truncate to leave room for extension and timestamp
    max_base = MAX_FILENAME_LENGTH - len(extension) - 12  # 12 for _timestamp
    if len(base) > max_base:
        base = base[:max_base]

    timestamp = int(time.time())
    return f"{base}_{timestamp}{extension}"


def sanitize_zip_path(path: str) -> Optional[str]:
    """Sanitize a client-provided file path for ZIP inclusion (6.4).

    Prevents path traversal outside the intended ZIP directory structure.
    Returns None if the path is fundamentally unsafe.

    Backslashes are converted to ``/`` BEFORE normalization — on POSIX
    ``os.path.normpath`` treats ``\\`` as an ordinary character, so
    ``..\\..\\evil`` used to survive as a single "safe" component and
    turn into a traversal entry for Windows extractors. Drive letters and
    NUL/control characters are rejected; leading ``/`` and ``../`` are
    stripped (legacy salvage), and any remaining ``..`` component falls
    back to the basename.

    Args:
        path: Client-provided path (e.g., "images/photo.jpg").

    Returns:
        Sanitized path safe for ZIP inclusion, or None.
    """
    return sanitize_archive_path(path)


def resolve_archive_path_collisions(
    resources: list,
    filename_map: dict[str, str],
    local_path_to_storage: Optional[dict[str, str]] = None,
    filename_ext_map: Optional[dict[str, str]] = None,
) -> tuple[
    dict[str, str],
    dict[str, str],
    dict[str, str],
    dict[str, str],
]:
    """Deterministically deduplicate colliding archive paths (3.7).

    Two distinct resources can resolve to the same archive path (e.g., two
    source URLs whose ``local_path``/ZIP path is identical). Left as-is, the
    second ZIP write silently overwrites (or duplicates) the first and HTML
    references cannot tell the two apart.

    Strategy (mirrors the linked-page collision handling in
    ``assemble_session``): the first resource in a deterministic order keeps
    the original path; each later collision gets a stable hash suffix
    (``name-a1b2c3d4.ext``, sha256 of the resource's stable identity — no
    timestamp/randomness, so re-assembly produces identical paths). The
    conversion maps are rewritten so HTML/CSS references point at the
    suffixed entry and disk lookups resolve to the correct file.

    Args:
        resources: Resource rows (needs id/local_path; original_url or
            storage_path used as stable identity when present).
        filename_map: URL → local filename map used for HTML conversion.
        local_path_to_storage: local_path → disk storage path map.
        filename_ext_map: image basename → extension fallback map.

    Returns:
        Tuple of:
          archive_path_by_resource_id — resource id → final archive path
          conv_filename_map — URL → final archive path (references rewritten)
          conv_local_path_to_storage — final archive path → storage path
          conv_filename_ext_map — suffixed basenames preserved for fallback
    """
    archive_path_by_id: dict[str, str] = {}
    used_paths: dict[str, str] = {}  # archive path → resource id (owner)

    conv_filename_map = dict(filename_map or {})
    conv_local_path_to_storage = dict(local_path_to_storage or {})
    conv_filename_ext_map = dict(filename_ext_map or {})

    # URL → resource resolution for reference rewriting
    url_to_resource: dict[str, object] = {}
    for r in resources:
        r_url = getattr(r, "original_url", None)
        if r_url:
            url_to_resource.setdefault(r_url, r)

    # Deterministic owner order: first by archive path wins collisions.
    ordered = sorted(
        resources,
        key=lambda r: (
            getattr(r, "local_path", "") or "",
            getattr(r, "original_url", "") or "",
            getattr(r, "id", "") or "",
        ),
    )

    for r in ordered:
        raw_path = getattr(r, "local_path", None)
        if not raw_path:
            continue
        safe = sanitize_zip_path(raw_path)
        if not safe:
            continue

        r_id = getattr(r, "id", "") or str(id(r))
        if safe in used_paths:
            # Collision — stable hash suffix derived from the resource's
            # identity (original_url, falling back to storage path / id).
            stable = (
                getattr(r, "original_url", None)
                or getattr(r, "storage_path", None)
                or r_id
            )
            digest = hashlib.sha256(str(stable).encode("utf-8")).hexdigest()
            base, dot, ext = safe.rpartition(".")
            if not dot:
                base, ext = safe, ""
            else:
                ext = f".{ext}" if ext else ""
            suffix_len = 8
            while True:
                candidate = f"{base}-{digest[:suffix_len]}{ext}"
                if candidate not in used_paths:
                    break
                suffix_len += 2  # extend until unique (theoretically never)
            safe = candidate

        used_paths[safe] = r_id
        archive_path_by_id[r_id] = safe

    # Rewrite conversion maps so references point at the final archive paths.
    # Every resource writes final→storage, which (a) adds the suffixed
    # entries for collision losers and (b) REPLACES the ambiguous raw-path
    # entry — when N resources share one local_path, the original
    # local_path_to_storage map pointed at whichever resource the DB query
    # returned last; now it deterministically points at the owner.
    for r in ordered:
        r_id = getattr(r, "id", "") or ""
        final = archive_path_by_id.get(r_id)
        if final is None:
            continue
        storage = getattr(r, "storage_path", None)
        if storage:
            conv_local_path_to_storage[final] = storage

        raw_path = getattr(r, "local_path", None)
        if not raw_path or final == raw_path:
            continue

        # filename_map: URL → suffixed archive path
        r_url = getattr(r, "original_url", None)
        if r_url and url_to_resource.get(r_url) is r and r_url in conv_filename_map:
            conv_filename_map[r_url] = final

        # image-extension fallback keyed by basename
        if raw_path.startswith("images/"):
            base = os.path.splitext(os.path.basename(raw_path))[0]
            if base in conv_filename_ext_map:
                new_base = os.path.splitext(os.path.basename(final))[0]
                conv_filename_ext_map[new_base] = conv_filename_ext_map[base]

    return (
        archive_path_by_id,
        conv_filename_map,
        conv_local_path_to_storage,
        conv_filename_ext_map,
    )


def markdown_zip_path_for(html_zip_path: str) -> Optional[str]:
    """Map an HTML archive path to its Markdown sibling path (download-as-markdown).

    ``pages/<name>.html`` → ``pages/<name>.md`` (same hash/filename
    mapping, per D4). Returns ``None`` for paths without an ``.html``
    suffix — those have no defined markdown sibling.
    """
    if html_zip_path.endswith(".html"):
        return html_zip_path[: -len(".html")] + ".md"
    return None


def text_zip_path_for(html_zip_path: str) -> Optional[str]:
    """Map an HTML archive path to its per-page text sibling path
    (multipage-download-fixes 2.3, design D5).

    ``pages/<name>.html`` → ``pages/<name>.txt`` — the same pure extension
    swap as :func:`markdown_zip_path_for`, so a page's ``.html``/``.md``/
    ``.txt`` files share the slug base produced by ``generate_page_filename``
    including the deterministic 4-hex collision suffix (naming invariant D5).
    Returns ``None`` for paths without an ``.html`` suffix — those have no
    defined text sibling (hash-fallback callers already normalize to
    ``<page_url_hash>.html`` before calling).
    """
    if html_zip_path.endswith(".html"):
        return html_zip_path[: -len(".html")] + ".txt"
    return None


def output_content_type_for(filename: str) -> str:
    """MIME type for a raw single-file artifact (text-native-downloads D1).

    ``.md`` → ``text/markdown; charset=utf-8``, ``.txt`` →
    ``text/plain; charset=utf-8``; unknown extensions fall back to
    ``application/octet-stream``.
    """
    ext = os.path.splitext(filename)[1].lower()
    return OUTPUT_CONTENT_TYPES.get(ext, "application/octet-stream")


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

zip_assembler_service = ZipAssemblerService()
