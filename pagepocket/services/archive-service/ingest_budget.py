"""Process-wide ingest memory budget (fix-quota-meter-drift D8).

A condition-variable semaphore over BYTES. Every ``IngestPage`` acquires
``min(total_size, budget)`` BEFORE its quota reserve and releases it in a
``finally``, so the *processing* amplification of concurrent large ingests —
lxml trees, rewritten HTML copies, uploader buffers — is bounded by the
budget instead of scaling with the thread-pool size. A single ingest larger
than the budget still runs (it acquires the whole budget) — alone.

The wait is capped by ``INGEST_ADMISSION_WAIT_SECONDS`` and the RPC's
remaining deadline (the caller passes the smaller of the two); on timeout
the caller returns retryable gRPC ``UNAVAILABLE``. No reservation is held
while waiting: the acquire happens BEFORE ``reserve_quota``, so quota
counters are untouched by an admission timeout.

Settings (env-configurable, read once at import — the compose stack sets
them before the process starts):
- ``INGEST_MEMORY_BUDGET_BYTES`` — default 384 MiB (402653184).
- ``INGEST_ADMISSION_WAIT_SECONDS`` — default 300 (within the 600 s client
  deadline the server-app push uses).

Deliberately NOT sized via ``request.ByteSize()``: on a ~150 MB upb message
that call does a serialization-like pass and transiently allocates ~300 MB
(3.1 benchmark measurement) — the caller computes the size from the payload
fields it already holds.
"""

import os
import threading
import time
from typing import NamedTuple

_DEFAULT_BUDGET_BYTES = 384 * 1024 * 1024  # 402653184
_DEFAULT_WAIT_SECONDS = 300.0

# fix-quota-meter-drift D8: admission waits longer than this are logged by
# the caller (which has the user/page context) so serialised large ingests
# are visible in the structured logs.
WAIT_LOG_THRESHOLD_SECONDS = 1.0

INGEST_MEMORY_BUDGET_BYTES = int(
    os.environ.get("INGEST_MEMORY_BUDGET_BYTES", str(_DEFAULT_BUDGET_BYTES))
)
INGEST_ADMISSION_WAIT_SECONDS = float(
    os.environ.get("INGEST_ADMISSION_WAIT_SECONDS", str(_DEFAULT_WAIT_SECONDS))
)


class AdmissionTimeout(TimeoutError):
    """The ingest budget did not free up within the (deadline-capped) wait.

    Raised with the counters untouched and nothing held: the caller answers
    gRPC UNAVAILABLE (retryable — server-app retries the push) and releases
    nothing, because ``acquire`` granted nothing.
    """

    def __init__(self, waited_seconds: float, wait_seconds: float):
        self.waited_seconds = waited_seconds
        self.wait_seconds = wait_seconds
        super().__init__(
            f"ingest memory budget busy: not admitted within "
            f"{max(0.0, wait_seconds):.0f}s (waited {waited_seconds:.1f}s)"
        )


class Admission(NamedTuple):
    """What ``acquire`` granted and how long the caller had to wait."""

    granted_bytes: int
    waited_seconds: float


class IngestBudget:
    """A condition-variable semaphore over BYTES, process-wide (D8).

    ``acquire(size)`` blocks while the bytes held by concurrent ingests plus
    ``min(size, budget)`` would exceed the budget; a release notifies every
    waiter (they wait for different amounts). The granted amount is
    ``min(size, budget)``, so one oversized ingest can never deadlock against
    itself — it simply occupies the whole budget while it runs.
    """

    def __init__(self, budget_bytes: int | None = None, wait_seconds: float | None = None):
        self._budget = max(0, int(
            INGEST_MEMORY_BUDGET_BYTES if budget_bytes is None else budget_bytes
        ))
        self.wait_seconds = float(
            INGEST_ADMISSION_WAIT_SECONDS if wait_seconds is None else wait_seconds
        )
        self._cond = threading.Condition()
        self._held = 0

    @property
    def budget_bytes(self) -> int:
        """The configured budget (what a single ingest can occupy at most)."""
        return self._budget

    @property
    def held_bytes(self) -> int:
        """Bytes currently granted to running ingests."""
        with self._cond:
            return self._held

    def acquire(self, size: int, wait_seconds: float | None = None) -> Admission:
        """Acquire ``min(size, budget)`` bytes, waiting up to ``wait_seconds``.

        ``wait_seconds`` defaults to the configured
        ``INGEST_ADMISSION_WAIT_SECONDS``; the caller caps it by the RPC's
        remaining deadline (``context.time_remaining()``) and passes the
        smaller of the two. Returns an ``Admission`` whose ``granted_bytes``
        MUST be handed back to ``release`` (from a finally) — the granted
        amount is ``min(size, budget)``, not necessarily ``size``.

        Raises ``AdmissionTimeout`` when the budget does not free up in time;
        nothing is held and no state changes when it does.
        """
        want = min(max(0, int(size)), self._budget)
        effective_wait = (
            self.wait_seconds if wait_seconds is None else max(0.0, float(wait_seconds))
        )
        started = time.monotonic()
        deadline = started + effective_wait
        with self._cond:
            while self._held + want > self._budget:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AdmissionTimeout(
                        time.monotonic() - started, effective_wait
                    )
                # Spurious wakeups and notify_all storms are fine: the loop
                # condition re-checks the accounting on every wakeup.
                self._cond.wait(remaining)
            self._held += want
        return Admission(
            granted_bytes=want,
            waited_seconds=time.monotonic() - started,
        )

    def release(self, granted_bytes: int) -> None:
        """Hand back exactly the amount ``acquire`` granted and wake waiters."""
        with self._cond:
            self._held = max(0, self._held - max(0, int(granted_bytes)))
            self._cond.notify_all()


# Process-wide singleton (D8): every ArchiveServicer instance in this process
# shares one budget, instantiated at import. Tests replace it per-servicer by
# assigning ``svc.ingest_budget``.
INGEST_BUDGET = IngestBudget()
