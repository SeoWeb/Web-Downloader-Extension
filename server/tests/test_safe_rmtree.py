#!/usr/bin/env python3
"""Tests for safe_rmtree (server-public-launch-hardening 5.3) and the
closed pageType set (5.1/5.2, D11).

Covers:
* confined recursive deletion: normal targets removed, escaping targets
  and the storage root itself refused with an ERROR log entry,
* HtmlMergerService.get_or_create_job rejecting page types outside
  {"main", "linked"} (defence in depth),
* a smoke check that HtmlChunkRequest.pageType is a closed Literal set
  (the end-to-end 422 tests are owned by task 6.5).
"""

import logging
import os
import sys
import tempfile

import pytest

# Add parent directory to path so we can import app modules
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.path_safety import safe_rmtree


PATH_SAFETY_LOGGER = "app.services.path_safety"


@pytest.fixture
def storage_root():
    """A fresh temporary storage root."""
    return tempfile.mkdtemp(prefix="safe_rmtree_test_")


def _make_tree(root, rel):
    """Create <root>/<rel>/nested/file.txt and return the target dir."""
    target = os.path.join(root, rel)
    os.makedirs(os.path.join(target, "nested"), exist_ok=True)
    with open(os.path.join(target, "nested", "file.txt"), "w") as f:
        f.write("data")
    return target


# ---------------------------------------------------------------------------
# safe_rmtree: confined deletion works
# ---------------------------------------------------------------------------


def test_safe_rmtree_deletes_confined_target(storage_root):
    """A plain target inside the storage root is removed with its contents."""
    target = _make_tree(storage_root, os.path.join("sess-1", "chunks", "main"))

    result = safe_rmtree(storage_root, target)

    assert result is True
    assert not os.path.exists(target)


def test_safe_rmtree_normalizes_traversal_inside_root(storage_root):
    """A path with `..` segments that still resolves INSIDE the root is fine."""
    outside_target = _make_tree(storage_root, "sess-2")
    tricky = os.path.join(storage_root, "nope", "..", "sess-2")

    result = safe_rmtree(storage_root, tricky)

    assert result is True
    assert not os.path.exists(outside_target)


def test_safe_rmtree_missing_target_returns_false(storage_root):
    """A nonexistent target is a no-op reported as False, not a refusal."""
    missing = os.path.join(storage_root, "does-not-exist")

    result = safe_rmtree(storage_root, missing)

    assert result is False


def test_safe_rmtree_forwards_ignore_errors(storage_root, monkeypatch):
    """ignore_errors=False reaches shutil.rmtree (real OSError propagates)."""
    import app.services.path_safety as path_safety_module

    target = _make_tree(storage_root, "sess-err")

    def _boom(path, ignore_errors=False):
        if not ignore_errors:
            raise OSError("simulated removal failure")

    monkeypatch.setattr(path_safety_module.shutil, "rmtree", _boom)
    # Default: failure swallowed (historical ignore_errors=True sites).
    assert safe_rmtree(storage_root, target) is True
    # ignore_errors=False: OSError propagates (html_merger warning path).
    with pytest.raises(OSError):
        safe_rmtree(storage_root, target, ignore_errors=False)


# ---------------------------------------------------------------------------
# safe_rmtree: refusals
# ---------------------------------------------------------------------------


def test_safe_rmtree_refuses_target_outside_root(storage_root, caplog):
    """A target that resolves outside the storage root is NOT deleted."""
    victim = tempfile.mkdtemp(prefix="safe_rmtree_victim_")
    outside = os.path.join(victim, "precious")
    os.makedirs(outside)
    with open(os.path.join(outside, "keep.txt"), "w") as f:
        f.write("still here")

    with caplog.at_level(logging.ERROR, logger=PATH_SAFETY_LOGGER):
        result = safe_rmtree(storage_root, os.path.join(storage_root, "..", os.path.basename(victim), "precious"))

    assert result is None, "escaping target must be refused"
    assert os.path.exists(outside), "nothing outside the root may be deleted"
    assert os.path.exists(os.path.join(outside, "keep.txt"))
    assert any(
        record.levelno == logging.ERROR and "precious" in record.getMessage()
        for record in caplog.records
    ), "refusal must be logged at ERROR with the refused path"


def test_safe_rmtree_refuses_storage_root_itself(storage_root, caplog):
    """Deleting the storage root itself is refused with an ERROR log entry."""
    sentinel = os.path.join(storage_root, "sentinel.txt")
    with open(sentinel, "w") as f:
        f.write("root survives")

    with caplog.at_level(logging.ERROR, logger=PATH_SAFETY_LOGGER):
        result = safe_rmtree(storage_root, storage_root)

    assert result is None, "the storage root itself must be refused"
    assert os.path.exists(sentinel), "storage root must not be deleted"
    assert any(
        record.levelno == logging.ERROR
        and "storage root" in record.getMessage()
        for record in caplog.records
    ), "root refusal must be logged at ERROR"


def test_safe_rmtree_refuses_symlink_escape(storage_root, caplog):
    """A symlink inside the root pointing outside must not be followed."""
    if not hasattr(os, "symlink"):
        pytest.skip("os.symlink unavailable")
    victim = tempfile.mkdtemp(prefix="safe_rmtree_victim_")
    outside = os.path.join(victim, "outside-dir")
    os.makedirs(outside)
    link = os.path.join(storage_root, "sess-3")
    os.symlink(outside, link)

    with caplog.at_level(logging.ERROR, logger=PATH_SAFETY_LOGGER):
        result = safe_rmtree(storage_root, link)

    assert result is None, "symlink escaping the root must be refused"
    assert os.path.exists(outside), "symlink target must survive"


def test_safe_rmtree_refuses_empty_and_nul_targets(storage_root, caplog):
    """Empty and NUL-containing targets are refused, nothing deleted."""
    with caplog.at_level(logging.ERROR, logger=PATH_SAFETY_LOGGER):
        assert safe_rmtree(storage_root, "") is None
        assert safe_rmtree(storage_root, "x\x00y") is None
    assert any(record.levelno == logging.ERROR for record in caplog.records)


# ---------------------------------------------------------------------------
# get_or_create_job: closed page-type set (5.2, D11)
# ---------------------------------------------------------------------------


def test_get_or_create_job_rejects_invalid_page_type():
    """A page type outside {"main","linked"} raises and creates no job."""
    from app.services.html_merger import HtmlMergerService

    service = HtmlMergerService(storage_root=tempfile.mkdtemp(prefix="merger_pt_test_"))

    with pytest.raises(ValueError) as excinfo:
        service.get_or_create_job(
            "traversal-session", "main", page_type="../../other-session/chunks/main"
        )

    assert "page type" in str(excinfo.value).lower()
    assert service._jobs == {}, "no job may be created for an invalid type"


def test_get_or_create_job_accepts_closed_set():
    """'main' and 'linked' are the accepted page types."""
    from app.services.html_merger import HtmlMergerService

    service = HtmlMergerService(storage_root=tempfile.mkdtemp(prefix="merger_pt_test_"))

    main_job = service.get_or_create_job("pt-session", "main", page_type="main")
    linked_job = service.get_or_create_job("pt-session", "abc123", page_type="linked")

    assert main_job.page_type == "main"
    assert linked_job.page_type == "linked"
    assert os.path.join("chunks", "linked") in linked_job.chunk_dir


# ---------------------------------------------------------------------------
# HtmlChunkRequest: closed Literal pageType (5.1 smoke; 422 e2e is task 6.5)
# ---------------------------------------------------------------------------


def test_html_chunk_request_page_type_literal():
    """pageType is a closed Literal with default 'main'; junk is rejected."""
    from pydantic import ValidationError

    from app.api.routes.html import HtmlChunkRequest

    assert HtmlChunkRequest(html="<p>x</p>", scrollIndex=0).pageType == "main"
    assert (
        HtmlChunkRequest(html="<p>x</p>", scrollIndex=0, pageType="main").pageType
        == "main"
    )
    assert (
        HtmlChunkRequest(html="<p>x</p>", scrollIndex=0, pageType="linked").pageType
        == "linked"
    )

    with pytest.raises(ValidationError):
        HtmlChunkRequest(
            html="<p>x</p>", scrollIndex=0, pageType="../../other-session/chunks/main"
        )
    with pytest.raises(ValidationError):
        HtmlChunkRequest(html="<p>x</p>", scrollIndex=0, pageType="MAIN")
