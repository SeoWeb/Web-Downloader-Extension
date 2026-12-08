"""Path-safety helpers for client-supplied relative paths.

Client-controlled strings (filename-map values, resource ``path`` form
fields, HTML ``src``/``href`` references) end up as ZIP entry names and as
lookups under the session storage directory. Three layers are provided:

* ``is_safe_relative_path`` — strict validator for values accepted at the
  API boundary (filename-map values): rejects absolute paths, ``..``
  components, backslashes, NUL/control characters and drive letters.
* ``normalize_relative_path`` — normalizer for ZIP entry names / stored
  local paths: backslashes become ``/``, the result is POSIX-normalized and
  returned only when it is relative and free of ``..`` components.
* ``confine_path`` — filesystem confinement for every read site: resolves
  symlinks with ``realpath`` and returns the path only if it stays inside
  the given base directory.
* ``safe_rmtree`` — confined recursive deletion for every ``shutil.rmtree``
  site: refuses (logging at ERROR) targets that resolve outside the
  storage root or to the storage root itself.
"""

from __future__ import annotations

import logging
import os
import posixpath
import re
import shutil

# "C:", "c:foo", "\\?\C:" … — anything that a Windows extractor would treat
# as drive-qualified.
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

logger = logging.getLogger(__name__)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def is_safe_relative_path(value: str) -> bool:
    """Return True when ``value`` is a plain relative POSIX path.

    Rejects: empty strings, NUL/control characters, backslashes, absolute
    paths (``/x``), drive-qualified paths (``C:x``), and any ``..``
    component. ``./`` prefixes and ``.`` components are tolerated (they
    cannot escape).
    """
    if not isinstance(value, str) or not value or not value.strip():
        return False
    if "\x00" in value or _has_control_chars(value):
        return False
    if "\\" in value:
        return False
    if value.startswith("/") or _DRIVE_RE.match(value):
        return False
    return not any(part == ".." for part in value.split("/"))


def normalize_relative_path(path: str) -> str | None:
    """Normalize a client path into a safe relative POSIX path, or None.

    Backslashes are converted to ``/`` BEFORE normalization (so
    ``..\\..\\x`` is seen as traversal), leading ``/`` and ``./`` are
    stripped, and the result must contain no ``..`` component, no drive
    letter and no NUL/control character.
    """
    if not isinstance(path, str) or not path.strip():
        return None
    if "\x00" in path or _has_control_chars(path):
        return None
    candidate = path.replace("\\", "/")
    if _DRIVE_RE.match(candidate):
        return None
    candidate = posixpath.normpath(candidate)
    candidate = candidate.lstrip("/")
    while candidate.startswith("./"):
        candidate = candidate[2:]
    if candidate in ("", "."):
        return None
    parts = [p for p in candidate.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def confine_path(base_dir: str, candidate: str) -> str | None:
    """Return ``realpath(candidate)`` if it lies inside ``base_dir``, else None.

    Both sides are resolved with ``os.path.realpath`` so symlinks and
    ``..`` segments cannot escape the base directory.
    """
    if not candidate or "\x00" in candidate:
        return None
    try:
        base_real = os.path.realpath(base_dir)
        cand_real = os.path.realpath(candidate)
    except (OSError, ValueError):
        return None
    if cand_real == base_real:
        return None
    if not cand_real.startswith(base_real.rstrip(os.sep) + os.sep):
        return None
    return cand_real


def safe_rmtree(storage_root: str, target: str, ignore_errors: bool = True) -> bool | None:
    """Recursively delete ``target`` only when confined inside ``storage_root``.

    The target is resolved through :func:`confine_path`, so symlinks and
    ``..`` segments cannot escape.  A target that resolves OUTSIDE
    ``storage_root`` or TO ``storage_root`` itself is NEVER deleted
    (server-html-merge › Confined recursive deletion): the refusal is
    logged at ERROR level with the refused path and nothing is removed.
    ``ignore_errors`` is forwarded to :func:`shutil.rmtree` (default
    ``True`` matches the historical call sites).

    Returns:
        True when the directory tree was removed, False when ``target``
        does not exist (nothing to delete), None when the deletion was
        refused.
    """
    if not target or "\x00" in target:
        logger.error(
            "safe_rmtree: refusing empty or NUL-containing target under %s",
            storage_root,
        )
        return None

    root_real = os.path.realpath(storage_root)
    target_real = os.path.realpath(target)
    if target_real == root_real:
        logger.error(
            "safe_rmtree: refusing to delete the storage root itself: %s",
            target_real,
        )
        return None

    confined = confine_path(storage_root, target)
    if confined is None:
        logger.error(
            "safe_rmtree: refusing target outside storage root %s: %s",
            root_real,
            target_real,
        )
        return None

    if not os.path.exists(confined):
        return False

    shutil.rmtree(confined, ignore_errors=ignore_errors)
    return True


def sanitize_archive_path(path: str) -> str | None:
    """Sanitize a client path for use as a ZIP entry / stored local path.

    Backslashes are converted to ``/`` BEFORE normalization — on POSIX
    ``os.path.normpath`` treats ``\\`` as an ordinary character, so
    ``..\\..\\evil`` used to survive as one "safe" component and become
    a traversal entry for Windows extractors. Drive qualifiers are dropped,
    NUL/control characters are rejected, leading ``/`` and ``./``/``../``
    runs are stripped (legacy salvage), and any ``..`` component remaining
    after normalization falls back to the basename. Returns None when
    nothing safe remains.
    """
    if not isinstance(path, str) or not path.strip():
        return None
    if "\x00" in path or _has_control_chars(path):
        return None

    candidate = path.replace("\\", "/")
    candidate = _DRIVE_RE.sub("", candidate)

    normalized = posixpath.normpath(candidate).lstrip("/.")

    safe = normalize_relative_path(normalized)
    if safe is not None:
        return safe

    name = posixpath.basename(normalized)
    if name and name not in (".", ".."):
        return normalize_relative_path(name)
    return None
