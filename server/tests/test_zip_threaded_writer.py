"""Tests for the threaded archive writer (server-runtime-reliability 4.1–4.4).

Verifies the D6 split of ``_assemble_zip``:
  4.1 – async gather phase freezes an immutable ``_ZipWritePlan``; the pure
        sync ``_write_zip`` runs via ``asyncio.to_thread`` and never touches
        the DB session.
  4.2 – the worker reports steps into a thread-safe counter; the async shell
        polls it and persists progress on the event loop with the existing
        batched flush cadence.
  4.3 – the single-file embed write also runs off the event loop.
  4.4 – a worker exception marks the session failed and removes the partial
        archive (existing error handling unchanged).
"""

import asyncio
import os
import threading
import time
import types
import zipfile

import pytest

import app.services.zip_assembler as za_module
from app.models.session import SessionStatus
from app.services.html_converter import html_converter_service
from app.services.zip_assembler import (
    ZipAssemblerService,
    generate_safe_filename,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def storage_root(tmp_path):
    """Create a temporary storage root directory."""
    return str(tmp_path)


@pytest.fixture
def assembler(storage_root):
    """Create a ZipAssemblerService with a temp storage root."""
    return ZipAssemblerService(storage_root=storage_root)


def _make_resource(local_path: str, storage_path: str):
    """Create a mock resource object for testing."""
    return types.SimpleNamespace(
        id=f"res-{local_path.replace('/', '-')}",
        local_path=local_path,
        storage_path=storage_path,
        content_type="application/octet-stream",
        size=100,
    )


def _make_session(session_id: str):
    """Mock session object carrying every field _assemble_zip touches."""
    return types.SimpleNamespace(
        id=session_id,
        url="https://example.com/page",
        status="assembling",
        assembly_phase="assembling_zip",
        assembly_progress_pct=0,
        error_message=None,
        options={},
    )


class MockDB:
    """Mock AsyncSession whose flush is a no-op."""

    def __init__(self):
        self.flush_count = 0

    async def flush(self):
        self.flush_count += 1


def _prepare_resources(storage_root, session_id, count=30):
    """Create a session dir with ``count`` small resource files on disk."""
    session_dir = os.path.join(storage_root, session_id)
    resources_dir = os.path.join(session_dir, "resources", "images")
    os.makedirs(resources_dir, exist_ok=True)
    records = []
    for i in range(count):
        rpath = os.path.join(resources_dir, f"img-{i:03d}.jpg")
        with open(rpath, "wb") as f:
            f.write(b"\x00" * 64)
        records.append(_make_resource(f"images/img-{i:03d}.jpg", rpath))
    return session_dir, records


def _expected_zip_path(storage_root, session):
    """The archive path _assemble_zip derives from the session URL."""
    session_dir = os.path.join(storage_root, session.id)
    return os.path.join(
        session_dir, generate_safe_filename(session.url, ".zip"),
    )


# ---------------------------------------------------------------------------
# 4.1/4.2 – Event-loop responsiveness during a large assembly
# ---------------------------------------------------------------------------


class TestEventLoopResponsiveness:
    """Spec scenario: Other requests served during assembly."""

    @pytest.mark.asyncio
    async def test_loop_stays_responsive_while_writer_thread_blocks(
        self, assembler, storage_root, monkeypatch,
    ):
        """A concurrent coroutine completes in < 1 s while a large assembly
        blocks a worker thread.

        The (patched) sync writer sleeps ~0.65 s of blocking "compression"
        work. While it runs, a trivial health-ping coroutine must finish
        well within a second — the archive writing never occupies the
        event loop.
        """
        session_id = "threaded-responsive"
        _session_dir, resources = _prepare_resources(
            storage_root, session_id, count=30,
        )
        session = _make_session(session_id)
        db = MockDB()

        loop_thread = threading.get_ident()
        writer_threads: set = set()
        update_threads: set = set()

        def slow_write_zip(plan, progress_cb):
            # Simulated blocking compression in the worker thread.
            writer_threads.add(threading.get_ident())
            for step in sorted(plan.checkpoints):
                progress_cb(step)
                time.sleep(0.05)
            return 0

        monkeypatch.setattr(za_module, "_write_zip", slow_write_zip)

        original_update = assembler._update_progress

        async def tracking_update(db, session, phase, pct, **kwargs):
            update_threads.add(threading.get_ident())
            await original_update(db, session, phase, pct, **kwargs)

        monkeypatch.setattr(assembler, "_update_progress", tracking_update)

        zip_task = asyncio.create_task(assembler._assemble_zip(
            session_id, db, session,
            "<html><body><p>Big page</p></body></html>",
            {}, {}, {}, {}, None,
            all_resources=resources,
        ))

        # The assembly is mid-write...
        await asyncio.sleep(0.15)
        assert not zip_task.done(), "slow assembly must still be running"

        # ...yet a fake health call completes promptly.
        t0 = time.monotonic()
        await asyncio.sleep(0.01)  # trivial await (fake /health handler)
        ping_latency = time.monotonic() - t0
        await asyncio.wait_for(zip_task, timeout=10)

        assert zip_task.result() is not None
        # Spec threshold: a concurrent health call responds within 1 second.
        assert ping_latency < 1.0, (
            f"event loop starved during assembly: ping took {ping_latency:.3f}s"
        )
        # The writer ran OFF the event loop; all progress persistence ran
        # ON it (the worker never touched the DB session).
        assert writer_threads and writer_threads.isdisjoint({loop_thread})
        assert update_threads == {loop_thread}

    @pytest.mark.asyncio
    async def test_real_writer_runs_in_worker_thread(
        self, assembler, storage_root, monkeypatch,
    ):
        """The REAL _write_zip executes off the event loop and the produced
        archive is valid (plan freeze integration)."""
        session_id = "threaded-real-writer"
        _session_dir, resources = _prepare_resources(
            storage_root, session_id, count=5,
        )
        session = _make_session(session_id)
        db = MockDB()

        loop_thread = threading.get_ident()
        writer_threads: set = set()
        real_writer = za_module._write_zip

        def thread_spy_writer(plan, progress_cb):
            writer_threads.add(threading.get_ident())
            return real_writer(plan, progress_cb)

        monkeypatch.setattr(za_module, "_write_zip", thread_spy_writer)

        zip_path = await assembler._assemble_zip(
            session_id, db, session,
            "<html><body><p>Index</p></body></html>",
            {"abc123": "<html><body><p>Linked</p></body></html>"},
            {"abc123": "https://example.com/linked"},
            {"abc123": "linked.html"},
            {}, "text content",
            all_resources=resources,
            content_md="# Index",
        )

        assert zip_path is not None
        assert os.path.exists(zip_path)
        assert writer_threads.isdisjoint({loop_thread})
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
        assert "index.html" in names
        assert "content.txt" in names
        assert "content.md" in names
        assert "pages/linked.html" in names
        assert "images/img-000.jpg" in names
        assert "images/img-004.jpg" in names


# ---------------------------------------------------------------------------
# 4.2 – Progress advances through the existing field, batched cadence kept
# ---------------------------------------------------------------------------


class TestProgressBridge:
    """Spec scenario: Progress still reported (at the batched cadence)."""

    @pytest.mark.asyncio
    async def test_progress_advances_while_worker_thread_writes(
        self, assembler, storage_root, monkeypatch,
    ):
        """While the worker thread is mid-write, progress advances through
        session.assembly_progress_pct on the event loop; the (pct, flush)
        sequence reproduces the plan checkpoints + final 100 exactly."""
        session_id = "threaded-progress"
        _session_dir, resources = _prepare_resources(
            storage_root, session_id, count=25,
        )
        session = _make_session(session_id)
        db = MockDB()

        events: list = []  # ("worker_report" | "update", timestamp, ...)
        captured: dict = {}

        def slow_write_zip(plan, progress_cb):
            captured["plan"] = plan

            def reporting_cb(step):
                events.append(("worker_report", time.monotonic(), step))
                progress_cb(step)

            for step in sorted(plan.checkpoints):
                reporting_cb(step)
                time.sleep(0.05)  # simulated blocking compression
            events.append(("worker_done", time.monotonic(), None))
            return 0

        monkeypatch.setattr(za_module, "_write_zip", slow_write_zip)

        original_update = assembler._update_progress

        async def observing_update(db, session, phase, pct, **kwargs):
            await original_update(db, session, phase, pct, **kwargs)
            events.append((
                "update", time.monotonic(),
                (pct, kwargs.get("flush", True)),
                session.assembly_phase, session.assembly_progress_pct,
            ))

        monkeypatch.setattr(assembler, "_update_progress", observing_update)

        zip_path = await assembler._assemble_zip(
            session_id, db, session,
            "<html><body><p>Index</p></body></html>",
            {}, {}, {}, {}, None,
            all_resources=resources,
        )

        assert zip_path is not None
        worker_done_t = next(
            e[1] for e in events if e[0] == "worker_done"
        )
        updates = [e for e in events if e[0] == "update"]

        # Progress advanced through the EXISTING fields while the writer
        # was still running (not only at completion).
        midflight = [
            e for e in updates
            if e[1] < worker_done_t and 0 < e[2][0] < 100
        ]
        assert midflight, (
            "progress must advance on the event loop while the worker writes"
        )
        # The in-memory session fields actually moved.
        assert any(e[3] == "assembling_zip" and 0 < e[4] < 100 for e in updates)

        # Exact batched cadence: one update per plan checkpoint (same
        # order and flush flags) plus the final 100 boundary flush.
        plan = captured["plan"]
        expected = (
            [(pct, flush) for pct, flush in plan.checkpoints.values()]
            + [(100, True)]
        )
        observed = [e[2] for e in updates]
        assert observed == expected

        # DB flushes stay batched (only flagged checkpoints + final flush).
        assert db.flush_count == sum(1 for _pct, flush in expected if flush)

    @pytest.mark.asyncio
    async def test_bridge_counter_is_thread_safe(
        self, assembler, storage_root, monkeypatch,
    ):
        """The bridge records every step reported by the worker, in order,
        regardless of polling timing (no lost progress)."""
        session_id = "threaded-bridge-safety"
        _session_dir, resources = _prepare_resources(
            storage_root, session_id, count=12,
        )
        session = _make_session(session_id)
        db = MockDB()

        reported: list = []
        captured: dict = {}

        def fast_write_zip(plan, progress_cb):
            # Report everything immediately (writer finishes before the
            # shell's first poll tick can even run).
            captured["plan"] = plan
            for step in sorted(plan.checkpoints):
                progress_cb(step)
                reported.append(step)
            return 0

        monkeypatch.setattr(za_module, "_write_zip", fast_write_zip)

        seen: list = []
        original_update = assembler._update_progress

        async def recording_update(db, session, phase, pct, **kwargs):
            seen.append(pct)
            await original_update(db, session, phase, pct, **kwargs)

        monkeypatch.setattr(assembler, "_update_progress", recording_update)

        await assembler._assemble_zip(
            session_id, db, session,
            "<html><body><p>Index</p></body></html>",
            {}, {}, {}, {}, None,
            all_resources=resources,
        )

        # Every reported step was replayed on the loop, in order, with its
        # checkpoint pct — none lost — plus the final 100 boundary.
        expected_pcts = (
            [pct for pct, _flush in captured["plan"].checkpoints.values()]
            + [100]
        )
        assert seen == expected_pcts


# ---------------------------------------------------------------------------
# 4.4 – Worker failure handled
# ---------------------------------------------------------------------------


class TestWorkerFailure:
    """Spec scenario: Worker failure handled."""

    @pytest.mark.asyncio
    async def test_worker_exception_marks_failed_and_removes_partial_file(
        self, assembler, storage_root, monkeypatch,
    ):
        """An exception in the worker thread propagates to the existing
        error handling: session marked failed, partial archive removed."""
        session_id = "threaded-worker-failure"
        _session_dir, resources = _prepare_resources(
            storage_root, session_id, count=3,
        )
        session = _make_session(session_id)
        db = MockDB()

        loop_thread = threading.get_ident()

        def exploding_writer(plan, progress_cb):
            # Simulate a crash mid-write in the worker thread: a partial
            # archive already exists on disk when the exception is raised.
            assert threading.get_ident() != loop_thread
            with open(plan.zip_path, "wb") as f:
                f.write(b"PK\x03\x04 partial archive bytes")
            progress_cb(1)
            raise RuntimeError("simulated disk failure mid-write")

        monkeypatch.setattr(za_module, "_write_zip", exploding_writer)

        expected_path = _expected_zip_path(storage_root, session)
        zip_path = await assembler._assemble_zip(
            session_id, db, session,
            "<html><body><p>Index</p></body></html>",
            {}, {}, {}, {}, None,
            all_resources=resources,
        )

        assert zip_path is None
        # Existing assembly error handling (6.6) — unchanged by the
        # threading split.
        assert session.status == SessionStatus.FAILED
        assert session.error_message == "ZIP assembly failed"
        assert session.assembly_phase is None
        assert session.assembly_progress_pct is None
        assert not os.path.exists(expected_path), (
            "partial archive must be removed after a worker failure"
        )

    @pytest.mark.asyncio
    async def test_zipfile_open_failure_in_worker_marks_failed(
        self, assembler, storage_root, monkeypatch,
    ):
        """A failure raised by the real writer machinery (e.g. the archive
        cannot be opened) takes the same failure path."""
        session_id = "threaded-open-failure"
        _session_dir, resources = _prepare_resources(
            storage_root, session_id, count=2,
        )
        session = _make_session(session_id)
        db = MockDB()

        original_open = zipfile.ZipFile.__init__

        def failing_init(self, file, mode="r", *args, **kwargs):
            if mode == "w":
                raise OSError("simulated unwritable output path")
            return original_open(self, file, mode, *args, **kwargs)

        monkeypatch.setattr(zipfile.ZipFile, "__init__", failing_init)

        expected_path = _expected_zip_path(storage_root, session)
        zip_path = await assembler._assemble_zip(
            session_id, db, session,
            "<html><body><p>Index</p></body></html>",
            {}, {}, {}, {}, None,
            all_resources=resources,
        )

        assert zip_path is None
        assert session.status == SessionStatus.FAILED
        assert session.error_message == "ZIP assembly failed"
        assert not os.path.exists(expected_path)


# ---------------------------------------------------------------------------
# 4.3 – Single-file writes also run off the event loop
# ---------------------------------------------------------------------------


class TestSingleFileOffLoop:
    """Task 4.3: the single-file branch never writes on the event loop."""

    @pytest.mark.asyncio
    async def test_single_file_writes_run_in_worker_threads(
        self, assembler, storage_root, monkeypatch,
    ):
        """Both the streaming single-file write and the content.txt embed
        execute off the event loop (asyncio.to_thread)."""
        session_id = "threaded-single-file"
        session_dir = os.path.join(storage_root, session_id)
        os.makedirs(session_dir, exist_ok=True)
        session = _make_session(session_id)
        db = MockDB()

        loop_thread = threading.get_ident()
        write_threads: set = set()
        embed_threads: set = set()

        original_write = html_converter_service.write_single_file_to_disk

        def spy_write(*args, **kwargs):
            write_threads.add(threading.get_ident())
            return original_write(*args, **kwargs)

        monkeypatch.setattr(
            html_converter_service, "write_single_file_to_disk", spy_write,
        )

        original_embed = ZipAssemblerService._embed_content_txt

        def spy_embed(html_path, content_text):
            # Set as an instance attribute, so it is NOT auto-bound: this
            # signature matches the to_thread(...) call arguments.
            embed_threads.add(threading.get_ident())
            return original_embed(assembler, html_path, content_text)

        monkeypatch.setattr(assembler, "_embed_content_txt", spy_embed)

        html_path = await assembler._assemble_single_file(
            session_id, db, session,
            "<!DOCTYPE html><html><body><p>Single</p></body></html>",
            "https://example.com/page",
            {},  # filename_map
            "content text with -- dashes",
        )

        assert html_path is not None
        assert os.path.exists(html_path)
        with open(html_path, "r", encoding="utf-8") as f:
            content = f.read()
        assert "content-txt-start" in content
        # Neither write ran on the event loop.
        assert write_threads and write_threads.isdisjoint({loop_thread})
        assert embed_threads and embed_threads.isdisjoint({loop_thread})


# ---------------------------------------------------------------------------
# Follow-up: images-only (gallery) ZIP branch off the event loop
# ---------------------------------------------------------------------------


def _make_image_resources(storage_root, session_id, count=12):
    """Create ``count`` image resource files on disk for the gallery ZIP."""
    session_dir = os.path.join(storage_root, session_id)
    resources_dir = os.path.join(session_dir, "resources", "images")
    os.makedirs(resources_dir, exist_ok=True)
    records = []
    for i in range(count):
        rpath = os.path.join(resources_dir, f"shot-{i:03d}.png")
        with open(rpath, "wb") as f:
            f.write(b"\x89PNG\r\n" + b"\x00" * 32)
        records.append(_make_resource(f"images/shot-{i:03d}.png", rpath))
    return records


class TestImagesOnlyOffLoop:
    """The gallery ZIP branch uses the same threaded writer (D6 follow-up).

    It HAS step-wise progress (gallery index.html + one step per entry,
    DB flush every 10 entries), so progress/cadence assertions apply.
    """

    @pytest.mark.asyncio
    async def test_images_only_zip_writes_off_loop_with_valid_archive(
        self, assembler, storage_root, monkeypatch,
    ):
        """The real writer runs off the event loop and the gallery archive
        is valid (gallery index.html + images at their archive paths)."""
        session_id = "images-off-loop"
        records = _make_image_resources(storage_root, session_id, count=5)
        session = _make_session(session_id)
        db = MockDB()

        loop_thread = threading.get_ident()
        writer_threads: set = set()
        real_writer = za_module._write_zip

        def thread_spy_writer(plan, progress_cb):
            writer_threads.add(threading.get_ident())
            return real_writer(plan, progress_cb)

        monkeypatch.setattr(za_module, "_write_zip", thread_spy_writer)

        zip_path = await assembler._assemble_images_only_zip(
            session_id, db, session,
            main_html="<html><body><p>Gallery</p></body></html>",
            image_resources=records,
        )

        assert zip_path is not None
        assert os.path.exists(zip_path)
        assert writer_threads.isdisjoint({loop_thread})
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            gallery_html = zf.read("index.html").decode("utf-8")
        assert "images/shot-000.png" in names
        assert "images/shot-004.png" in names
        # The gallery <img> srcs reference the written entries.
        assert "images/shot-000.png" in gallery_html

    @pytest.mark.asyncio
    async def test_images_only_progress_advances_mid_write_with_batched_flush(
        self, assembler, storage_root, monkeypatch,
    ):
        """Progress advances through the existing field while the worker
        writes; the (pct, flush) sequence equals the plan checkpoints plus
        the final boundary flush (flush every 10 entries kept)."""
        session_id = "images-progress"
        records = _make_image_resources(storage_root, session_id, count=12)
        session = _make_session(session_id)
        db = MockDB()

        events: list = []
        captured: dict = {}

        def slow_write_zip(plan, progress_cb):
            captured["plan"] = plan
            for step in sorted(plan.checkpoints):
                progress_cb(step)
                time.sleep(0.03)  # simulated blocking compression
            events.append(("worker_done", time.monotonic()))
            return 0

        monkeypatch.setattr(za_module, "_write_zip", slow_write_zip)

        original_update = assembler._update_progress

        async def observing_update(db, session, phase, pct, **kwargs):
            await original_update(db, session, phase, pct, **kwargs)
            events.append((
                "update", time.monotonic(),
                (pct, kwargs.get("flush", True)),
                session.assembly_progress_pct,
            ))

        monkeypatch.setattr(assembler, "_update_progress", observing_update)

        zip_path = await assembler._assemble_images_only_zip(
            session_id, db, session,
            main_html="<html><body><p>Gallery</p></body></html>",
            image_resources=records,
        )

        assert zip_path is not None
        worker_done_t = next(e[1] for e in events if e[0] == "worker_done")
        updates = [e for e in events if e[0] == "update"]

        # Progress advanced mid-write through the existing field.
        assert any(
            e[1] < worker_done_t and 0 < e[2][0] < 100 for e in updates
        ), "gallery progress must advance while the worker thread writes"
        assert any(0 < e[3] < 100 for e in updates)

        # Exact batched cadence: plan checkpoints in order + final 100.
        expected = (
            [(pct, flush) for pct, flush in captured["plan"].checkpoints.values()]
            + [(100, True)]
        )
        assert [e[2] for e in updates] == expected
        assert db.flush_count == sum(1 for _pct, flush in expected if flush)

    @pytest.mark.asyncio
    async def test_images_only_worker_failure_marks_failed_and_removes_partial(
        self, assembler, storage_root, monkeypatch,
    ):
        """A worker exception in the gallery branch takes the existing
        error handling: session failed, partial archive removed."""
        session_id = "images-worker-failure"
        records = _make_image_resources(storage_root, session_id, count=3)
        session = _make_session(session_id)
        db = MockDB()

        loop_thread = threading.get_ident()

        def exploding_writer(plan, progress_cb):
            assert threading.get_ident() != loop_thread
            with open(plan.zip_path, "wb") as f:
                f.write(b"PK\x03\x04 partial gallery bytes")
            progress_cb(1)
            raise RuntimeError("simulated gallery write failure")

        monkeypatch.setattr(za_module, "_write_zip", exploding_writer)

        expected_path = _expected_zip_path(storage_root, session)
        zip_path = await assembler._assemble_images_only_zip(
            session_id, db, session,
            main_html="<html><body><p>Gallery</p></body></html>",
            image_resources=records,
        )

        assert zip_path is None
        assert session.status == SessionStatus.FAILED
        assert session.error_message == "Images-only ZIP assembly failed"
        assert session.assembly_phase is None
        assert session.assembly_progress_pct is None
        assert not os.path.exists(expected_path), (
            "partial gallery archive must be removed after a worker failure"
        )


# ---------------------------------------------------------------------------
# Follow-up: text-only multi-document ZIP branch off the event loop
# ---------------------------------------------------------------------------


class TestTextOnlyOffLoop:
    """The multi-document text ZIP branch uses the threaded writer (D6).

    It has NO step-wise progress — its previous inline loop only flushed
    100% after the archive was written — so the tests assert exactly that
    final boundary flush and nothing in between.
    """

    @pytest.mark.asyncio
    async def test_text_only_zip_writes_off_loop_final_progress_only(
        self, assembler, storage_root, monkeypatch,
    ):
        """The real writer runs off the event loop; the archive holds both
        text documents; the only progress update is the final 100."""
        session_id = "text-off-loop"
        os.makedirs(os.path.join(storage_root, session_id), exist_ok=True)
        session = _make_session(session_id)
        db = MockDB()

        loop_thread = threading.get_ident()
        writer_threads: set = set()
        real_writer = za_module._write_zip

        def thread_spy_writer(plan, progress_cb):
            writer_threads.add(threading.get_ident())
            return real_writer(plan, progress_cb)

        monkeypatch.setattr(za_module, "_write_zip", thread_spy_writer)

        progress_calls: list = []
        original_update = assembler._update_progress

        async def recording_update(db, session, phase, pct, **kwargs):
            progress_calls.append((pct, kwargs.get("flush", True)))
            await original_update(db, session, phase, pct, **kwargs)

        monkeypatch.setattr(assembler, "_update_progress", recording_update)

        zip_path = await assembler._assemble_text_only(
            session_id, db, session,
            content_md="# Main document",
            content_text="Extracted text body",
            page_md_list={},
            page_hash_to_filename={},
        )

        assert zip_path is not None
        assert zip_path.endswith(".zip")
        assert writer_threads.isdisjoint({loop_thread})
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            assert zf.read("content.md").decode("utf-8") == "# Main document"
            assert zf.read("content.txt").decode("utf-8") == "Extracted text body"
        assert "content.md" in names
        assert "content.txt" in names
        # No step-wise progress in this branch — only the final boundary.
        assert progress_calls == [(100, True)]

    @pytest.mark.asyncio
    async def test_text_only_worker_failure_marks_failed_and_removes_partial(
        self, assembler, storage_root, monkeypatch,
    ):
        """A worker exception in the text-only branch takes the existing
        error handling: session failed, partial archive removed."""
        session_id = "text-worker-failure"
        os.makedirs(os.path.join(storage_root, session_id), exist_ok=True)
        session = _make_session(session_id)
        db = MockDB()

        loop_thread = threading.get_ident()

        def exploding_writer(plan, progress_cb):
            assert threading.get_ident() != loop_thread
            with open(plan.zip_path, "wb") as f:
                f.write(b"PK\x03\x04 partial text zip bytes")
            raise RuntimeError("simulated text zip write failure")

        monkeypatch.setattr(za_module, "_write_zip", exploding_writer)

        expected_path = _expected_zip_path(storage_root, session)
        zip_path = await assembler._assemble_text_only(
            session_id, db, session,
            content_md="# Main document",
            content_text="Extracted text body",
            page_md_list={},
            page_hash_to_filename={},
        )

        assert zip_path is None
        assert session.status == SessionStatus.FAILED
        assert session.error_message == "Text-only ZIP assembly failed"
        assert session.assembly_phase is None
        assert session.assembly_progress_pct is None
        assert not os.path.exists(expected_path), (
            "partial text ZIP must be removed after a worker failure"
        )
