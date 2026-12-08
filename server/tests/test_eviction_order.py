"""Full aggressive-cleanup eviction order (server-public-launch-hardening 6.3).

``test_cleanup_fairness.py`` covers the fair pass-3 order in isolation
(over-quota READY first, then nearest expiry), the active-session-lifetime
rule and the .tmp spool sweep. This module adds what that file does not
have: the INTEGRATED eviction sequence across all four levels of
``_aggressive_cleanup`` —

  1. fully expired sessions (oldest expiry first),
  2. failed sessions (oldest first),
  3. READY sessions of over-quota clients (oldest first within the client),
  4. remaining READY sessions (nearest ``expires_at`` first) —

plus the "until usage falls below the threshold" early exit (when pass 1
alone relieves pressure, failed and READY sessions are untouched).

The heavy-within-quota-client scenario (server-resource-guards › Heavy
client within quota is not singled out) is already covered as the rewritten
``TestDiskGuard.test_aggressive_cleanup_spares_small_tenant`` regression
test (test_security_fixes.py) and by
``TestFairEvictionOrder.test_heavy_in_quota_client_not_singled_out``; it is
deliberately not duplicated here.

Fixtures/helpers are shared with test_cleanup_fairness (no duplication).
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.models.session import SessionStatus
from test_cleanup_fairness import (
    MB,
    _aggressive_svc,
    _client,
    _remaining,
    _seed_db,
    _session,
    _sid,
)


class TestFullEvictionOrder:
    """The complete four-level sweep of ``_aggressive_cleanup``."""

    @pytest.mark.asyncio
    async def test_full_four_level_eviction_sequence(
        self, sqlite_db, tmp_path, monkeypatch
    ):
        """One always-above-threshold run evicts everything in the spec
        order: fully expired (oldest expiry first) → failed (oldest
        created first) → over-quota clients' READY (oldest first within
        the client) → remaining READY (nearest expiry first).

        The sort keys are pinned by disagreeing orderings: e.g. the
        expired pair is ordered by expiry although ``expired_new`` is the
        OLDER session by ``created_at``, and the failed pair is ordered by
        ``created_at`` although ``failed_new`` expires first.
        """
        from app.config import settings

        monkeypatch.setattr(settings, "max_storage_per_client_mb", 100)
        _engine, factory = sqlite_db
        now = datetime.now(UTC)

        expired_old = _sid()   # level 1 — expires first (-2 d), created later
        expired_new = _sid()   # level 1 — FAILED but fully expired
        failed_old = _sid()    # level 2 — oldest created
        failed_new = _sid()    # level 2 — younger, expires FIRST
        over_old = _sid()      # level 3 — over-quota client, oldest
        over_new = _sid()      # level 3 — over-quota client, younger, expires FIRST
        ok_near = _sid()       # level 4 — nearest expiry
        ok_far = _sid()        # level 4

        await _seed_db(
            factory,
            _client("over"),
            _client("ok"),
            # Level 1: fully expired (any status) — ordered by expires_at.
            _session(expired_old, "ok", total_size=1 * MB,
                     created_at=now - timedelta(days=9),
                     expires_at=now - timedelta(days=2)),
            _session(expired_new, "ok", status=SessionStatus.FAILED,
                     total_size=1 * MB,
                     created_at=now - timedelta(days=10),
                     expires_at=now - timedelta(hours=1)),
            # Level 2: failed and NOT expired — ordered by created_at.
            _session(failed_old, "ok", status=SessionStatus.FAILED,
                     total_size=1 * MB,
                     created_at=now - timedelta(days=3),
                     expires_at=now + timedelta(days=9)),
            _session(failed_new, "ok", status=SessionStatus.FAILED,
                     total_size=1 * MB,
                     created_at=now - timedelta(days=1),
                     expires_at=now + timedelta(days=8)),
            # Level 3: client "over" holds 2 x 60 MB > 100 MB quota; its
            # READY sessions go oldest-first, both expiring later than
            # every level-4 session.
            _session(over_old, "over", total_size=60 * MB,
                     created_at=now - timedelta(days=5),
                     expires_at=now + timedelta(days=10)),
            _session(over_new, "over", total_size=60 * MB,
                     created_at=now - timedelta(days=4),
                     expires_at=now + timedelta(days=9)),
            # Level 4: remaining READY, nearest expiry first.
            _session(ok_near, "ok", total_size=10 * MB,
                     expires_at=now + timedelta(days=1)),
            _session(ok_far, "ok", total_size=10 * MB,
                     expires_at=now + timedelta(days=5)),
        )

        svc, evicted = _aggressive_svc(tmp_path, [90.0] * 50)
        async with factory() as db:
            removed = await svc._aggressive_cleanup(db)

        assert removed == 8
        assert evicted == [
            expired_old, expired_new,   # pass 1: oldest expiry first
            failed_old, failed_new,     # pass 2: oldest created first
            over_old, over_new,         # pass 3a: over-quota, oldest first
            ok_near, ok_far,            # pass 3b: nearest expiry first
        ]
        assert not await _remaining(factory)

    @pytest.mark.asyncio
    async def test_below_threshold_after_expired_pass_spares_failed_and_ready(
        self, sqlite_db, tmp_path
    ):
        """Aggressive cleanup evicts only UNTIL usage falls below the
        threshold: when pass 1 (fully expired) suffices, the failed and
        READY levels never run."""
        _engine, factory = sqlite_db
        now = datetime.now(UTC)
        expired_id = _sid()
        failed_id = _sid()
        ready_id = _sid()
        await _seed_db(
            factory,
            _client("c1"),
            _session(expired_id, "c1", total_size=10 * MB,
                     created_at=now - timedelta(days=10),
                     expires_at=now - timedelta(hours=1)),
            _session(failed_id, "c1", status=SessionStatus.FAILED,
                     total_size=10 * MB,
                     expires_at=now + timedelta(days=9)),
            _session(ready_id, "c1", total_size=10 * MB,
                     expires_at=now + timedelta(days=2)),
        )

        # First reading (taken after pass 1 finished) is still above the
        # 80% threshold; the next reading is below it.
        svc, evicted = _aggressive_svc(
            tmp_path, [90.0, 70.0] + [70.0] * 10
        )
        async with factory() as db:
            removed = await svc._aggressive_cleanup(db)

        assert removed == 1
        assert evicted == [expired_id]
        remaining = await _remaining(factory)
        assert remaining[failed_id] == SessionStatus.FAILED
        assert remaining[ready_id] == SessionStatus.READY
