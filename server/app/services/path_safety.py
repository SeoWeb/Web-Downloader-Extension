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
"""

from __future__ import annotations

import os
import posixpath
import re

# "C:", "c:foo", "\\?\C:" … — anything that a Windows extractor would treat
# as drive-qualified.
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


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
