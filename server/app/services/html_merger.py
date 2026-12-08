"""HTML Merge Service: skeleton-and-chunks merge logic.

Ports the client-side merge-html.ts + HtmlAssembler.ts to Python,
using lxml for HTML parsing and manipulation.

Server-side merge flow:
1. First HTML chunk for a page initializes the skeleton (document structure
   with insertion point at </body>).
2. Subsequent chunks are deduplicated by (content_hash, scroll_index) and
   stored on disk.
3. On finalization, all chunks are merged into the skeleton before </body>.
4. Complex HTML (too many elements, deep nesting, large tables) triggers
   a safe fallback: body-content concatenation with size limits.
5. Merged output is validated for well-formedness.
6. Linked pages are merged independently, each in its own subdirectory.
"""

import hashlib
import html
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from lxml import etree

from app.config import settings
from app.services.assembly_manager import assembly_task_manager
from app.services.path_safety import safe_rmtree

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

INSERTION_POINT = "</body>"
DEFAULT_MAX_HTML_SIZE = 200 * 1024 * 1024  # 200 MB server-side limit
COMPLEXITY_ELEMENT_THRESHOLD = 100_000
COMPLEXITY_NESTING_THRESHOLD = 50
COMPLEXITY_TABLE_ROW_THRESHOLD = 5_000

# Closed page-type set (server-public-launch-hardening 5.2, D11): page
# types become chunk-directory names under the storage root, so anything
# outside this set is refused no matter which caller supplies it.
VALID_PAGE_TYPES = frozenset({"main", "linked"})


# ---------------------------------------------------------------------------
# Raw-text-preserving serialization
# ---------------------------------------------------------------------------


def _serialize_preserving_raw_text(tree) -> str:
    """Serialize an lxml tree/element without escaping <script>/<style> text.

    ``etree.tostring(method="html")`` HTML-escapes ``&``, ``<`` and ``>``
    inside <script>/<style> text, corrupting inline JS/CSS: browsers treat
    script/style content as raw text and do NOT decode entities there, so
    a merged page would execute ``a &amp;&amp; b`` verbatim.  The raw text
    is stashed under collision-improbable placeholder tokens (unique per
    call via ``len(stash)``) for serialization and then restored both to
    the output string and to the tree, so the helper is safe to call
    repeatedly on the same elements.
    """
    stash = []
    for el in tree.iter("script", "style"):
        if el.text:
            token = "PPSCR%dXQZSTASH" % len(stash)
            stash.append((el, token, el.text))
            el.text = token
    out = etree.tostring(tree, encoding="unicode")
    for el, token, raw in stash:
        el.text = raw
        out = out.replace(token, raw)
    return out


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class ComplexityResult:
    """Result of HTML complexity analysis."""

    is_complex: bool
    element_count: int
    max_nesting: int
    large_table_count: int
    reason: Optional[str] = None


@dataclass
class MergeResult:
    """Result of a merge operation."""

    success: bool
    html: Optional[str] = None
    reason: Optional[str] = None
    stats: Optional[dict] = None
    page_url: Optional[str] = None  # Original URL of the page (for filename generation)


@dataclass
class AssemblyJob:
    """In-memory assembly job tracking skeleton + chunks for a page."""

    job_id: str
    session_id: str
    page_url_hash: str
    page_type: str  # "main" or "linked"
    page_url: Optional[str]
    skeleton_path: Optional[str] = None
    chunk_dir: Optional[str] = None
    chunks: list[str] = field(default_factory=list)  # ordered list of storage paths
    chunk_dedup_keys: set[str] = field(default_factory=set)  # "hash:scrollIndex"
    # Per-chunk sizes keyed by storage path (D3): fed by register_chunk /
    # replace_chunk / disk loading so total_size can be recomputed EXACTLY
    # (new skeleton + registered chunk sizes) after a skeleton-source
    # replacement instead of relying on accumulated deltas.
    chunk_sizes: dict[str, int] = field(default_factory=dict)
    # Scroll index of the chunk the skeleton was initialized from (D3).
    # Always 0 under the extension protocol; recorded by initialize_skeleton
    # so route-level replace routing never has to assume.
    skeleton_source_scroll_index: int = 0
    total_size: int = 0
    initialized: bool = False
    # Monotonic wall-clock timestamp of the last job interaction (D9):
    # updated by get_or_create_job() and register_chunk(); drives
    # evict_stale_jobs() so sessions that never finalize stop leaking jobs.
    last_activity: float = field(default_factory=time.time)


# ---------------------------------------------------------------------------
# HTML Merger Service
# ---------------------------------------------------------------------------


class HtmlMergerService:
    """Server-side HTML merge service.

    Implements skeleton-and-chunks merge logic ported from the client-side
    merge-html.ts and HtmlAssembler.ts.  The service operates on files stored
    on disk by the HTML chunk upload route, so it does not hold large HTML
    strings in memory except during active merge operations.
    """

    def __init__(self, storage_root: Optional[str] = None) -> None:
        self.storage_root = storage_root or settings.storage_root
        # Active assembly jobs: keyed by f"{session_id}:{page_url_hash}"
        self._jobs: dict[str, AssemblyJob] = {}
        # Guards every access to ``_jobs``: the registry is touched from the
        # event loop (upload routes, periodic eviction) AND from the
        # ``merge_session`` worker thread. RLock: helpers call each other
        # (merge_session -> remove_job). Never held across disk I/O.
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Job management
    # ------------------------------------------------------------------

    def _job_key(self, session_id: str, page_url_hash: str) -> str:
        return f"{session_id}:{page_url_hash}"

    def get_or_create_job(
        self,
        session_id: str,
        page_url_hash: str,
        page_type: str = "main",
        page_url: Optional[str] = None,
    ) -> AssemblyJob:
        """Return existing job or create a blank one.

        Raises:
            ValueError: If ``page_type`` is outside the closed set
                ``{"main", "linked"}`` (server-public-launch-hardening 5.2,
                D11). No job is created for an invalid type: the page type
                becomes a filesystem path component under the storage root,
                so it is validated here regardless of what the API layer
                already checked.
        """
        if page_type not in VALID_PAGE_TYPES:
            raise ValueError(
                f"Invalid page type {page_type!r}: must be one of "
                f"{sorted(VALID_PAGE_TYPES)}"
            )
        key = self._job_key(session_id, page_url_hash)
        with self._lock:
            if key not in self._jobs:
                chunk_dir = os.path.join(
                    self.storage_root,
                    session_id,
                    "chunks",
                    page_type,
                    page_url_hash,
                )
                self._jobs[key] = AssemblyJob(
                    job_id=key,
                    session_id=session_id,
                    page_url_hash=page_url_hash,
                    page_type=page_type,
                    page_url=page_url,
                    chunk_dir=chunk_dir,
                )
            job = self._jobs[key]
            job.last_activity = time.time()
            return job

    def ensure_job(
        self,
        session_id: str,
        page_url_hash: str,
        page_type: str = "main",
        page_url: Optional[str] = None,
    ) -> AssemblyJob:
        """Return the page's job, rebuilding it from disk when memory lost it.

        Server-runtime-reliability D5: whenever the in-memory state for a
        page is missing (e.g. after a restart), the persisted chunk files
        and skeleton are authoritative.  The job is rebuilt from disk via
        ``_load_job_from_disk`` — restoring skeleton_path/initialized/
        skeleton_source_scroll_index and registering all persisted chunks —
        and only falls back to ``get_or_create_job``'s blank job when
        nothing is persisted for the page.  The route-level
        ``not job.initialized`` → skeleton branch therefore fires only for
        a genuinely first chunk.

        Raises:
            ValueError: Same contract as ``get_or_create_job`` for an
                invalid ``page_type``.
        """
        if page_type not in VALID_PAGE_TYPES:
            raise ValueError(
                f"Invalid page type {page_type!r}: must be one of "
                f"{sorted(VALID_PAGE_TYPES)}"
            )
        key = self._job_key(session_id, page_url_hash)
        with self._lock:
            existing = self._jobs.get(key)
            if existing is not None:
                existing.last_activity = time.time()
                return existing

        # Disk rebuild runs OUTSIDE the lock (it reads and hashes every
        # persisted chunk); async callers run this method via
        # ``asyncio.to_thread`` so it never blocks the event loop.
        rebuilt = self._load_job_from_disk(session_id, page_type, page_url_hash)
        if rebuilt is not None:
            rebuilt.last_activity = time.time()
            # The disk rebuild cannot know the page's URL (only the upload
            # request carries it). The upload route persists the first chunk
            # BEFORE registering it, so this branch is the NORMAL path for a
            # page's first chunk: without this, every linked page lost its
            # URL, got a hash filename and its links were never rewritten.
            if rebuilt.page_url is None and page_url:
                rebuilt.page_url = page_url
            return rebuilt

        return self.get_or_create_job(
            session_id, page_url_hash, page_type=page_type, page_url=page_url
        )

    def get_job(self, session_id: str, page_url_hash: str) -> Optional[AssemblyJob]:
        key = self._job_key(session_id, page_url_hash)
        with self._lock:
            return self._jobs.get(key)

    def remove_job(self, session_id: str, page_url_hash: str) -> None:
        key = self._job_key(session_id, page_url_hash)
        with self._lock:
            self._jobs.pop(key, None)

    def remove_session_jobs(self, session_id: str) -> int:
        """Drop every in-memory job of a session (forces disk reload).

        ``merge_session`` rebuilds every persisted page that is missing
        from in-memory jobs, so a possibly inconsistent job must be dropped
        together with its siblings.
        """
        with self._lock:
            keys = [k for k, j in self._jobs.items() if j.session_id == session_id]
            for key in keys:
                self._jobs.pop(key, None)
            return len(keys)

    def evict_stale_jobs(self, max_age_seconds: float) -> int:
        """Remove assembly jobs idle longer than ``max_age_seconds`` (D9).

        Sessions that upload chunks but never finalize would otherwise leak
        their in-memory jobs (holding chunk paths and sizes) forever.  Jobs
        for sessions with a registered active assembly task are never
        evicted: the assembly pipeline is about to consume them, and the
        task's snapshot references the in-memory job state.

        Returns:
            Number of evicted jobs.
        """
        cutoff = time.time() - max_age_seconds
        with self._lock:
            stale_keys = [
                key
                for key, job in self._jobs.items()
                if job.last_activity < cutoff
                # Guard (8.3): never evict a job whose session has an active
                # assembly task registered in the in-process task manager.
                and not assembly_task_manager.is_running(job.session_id)
            ]
            for key in stale_keys:
                self._jobs.pop(key, None)

        if stale_keys:
            logger.info(
                "Evicted %d idle assembly job(s) (idle > %.0fs)",
                len(stale_keys),
                max_age_seconds,
            )
        return len(stale_keys)

    # ------------------------------------------------------------------
    # 4.2 – Skeleton initialization (first-chunk detection)
    # ------------------------------------------------------------------

    def initialize_skeleton(
        self, job: AssemblyJob, first_chunk_html: str, scroll_index: int = 0
    ) -> None:
        """Initialize (or regenerate) the assembly job's skeleton.

        The skeleton is the document structure with an insertion point at
        </body>.  The source chunk's body content *is* the initial content
        placed before the insertion point.

        Also used to REGENERATE the skeleton when the skeleton-source chunk
        is replaced (D3): the file is rewritten from the new content
        regardless of job provenance (fresh or reloaded from disk), any
        stale registration of the source scroll index is dropped so the
        merge never emits that scroll twice, and ``total_size`` is
        recomputed exactly as new-skeleton-size + registered chunk sizes.
        """
        first_chunk_html = self._ensure_doctype(first_chunk_html)
        skeleton = self._ensure_insertion_point(first_chunk_html)
        skeleton_dir = os.path.join(
            self.storage_root, job.session_id, "skeletons"
        )
        os.makedirs(skeleton_dir, exist_ok=True)
        skeleton_path = os.path.join(skeleton_dir, f"{job.page_url_hash}.html")
        with open(skeleton_path, "w", encoding="utf-8") as f:
            f.write(skeleton)
        # Skeleton-source marker: which scroll index the skeleton was built
        # from. Restart recovery reads it instead of assuming index 0.
        try:
            with open(self._source_marker_path(skeleton_path), "w") as f:
                f.write(str(int(scroll_index)))
        except OSError:
            logger.warning(
                "Could not record skeleton source marker: %s", skeleton_path
            )

        # The chunk at the source scroll index is consumed by the skeleton:
        # drop any stale registration/dedup entry for it (D3).  Without
        # this, a replaced skeleton source registered by disk recovery
        # would be appended on top of the regenerated skeleton.
        suffix = f":{scroll_index}"
        for key in [k for k in job.chunk_dedup_keys if k.endswith(suffix)]:
            job.chunk_dedup_keys.discard(key)
        if job.chunk_dir:
            source_path = os.path.join(job.chunk_dir, f"{scroll_index}.html")
            job.chunks = [p for p in job.chunks if p != source_path]
            job.chunk_sizes.pop(source_path, None)

        job.skeleton_path = skeleton_path
        job.initialized = True
        job.skeleton_source_scroll_index = scroll_index
        job.total_size = len(skeleton.encode("utf-8")) + sum(
            job.chunk_sizes.values()
        )

        logger.info(
            "Skeleton initialized: session=%s page=%s size=%d",
            job.session_id,
            job.page_url_hash,
            job.total_size,
        )

    @staticmethod
    def _source_marker_path(skeleton_path: str) -> str:
        return skeleton_path[: -len(".html")] + ".src" if skeleton_path.endswith(
            ".html"
        ) else skeleton_path + ".src"

    # ------------------------------------------------------------------
    # 4.3 – Chunk deduplication by content hash AND scrollIndex
    # ------------------------------------------------------------------

    @staticmethod
    def compute_content_hash(content: str) -> str:
        """SHA-256 hash of HTML content (matches HtmlChunk.content_hash)."""
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    def is_duplicate_chunk(
        self, job: AssemblyJob, content_hash: str, scroll_index: int
    ) -> bool:
        """Check if a chunk with the same (content_hash, scroll_index) was already added.

        Same content at a different scroll position is NOT a duplicate;
        only an exact retransmission of the same (content, position) pair
        is skipped.  This matches the C2 fix from HtmlAssembler.ts.
        """
        dedup_key = f"{content_hash}:{scroll_index}"
        return dedup_key in job.chunk_dedup_keys

    def register_chunk(
        self, job: AssemblyJob, content_hash: str, scroll_index: int, storage_path: str, size: int
    ) -> None:
        """Register a chunk in the assembly job after it has been stored on disk."""
        dedup_key = f"{content_hash}:{scroll_index}"
        job.chunk_dedup_keys.add(dedup_key)
        job.chunks.append(storage_path)
        job.chunk_sizes[storage_path] = size
        job.total_size += size
        job.last_activity = time.time()

    def replace_chunk(
        self,
        job: AssemblyJob,
        content_hash: str,
        scroll_index: int,
        storage_path: str,
        size_delta: int = 0,
        new_size: Optional[int] = None,
    ) -> None:
        """Replace the registration for a scroll index (same-index conflict, D4).

        A chunk re-captured at a position it already occupies swaps its
        dedup key and nets ``total_size`` by ``size_delta`` (new size minus
        superseded size), so merged output never contains the chunk twice
        and size accounting stays correct.  The storage path is deterministic
        per (page, scroll index) and the new file atomically replaced the
        old one on disk, so the chunk list keeps exactly one entry for it —
        preserving its position (merge order follows upload order).
        """
        suffix = f":{scroll_index}"
        for key in [k for k in job.chunk_dedup_keys if k.endswith(suffix)]:
            job.chunk_dedup_keys.discard(key)
        job.chunk_dedup_keys.add(f"{content_hash}:{scroll_index}")

        # Exactly one registration of the storage path (also collapses any
        # legacy duplicate registrations of the same path).
        kept: list[str] = []
        path_present = False
        for path_entry in job.chunks:
            if path_entry == storage_path:
                if path_present:
                    continue
                path_present = True
            kept.append(path_entry)
        if not path_present:
            kept.append(storage_path)
        job.chunks = kept

        if new_size is not None:
            # Absolute form (idempotent): the delta is derived from what the
            # job ALREADY has registered for this path. A job rebuilt from
            # disk after the new file was written (restart recovery) holds
            # the new size already, so the delta is 0 — the old
            # ``size_delta`` form double-counted in that case.
            size_delta = new_size - job.chunk_sizes.get(storage_path, 0)
            job.chunk_sizes[storage_path] = new_size
        else:
            # Keep the size map in sync with the netted registration so a
            # later skeleton regeneration recomputes total_size exactly (D3).
            job.chunk_sizes[storage_path] = (
                job.chunk_sizes.get(storage_path, 0) + size_delta
            )
        job.total_size += size_delta
        job.last_activity = time.time()

    # ------------------------------------------------------------------
    # 4.4 – Full merge on finalization
    # ------------------------------------------------------------------

    def merge_session(self, session_id: str) -> dict[str, MergeResult]:
        """Merge all pages for a session.

        Returns a dict mapping page_url_hash → MergeResult.  The main page
        (page_url_hash="main") result contains the index.html content.
        Linked page results contain content to be stored in pages/.
        """
        results: dict[str, MergeResult] = {}

        # In-memory jobs are authoritative for the pages they cover.
        with self._lock:
            session_jobs = [
                job for job in self._jobs.values() if job.session_id == session_id
            ]
        seen_keys = {
            self._job_key(job.session_id, job.page_url_hash)
            for job in session_jobs
        }

        # Per-page union (server-runtime-reliability D5): a partially
        # repopulated memory (one page rebuilt after a restart, another
        # never touched) must no longer hide disk-only pages — rebuild
        # every persisted page that is missing from memory before merging.
        chunks_base = os.path.join(self.storage_root, session_id, "chunks")
        for pt in ("main", "linked"):
            pt_dir = os.path.join(chunks_base, pt)
            if not os.path.isdir(pt_dir):
                continue
            for page_hash in os.listdir(pt_dir):
                if not os.path.isdir(os.path.join(pt_dir, page_hash)):
                    continue
                key = self._job_key(session_id, page_hash)
                if key in seen_keys:
                    continue
                job = self._load_job_from_disk(session_id, pt, page_hash)
                if job is None:
                    continue
                session_jobs.append(job)
                seen_keys.add(key)

        for job in session_jobs:
            result = self._merge_job(job)
            result.page_url = job.page_url
            results[job.page_url_hash] = result
            # Clean up job
            self.remove_job(session_id, job.page_url_hash)

        return results

    def _cleanup_chunk_files(self, job: AssemblyJob) -> None:
        """Delete chunk files and skeleton from disk after successful merge.

        Per spec: \"all chunk files are deleted from
        <storage_root>/<session_id>/chunks/ to reclaim disk space\".
        Also removes the skeleton file since it is no longer needed.
        """
        # Delete individual chunk files
        if job.chunk_dir and os.path.isdir(job.chunk_dir):
            try:
                if safe_rmtree(self.storage_root, job.chunk_dir, ignore_errors=False):
                    logger.info(
                        "Chunk directory removed: session=%s page=%s dir=%s",
                        job.session_id,
                        job.page_url_hash,
                        job.chunk_dir,
                    )
            except OSError as exc:
                logger.warning(
                    "Failed to remove chunk directory: session=%s page=%s exc=%s",
                    job.session_id,
                    job.page_url_hash,
                    exc,
                )

        # Delete the skeleton-source marker next to the skeleton
        if job.skeleton_path:
            try:
                os.remove(self._source_marker_path(job.skeleton_path))
            except OSError:
                pass

        # Delete skeleton file
        if job.skeleton_path and os.path.exists(job.skeleton_path):
            try:
                os.remove(job.skeleton_path)
                logger.debug(
                    "Skeleton file removed: session=%s page=%s",
                    job.session_id,
                    job.page_url_hash,
                )
            except OSError as exc:
                logger.warning(
                    "Failed to remove skeleton file: session=%s page=%s exc=%s",
                    job.session_id,
                    job.page_url_hash,
                    exc,
                )

        # Clean up empty parent directories
        if job.chunk_dir:
            self._remove_empty_parents(job.chunk_dir, max_levels=3)
        if job.skeleton_path:
            skeletons_dir = os.path.dirname(job.skeleton_path)
            self._remove_empty_parents(skeletons_dir, max_levels=1)

    @staticmethod
    def _remove_empty_parents(path: str, max_levels: int = 3) -> None:
        """Remove empty parent directories up to max_levels."""
        current = path
        for _ in range(max_levels):
            parent = os.path.dirname(current)
            if not parent or parent == os.sep:
                break
            try:
                if os.path.isdir(parent) and not os.listdir(parent):
                    os.rmdir(parent)
                    current = parent
                else:
                    break
            except OSError:
                break

    def _merge_job(self, job: AssemblyJob) -> MergeResult:
        """Merge chunks into skeleton for a single page."""
        if not job.initialized or not job.skeleton_path:
            return MergeResult(success=False, reason="Job not initialized (no skeleton)")

        # Read skeleton
        try:
            with open(job.skeleton_path, "r", encoding="utf-8") as f:
                skeleton_html = f.read()
        except OSError as exc:
            return MergeResult(success=False, reason=f"Cannot read skeleton: {exc}")

        if not job.chunks:
            # No chunks beyond the skeleton itself — still clean up skeleton
            self._cleanup_chunk_files(job)
            return MergeResult(
                success=True,
                html=skeleton_html,
                stats={"total_chunks": 0, "total_size": job.total_size},
            )

        # 4.6 – Check complexity of skeleton AND chunks before attempting DOM merge
        complexity = self._analyze_job_complexity(job, skeleton_html)
        if complexity.is_complex:
            logger.warning(
                "Complex HTML detected for session=%s page=%s: %s — using safe merge",
                job.session_id,
                job.page_url_hash,
                complexity.reason,
            )
            result = self._safe_merge(job, skeleton_html)
            if result.success:
                self._cleanup_chunk_files(job)
            return result

        # Attempt intelligent DOM merge
        try:
            result_html = self._dom_merge(job, skeleton_html)
        except Exception as exc:
            logger.warning(
                "DOM merge failed for session=%s page=%s: %s — falling back to safe merge",
                job.session_id,
                job.page_url_hash,
                exc,
            )
            result = self._safe_merge(job, skeleton_html)
            if result.success:
                self._cleanup_chunk_files(job)
            return result

        # 4.7 – Validate merged output
        if not self.validate_html(result_html):
            logger.warning(
                "Merged HTML failed validation for session=%s page=%s — using safe merge",
                job.session_id,
                job.page_url_hash,
            )
            result = self._safe_merge(job, skeleton_html)
            if result.success:
                self._cleanup_chunk_files(job)
            return result

        # Clean up chunk files after successful merge
        self._cleanup_chunk_files(job)

        return MergeResult(
            success=True,
            html=result_html,
            stats={
                "total_chunks": len(job.chunks),
                "total_size": job.total_size,
            },
        )

    def _dom_merge(self, job: AssemblyJob, skeleton_html: str) -> str:
        """Intelligent DOM-based merge: port of findParentSelector + append logic.

        Reads all chunk files from disk, parses them with lxml, and merges
        by finding the parent container and appending new children.
        """
        # Parse skeleton
        skeleton_tree = etree.HTML(skeleton_html)

        # Read and concatenate all chunk body contents
        chunk_bodies: list[str] = []
        for chunk_path in job.chunks:
            try:
                with open(chunk_path, "r", encoding="utf-8") as f:
                    chunk_html = f.read()
                # Extract body content from chunk
                body_content = self._extract_body_content(chunk_html)
                if body_content:
                    chunk_bodies.append(body_content)
            except OSError:
                logger.warning("Cannot read chunk file: %s — skipping", chunk_path)
                continue

        if not chunk_bodies:
            return skeleton_html

        # Full-body subset check: if all chunk body content is already contained
        # in the skeleton body, return the skeleton unchanged.
        skeleton_body_text = self._extract_body_content(skeleton_html) or ""
        if skeleton_body_text:
            all_subset = all(cb in skeleton_body_text for cb in chunk_bodies)
            if all_subset:
                logger.info(
                    "DOM merge: all chunk bodies are subsets of skeleton "
                    "(session=%s page=%s) — returning skeleton",
                    job.session_id, job.page_url_hash,
                )
                return skeleton_html

        # Combine all chunk body content into one HTML fragment for merge
        combined_chunk_html = f"<html><body>{''.join(chunk_bodies)}</body></html>"
        chunk_tree = etree.HTML(combined_chunk_html)

        # Find matching parent container (port of findParentSelector)
        skeleton_body = skeleton_tree.find(".//body")
        chunk_body = chunk_tree.find(".//body")

        if skeleton_body is None or chunk_body is None:
            # Fallback: insert all chunk content before </body>
            return self._insert_chunks_before_body_end(skeleton_html, chunk_bodies)

        # Compare first children — if identical, the chunk is a superset
        skel_children = list(skeleton_body)
        chunk_children = list(chunk_body)

        if skel_children and chunk_children:
            first_skel = _serialize_preserving_raw_text(skel_children[0])
            first_chunk = _serialize_preserving_raw_text(chunk_children[0])
            if self._compare_html_blocks(first_skel, first_chunk):
                # First child matches — verify remaining chunk children are
                # already in the skeleton before declaring superset.
                skel_html = "".join(
                    _serialize_preserving_raw_text(c) for c in skel_children
                )
                all_in_skeleton = all(
                    _serialize_preserving_raw_text(c) in skel_html
                    for c in chunk_children
                )
                if all_in_skeleton:
                    # etree.tostring drops the skeleton's doctype — re-attach.
                    return self._ensure_doctype(
                        _serialize_preserving_raw_text(skeleton_tree)
                    )

        # Append chunk children to skeleton body with incremental element tracking
        skeleton_element_count = len(list(skeleton_body.iter()))
        for child in chunk_children:
            # Incremental element count check (O(1) per iteration instead of O(n))
            child_element_count = len(list(child.iter()))
            skeleton_element_count += child_element_count
            if skeleton_element_count > COMPLEXITY_ELEMENT_THRESHOLD:
                logger.warning(
                    "Element count exceeded threshold during DOM merge "
                    "(%d elements) — switching to insertion",
                    skeleton_element_count,
                )
                break
            skeleton_body.append(child)

        # D5: bare chunk-body text must survive the DOM append.  The
        # string-based strategy (_insert_chunks_before_body_end) concatenated
        # raw body fragments, so bare text reached the merged output; the DOM
        # port parses it into body.text (leading text) and element tails.
        # Element tails travel with their elements on append, but the leading
        # body .text does not — it was silently dropped.  Re-attach it at the
        # body insertion position: the tail of the body's last child (or the
        # body's own .text when the body has no children).
        chunk_body_text = chunk_body.text
        if chunk_body_text:
            body_children = list(skeleton_body)
            if body_children:
                last_child = body_children[-1]
                last_child.tail = (last_child.tail or "") + chunk_body_text
            else:
                skeleton_body.text = (skeleton_body.text or "") + chunk_body_text

        # etree.tostring drops the skeleton's doctype — re-attach.
        return self._ensure_doctype(
            _serialize_preserving_raw_text(skeleton_tree)
        )

    def _insert_chunks_before_body_end(
        self, skeleton_html: str, chunk_bodies: list[str]
    ) -> str:
        """Insert chunk body content before </body> in the skeleton.

        This is the core insertion strategy from HtmlAssembler.ts:
        split the skeleton at </body>, insert chunks, reassemble.
        """
        insertion_point = INSERTION_POINT
        parts = skeleton_html.split(insertion_point, 1)
        if len(parts) == 1:
            # No </body> found — try </html>
            if "</html>" in skeleton_html:
                parts = skeleton_html.split("</html>", 1)
                insertion_point = "</html>"
            else:
                # Last resort: append
                return skeleton_html + "".join(chunk_bodies)

        content = parts[0] + "".join(chunk_bodies) + insertion_point
        if len(parts) > 1:
            content += parts[1]
        return content

    # ------------------------------------------------------------------
    # 4.5 – Safe merge fallback
    # ------------------------------------------------------------------

    def _safe_merge(self, job: AssemblyJob, skeleton_html: str) -> MergeResult:
        """Safe merge: extract body content and concatenate with size limits.

        Port of safeHtmlMerge from merge-html.ts. Deduplicates chunk body
        content that is identical to or a subset of the skeleton body to
        prevent duplicated output.
        """
        try:
            # Extract body content from skeleton
            body1 = self._extract_body_content(skeleton_html) or ""

            # Extract body content from all chunks, skipping duplicates
            chunk_bodies: list[str] = []
            skipped_count = 0
            for chunk_path in job.chunks:
                try:
                    with open(chunk_path, "r", encoding="utf-8") as f:
                        chunk_html = f.read()
                    body = self._extract_body_content(chunk_html)
                    if body:
                        if body == body1 or body in body1:
                            logger.debug(
                                "Safe merge: skipping duplicate/subset chunk %s "
                                "(session=%s page=%s)",
                                chunk_path, job.session_id, job.page_url_hash,
                            )
                            skipped_count += 1
                        else:
                            chunk_bodies.append(body)
                except OSError:
                    continue

            if skipped_count > 0:
                logger.info(
                    "Safe merge: skipped %d duplicate chunks (session=%s page=%s)",
                    skipped_count, job.session_id, job.page_url_hash,
                )

            combined_content = body1 + "\n" + "\n".join(chunk_bodies)

            # Check size limit
            max_size = DEFAULT_MAX_HTML_SIZE
            if len(combined_content) > max_size:
                truncated = (
                    combined_content[: max_size - 1000]
                    + "\n<!-- Content truncated due to size limits -->"
                )
                result_html = self._create_simple_html_wrapper(
                    truncated, skeleton_html
                )
            else:
                result_html = self._create_simple_html_wrapper(
                    combined_content, skeleton_html
                )

            return MergeResult(
                success=True,
                html=result_html,
                stats={
                    "total_chunks": len(job.chunks),
                    "total_size": job.total_size,
                    "safe_merge": True,
                },
            )
        except Exception as exc:
            # Last resort: return skeleton as-is (truncated if needed)
            if len(skeleton_html) > DEFAULT_MAX_HTML_SIZE:
                skeleton_html = (
                    skeleton_html[: DEFAULT_MAX_HTML_SIZE]
                    + "\n<!-- Content truncated -->"
                )
            return MergeResult(
                success=True,
                html=skeleton_html,
                reason=f"Safe merge fallback: {exc}",
            )

    # ------------------------------------------------------------------
    # 4.6 – HTML complexity analysis
    # ------------------------------------------------------------------

    def _analyze_job_complexity(
        self, job: AssemblyJob, skeleton_html: str
    ) -> ComplexityResult:
        """Analyze complexity of skeleton + all chunks using per-document analysis.

        Element counts are summed across documents with early-exit if the
        combined total exceeds COMPLEXITY_ELEMENT_THRESHOLD.  Nesting depth
        and table checks run on each document independently; the maximum is
        taken across all documents.

        This eliminates the combined_html string concatenation that previously
        forced a single giant BeautifulSoup parse of all chunk HTML at once.
        Per-document nesting analysis is also semantically more correct: lxml
        re-roots concatenated HTML, artificially flattening inter-document
        nesting depth.
        """
        combined_elements = 0

        # Count skeleton elements with early-exit
        try:
            skel_tree = etree.HTML(skeleton_html)
            if skel_tree is not None:
                combined_elements += len(list(skel_tree.iter()))
        except Exception:
            pass

        if combined_elements > COMPLEXITY_ELEMENT_THRESHOLD:
            return ComplexityResult(
                is_complex=True,
                element_count=combined_elements,
                max_nesting=0,
                large_table_count=0,
                reason=f"Too many elements (skeleton+chunks): {combined_elements}",
            )

        # Count chunk elements with early-exit, storing HTML for per-document
        # nesting/table analysis below (avoids a second disk read pass).
        chunk_htmls: list[str] = []
        for chunk_path in job.chunks:
            try:
                with open(chunk_path, "r", encoding="utf-8") as f:
                    chunk_html = f.read()
            except OSError:
                continue
            try:
                chunk_tree = etree.HTML(chunk_html)
                if chunk_tree is not None:
                    combined_elements += len(list(chunk_tree.iter()))
            except Exception:
                pass
            if combined_elements > COMPLEXITY_ELEMENT_THRESHOLD:
                return ComplexityResult(
                    is_complex=True,
                    element_count=combined_elements,
                    max_nesting=0,
                    large_table_count=0,
                    reason=f"Too many elements (skeleton+chunks): {combined_elements}",
                )
            chunk_htmls.append(chunk_html)

        # Per-document nesting / table analysis: skeleton first, then each chunk.
        # Track maximums across all documents.
        max_nesting = 0
        max_large_table_count = 0
        is_complex = False
        reason = None

        for doc_html in [skeleton_html] + chunk_htmls:
            doc_result = self.analyze_html_complexity(doc_html)
            max_nesting = max(max_nesting, doc_result.max_nesting)
            max_large_table_count = max(max_large_table_count, doc_result.large_table_count)
            if doc_result.is_complex and not is_complex:
                is_complex = True
                reason = doc_result.reason

        return ComplexityResult(
            is_complex=is_complex,
            element_count=combined_elements,
            max_nesting=max_nesting,
            large_table_count=max_large_table_count,
            reason=reason,
        )

    def analyze_html_complexity(self, html_content: str) -> ComplexityResult:
        """Analyze HTML complexity to detect potential exponential growth.

        Port of analyzeHtmlComplexity from merge-html.ts.
        Thresholds:
        - Element count > 100K
        - Nesting depth > 50 levels
        - Tables with > 5K rows
        - Nested tables (table > table) count > 10
        """
        try:
            tree = etree.HTML(html_content)
        except Exception:
            return ComplexityResult(
                is_complex=True,
                element_count=0,
                max_nesting=0,
                large_table_count=0,
                reason="Failed to parse HTML",
            )

        # Count total elements and calculate max nesting depth in a single O(N)
        # top-down pass.  Parents are always visited before their children by
        # tree.iter(), so depth_map[parent] is always populated when we process
        # a child.  This replaces the former O(N × D) approach that called
        # elem.iterancestors() (O(D)) for every one of N elements.
        #
        # NOTE: we key by the lxml element object directly (not id()) to avoid
        # id re-use bugs — lxml proxy objects can share memory addresses after
        # earlier proxies are garbage-collected.
        depth_map: dict = {}  # lxml element → nesting depth
        element_count = 0
        max_nesting = 0
        for elem in tree.iter():
            element_count += 1
            parent = elem.getparent()
            d = (depth_map.get(parent, -1) + 1) if parent is not None else 0
            depth_map[elem] = d
            if d > max_nesting:
                max_nesting = d

        # Count large tables (> 5K rows)
        large_table_count = 0
        for table in tree.iter("table"):
            row_count = len(list(table.iter("tr")))
            if row_count > COMPLEXITY_TABLE_ROW_THRESHOLD:
                large_table_count += 1

        # Check nested tables (table > table)
        nested_table_count = 0
        for table in tree.iter("table"):
            nested = list(table.iter("table"))
            # Subtract 1 for the table itself
            if len(nested) - 1 > 0:
                nested_table_count += len(nested) - 1

        # Determine complexity
        is_complex = False
        reason = None

        if element_count > COMPLEXITY_ELEMENT_THRESHOLD:
            is_complex = True
            reason = f"Too many elements: {element_count}"
        elif max_nesting > COMPLEXITY_NESTING_THRESHOLD:
            is_complex = True
            reason = f"Deeply nested elements: {max_nesting} levels"
        elif large_table_count > 0:
            is_complex = True
            reason = f"Large tables detected: {large_table_count}"
        elif nested_table_count > 10:
            is_complex = True
            reason = f"Excessive nested tables: {nested_table_count}"

        # Check for duplicate body content
        body1 = self._extract_body_content(html_content)
        if body1 and html_content.count(body1) > 1:
            is_complex = True
            reason = "Duplicate content detected"

        return ComplexityResult(
            is_complex=is_complex,
            element_count=element_count,
            max_nesting=max_nesting,
            large_table_count=large_table_count,
            reason=reason,
        )

    # ------------------------------------------------------------------
    # 4.7 – Merged HTML validation
    # ------------------------------------------------------------------

    def validate_html(self, html_content: str) -> bool:
        """Validate merged HTML for well-formedness.

        Checks:
        - Has basic HTML structure (html, head, body tags)
        - Can be parsed by lxml without fatal errors
        - Has a <body> tag
        """
        if not html_content or not isinstance(html_content, str):
            return False

        # Basic structure check
        lower = html_content.strip().lower()
        if not (
            "<html" in lower
            or "<!doctype" in lower
            or "<head" in lower
            or "<body" in lower
        ):
            return False

        # Parse with lxml to check well-formedness
        try:
            tree = etree.HTML(html_content)
            if tree is None:
                return False
            # Must have a body element
            body = tree.find(".//body")
            return body is not None
        except Exception:
            return False

    # ------------------------------------------------------------------
    # 4.8 – Linked page merge (separate per pageUrl)
    # ------------------------------------------------------------------

    def merge_linked_pages(self, session_id: str) -> dict[str, MergeResult]:
        """Merge all linked pages for a session.

        Returns a dict mapping page_url_hash → MergeResult for linked pages only.
        Each linked page's chunks are merged independently and stored in
        the pages/ directory.
        """
        results: dict[str, MergeResult] = {}

        # Find linked page jobs
        with self._lock:
            linked_jobs = [
                job
                for job in self._jobs.values()
                if job.session_id == session_id and job.page_type == "linked"
            ]

        if not linked_jobs:
            # Try loading from disk
            linked_jobs = self._load_jobs_from_disk(session_id, page_type="linked")

        for job in linked_jobs:
            result = self._merge_job(job)
            results[job.page_url_hash] = result

            # Write merged HTML to pages/ directory
            if result.success and result.html:
                pages_dir = os.path.join(
                    self.storage_root, session_id, "pages"
                )
                os.makedirs(pages_dir, exist_ok=True)
                page_path = os.path.join(pages_dir, f"{job.page_url_hash}.html")
                with open(page_path, "w", encoding="utf-8") as f:
                    f.write(result.html)
                logger.info(
                    "Linked page merged: session=%s page=%s path=%s size=%d",
                    session_id,
                    job.page_url_hash,
                    page_path,
                    len(result.html),
                )

            self.remove_job(session_id, job.page_url_hash)

        return results

    # ------------------------------------------------------------------
    # Disk-based job loading (for sessions that were uploaded but not
    # yet assembled — e.g. after server restart)
    # ------------------------------------------------------------------

    def _load_jobs_from_disk(
        self, session_id: str, page_type: Optional[str] = None
    ) -> list[AssemblyJob]:
        """Load assembly jobs from the chunk files on disk.

        This is used when in-memory jobs have been lost (e.g. server restart)
        and we need to assemble from the stored chunk files.  Iterates the
        persisted page directories and delegates each page to
        ``_load_job_from_disk``.
        """
        jobs: list[AssemblyJob] = []
        chunks_base = os.path.join(self.storage_root, session_id, "chunks")
        if not os.path.isdir(chunks_base):
            return jobs

        for pt in ("main", "linked"):
            if page_type and pt != page_type:
                continue
            pt_dir = os.path.join(chunks_base, pt)
            if not os.path.isdir(pt_dir):
                continue

            for page_hash in os.listdir(pt_dir):
                page_dir = os.path.join(pt_dir, page_hash)
                if not os.path.isdir(page_dir):
                    continue

                job = self._load_job_from_disk(session_id, pt, page_hash)
                if job is not None:
                    jobs.append(job)

        return jobs

    def _load_job_from_disk(
        self, session_id: str, page_type: str, page_url_hash: str
    ) -> Optional[AssemblyJob]:
        """Rebuild a single page's assembly job from persisted files.

        Restores ``skeleton_path``/``initialized``/
        ``skeleton_source_scroll_index`` and registers all persisted chunks
        in scroll order (the scroll-0 chunk is consumed by the skeleton via
        the existing containment check, so the merge never emits the first
        screen twice).  The rebuilt job is registered in ``_jobs`` so the
        merge's post-merge cleanup removes it.

        Returns:
            The rebuilt job, or ``None`` when nothing mergeable is
            persisted for the page (no skeleton file and no first chunk to
            reconstruct it from).
        """
        key = self._job_key(session_id, page_url_hash)
        chunk_dir = os.path.join(
            self.storage_root,
            session_id,
            "chunks",
            page_type,
            page_url_hash,
        )
        job = AssemblyJob(
            job_id=key,
            session_id=session_id,
            page_url_hash=page_url_hash,
            page_type=page_type,
            page_url=None,
            chunk_dir=chunk_dir,
        )

        # Find chunk files (sorted by scroll index from filename)
        chunk_files: list[tuple[int, str]] = []
        if os.path.isdir(chunk_dir):
            for fname in os.listdir(chunk_dir):
                fpath = os.path.join(chunk_dir, fname)
                if os.path.isfile(fpath) and fname.endswith(".html"):
                    try:
                        scroll_idx = int(fname.replace(".html", ""))
                        chunk_files.append((scroll_idx, fpath))
                    except ValueError:
                        # Non-numeric filename — include at end
                        chunk_files.append((999999, fpath))

        chunk_files.sort(key=lambda x: x[0])

        # Skeleton source scroll index: the actual lowest persisted index
        # (the extension protocol uses 0, but a page whose first screen was
        # re-captured or uploaded out of order must not be assumed to
        # start at 0). An explicit marker recorded by initialize_skeleton
        # wins over the inference (see below).
        lowest_index = next(
            (idx for idx, _p in chunk_files if idx != 999999), 0
        )
        source_index = lowest_index
        source_path = os.path.join(chunk_dir, f"{source_index}.html")

        # Find skeleton
        skeleton_path = os.path.join(
            self.storage_root, session_id, "skeletons", f"{page_url_hash}.html"
        )
        skeleton_from_first_chunk = False
        skip_scroll_zero = False
        if os.path.exists(skeleton_path):
            job.skeleton_path = skeleton_path
            job.initialized = True
            # The extension protocol always initializes the skeleton from
            # the scrollIndex-0 chunk (route-level initialize_skeleton with
            # scroll_index=body.scrollIndex on the genuinely first chunk).
            marker = self._source_marker_path(skeleton_path)
            if os.path.exists(marker):
                try:
                    with open(marker, "r") as f:
                        source_index = int(f.read().strip())
                    source_path = os.path.join(chunk_dir, f"{source_index}.html")
                except (OSError, ValueError):
                    pass
            job.skeleton_source_scroll_index = source_index
            with open(skeleton_path, "r", encoding="utf-8") as f:
                skeleton_html = f.read()
            job.total_size = len(skeleton_html.encode("utf-8"))

            # Restart-during-upload dedup (3.6): the skeleton is built
            # from the scrollIndex-0 chunk, so its content is contained
            # in the skeleton document. If the 0.html chunk on disk IS
            # the skeleton source, mark it consumed so the merge below
            # does not emit the first screen a second time.
            first_chunk_path = source_path
            if os.path.exists(first_chunk_path):
                with open(first_chunk_path, "r", encoding="utf-8") as f:
                    first_chunk_html = f.read()
                if (
                    first_chunk_html
                    and first_chunk_html in skeleton_html
                ):
                    skip_scroll_zero = True
                    logger.info(
                        "Skeleton already contains scroll-0 chunk — "
                        "marked consumed: session=%s page=%s",
                        session_id, page_url_hash,
                    )
        else:
            # No explicit skeleton file — fall back to using the first
            # chunk (scrollIndex 0) as the skeleton.  This handles
            # server restarts where in-memory jobs are lost and the
            # skeleton was never written because the upload route
            # previously didn't call initialize_skeleton().
            first_chunk_path = source_path
            if os.path.exists(first_chunk_path):
                # Write the skeleton file from the first chunk
                with open(first_chunk_path, "r", encoding="utf-8") as f:
                    first_chunk_html = f.read()
                self.initialize_skeleton(
                    job, first_chunk_html, scroll_index=source_index
                )
                skeleton_from_first_chunk = True
                # The reconstructed skeleton consumes the scroll-0 chunk —
                # record its dedup key so a caller that has just persisted
                # that chunk (ensure_job on the upload route, which writes
                # the file before registering) recognizes it as already
                # consumed instead of appending the first screen on top of
                # the skeleton a second time.
                job.chunk_dedup_keys.add(
                    f"{self.compute_content_hash(first_chunk_html)}:{source_index}"
                )
                logger.info(
                    "Reconstructed skeleton from first chunk: session=%s page=%s",
                    session_id, page_url_hash,
                )
            # else: no first chunk either — job won't be initialized

        # Determine whether scrollIndex 0 was consumed by the skeleton:
        # either it was used to reconstruct the skeleton above, or an
        # existing skeleton document already contains its content
        # (both mean the merge must not emit it a second time).
        skip_scroll_zero = skip_scroll_zero or skeleton_from_first_chunk

        for scroll_idx, fpath in chunk_files:
            # Skip the source chunk if it was used as the skeleton
            if skip_scroll_zero and scroll_idx == source_index:
                continue
            size = os.path.getsize(fpath)
            # Compute hash for dedup tracking
            with open(fpath, "r", encoding="utf-8") as f:
                content = f.read()
            content_hash = self.compute_content_hash(content)

            dedup_key = f"{content_hash}:{scroll_idx}"
            if dedup_key not in job.chunk_dedup_keys:
                job.chunk_dedup_keys.add(dedup_key)
                job.chunks.append(fpath)
                job.chunk_sizes[fpath] = size
                job.total_size += size

        if not job.initialized:
            # No skeleton — can't merge
            return None

        with self._lock:
            # A concurrent rebuild (or an upload that created the job while
            # this one read the disk) may have registered the page already:
            # keep the registered job so there is exactly one per page.
            existing = self._jobs.get(key)
            if existing is not None:
                return existing
            self._jobs[key] = job
        return job

    # ------------------------------------------------------------------
    # Helper methods
    # ------------------------------------------------------------------

    @staticmethod
    def _ensure_doctype(html: str) -> str:
        """Prepend the HTML5 doctype when a document-shaped HTML lacks one.

        The extension captures pages via
        ``document.documentElement.outerHTML``, which has no doctype —
        without one the merged output renders in quirks mode.  Idempotent:
        input that already carries a doctype (or is a bare fragment, where
        prepending could corrupt body content) is returned unchanged.
        """
        stripped = html.lstrip()
        if stripped[:9].lower().startswith("<!doctype"):
            return html
        if stripped[:5].lower().startswith("<html"):
            return f"<!DOCTYPE html>\n{html}"
        return html

    def _ensure_insertion_point(self, skeleton: str) -> str:
        """Ensure the skeleton HTML has the </body> insertion point.

        Port of ensureInsertionPoint from HtmlAssembler.ts.
        """
        if INSERTION_POINT in skeleton.lower():
            return skeleton

        lower = skeleton.lower()
        if "</body>" in lower:
            return skeleton

        if "</html>" in lower:
            return skeleton.replace("</html>", f"{INSERTION_POINT}\n</html>")

        # Fallback: append insertion point at the end
        return skeleton + INSERTION_POINT

    @staticmethod
    def _extract_body_content(html_content: str) -> Optional[str]:
        """Extract the innerHTML of <body> from an HTML string.

        Uses a fast string-split approach: O(N) time, O(1) extra memory
        (the returned slice references the input string — no parse tree is
        allocated).  Falls back to regex, and finally to lxml for bare HTML
        fragments that have no <body> tag (lxml wraps any fragment in
        html/body when it parses, so the body element is always present).
        """
        # Fast path: string-split
        lower = html_content.lower()
        start_tag = lower.find("<body")
        if start_tag != -1:
            tag_close = html_content.find(">", start_tag)
            end_tag = lower.rfind("</body>")
            if tag_close != -1 and end_tag > tag_close:
                return html_content[tag_close + 1 : end_tag]

        # Fallback: regex extraction
        match = re.search(
            r"<body[^>]*>(.*)</body>", html_content, re.DOTALL | re.IGNORECASE
        )
        if match:
            return match.group(1)

        # Final fallback: lxml for bare HTML fragments with no <body> tag.
        # lxml wraps bare fragments in a full html/body structure, so the body
        # element is always present after parsing.  This fallback is only
        # reached for fragment inputs (which are small by nature), so the
        # parse overhead is acceptable.
        try:
            tree = etree.HTML(html_content)
            if tree is not None:
                body = tree.find(".//body")
                if body is not None:
                    body_inner = (body.text or "") + "".join(
                        _serialize_preserving_raw_text(c) for c in body
                    )
                    if body_inner:
                        return body_inner
        except Exception:
            pass

        return None

    @staticmethod
    def _create_simple_html_wrapper(content: str, template_html: str) -> str:
        """Create a simple HTML wrapper for merged content.

        Port of createSimpleHtmlWrapper from merge-html.ts.
        Uses lxml instead of BeautifulSoup to reduce memory overhead
        (~5–10× vs ~50–100× the template string size).
        """
        try:
            tree = etree.HTML(template_html)
            title_el = tree.find(".//title") if tree is not None else None
            title = (
                "".join(title_el.itertext()) if title_el is not None else None
            ) or "Merged Content"
            head_el = tree.find(".//head") if tree is not None else None
            if head_el is not None:
                head_content = (head_el.text or "") + "".join(
                    _serialize_preserving_raw_text(c) for c in head_el
                )
            else:
                head_content = ""
        except Exception:
            title = "Merged Content"
            head_content = ""

        escaped_title = html.escape(title)
        return (
            f"<!DOCTYPE html>\n"
            f"<html>\n"
            f"<head>\n"
            f"  <meta charset=\"UTF-8\">\n"
            f"  <title>{escaped_title}</title>\n"
            f"  {head_content}\n"
            f"</head>\n"
            f"<body>\n"
            f"  {content}\n"
            f"</body>\n"
            f"</html>"
        )

    @staticmethod
    def _compare_html_blocks(html1: str, html2: str) -> bool:
        """Compare two HTML blocks after normalizing whitespace.

        Port of compareHTMLBlocks from merge-html.ts.
        """
        norm1 = re.sub(r"\s", "", html1).lower()
        norm2 = re.sub(r"\s", "", html2).lower()
        return norm1 == norm2


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

html_merger_service = HtmlMergerService()
