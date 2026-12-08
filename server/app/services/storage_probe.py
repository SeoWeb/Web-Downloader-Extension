"""Storage write-probe helpers (startup-resilience D1/D2).

The monolith runs as uid 10001 in the rootless image while the host
directories it mounts may be owned by the operator user. Both the startup
preflight (``app.main.lifespan``) and ``/health`` use the same primitive
here: create, write, fsync and unlink a probe file in ``storage_root``,
so a misconfigured bind mount fails at boot (or degrades health) with an
actionable message instead of failing on the first user request.
"""

from __future__ import annotations

import logging
import os
import stat
import time

logger = logging.getLogger(__name__)

# The probe result is cached so /health stays cheap: at most one real
# probe per 30 s (startup-resilience "Probe is cached").
PROBE_CACHE_TTL_SECONDS = 30.0

# (time.monotonic() of the last real probe, whether it passed)
_probe_cache: tuple[float, bool] | None = None


def _describe_directory(path: str) -> str:
    """Owner/mode of ``path`` for the error message, with a fallback."""
    try:
        st = os.stat(path)
    except OSError:
        return "of undeterminable owner/mode (stat failed)"
    return (
        f"owned by uid {st.st_uid} (gid {st.st_gid}), "
        f"mode {oct(stat.S_IMODE(st.st_mode))}"
    )


def probe_storage_writable(directory: str) -> None:
    """Verify ``directory`` is writable by the effective user.

    Creates, writes, fsyncs and unlinks ``.write-probe-<pid>``. Returns
    quietly when the directory is writable; on ``OSError`` raises
    ``RuntimeError`` naming the path, the effective uid/gid, the
    directory owner/mode and the remedy, so startup aborts with an
    actionable message (startup-resilience "Storage writability
    preflight").
    """
    probe_path = os.path.join(directory, f".write-probe-{os.getpid()}")
    try:
        fd = os.open(probe_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, b"ok")
            os.fsync(fd)
        finally:
            os.close(fd)
        os.unlink(probe_path)
    except OSError as exc:
        raise RuntimeError(
            f"Storage root {directory} is not writable by uid "
            f"{os.geteuid()} (gid {os.getegid()}): {exc}. The directory is "
            f"{_describe_directory(directory)}. Fix the host ownership, "
            "e.g. chown -R 10001:10001 server/storage — see the monolith "
            "release checklist in the deploy-pipeline-hardening change."
        ) from exc


def probe_storage_writable_cached(directory: str) -> bool:
    """Rate-limited probe: at most one real probe per 30 s (result cached)."""
    global _probe_cache
    now = time.monotonic()
    if _probe_cache is not None and now - _probe_cache[0] < PROBE_CACHE_TTL_SECONDS:
        return _probe_cache[1]
    try:
        probe_storage_writable(directory)
        writable = True
    except (OSError, RuntimeError) as exc:
        writable = False
        # The cause is for the logs only — the public health response
        # reports "degraded" without details.
        logger.warning("Storage write probe failed: %s", exc)
    _probe_cache = (now, writable)
    return writable


def reset_probe_cache() -> None:
    """Forget the cached probe result (used by the test suite)."""
    global _probe_cache
    _probe_cache = None
