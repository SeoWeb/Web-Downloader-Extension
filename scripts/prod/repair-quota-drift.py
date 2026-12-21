#!/usr/bin/env python3
"""One-off quota meter drift repair (fix-quota-meter-drift, design D10).

Recalibrates ``user_quotas`` counters against the stored data plus the
reservation ledger, after the D1–D3 fixes stopped the leaks from growing.
Run it INSIDE the archive-service container (its DB_URL, its alembic-capable
archive user):

    cd pagepocket
    docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T \\
        archive-service python - < ../scripts/prod/repair-quota-drift.py

Add ``--apply …`` to the same command line for the guarded repair (see
scripts/prod/README.md §8b for the full runbook).

What it computes, per user (the current window is relative to each user's
own ``quota_reset_at``):

    expected_bytes = SUM(pages.size_bytes)
                   + SUM(quota_reservations.bytes)          # ALL pending rows
    expected_pages = COUNT(pages archived_at >= quota_reset_at - 30 days)
                   + COUNT(reservations created_at >= quota_reset_at - 30 days
                           AND quota_window_reset_at = quota_reset_at)

- ``total_bytes`` is not windowed (D5), so every pending reservation counts
  toward the byte expectation — an in-flight ingest is NOT drift.
- ``pages_this_month`` IS windowed: a reservation from a rolled-over window
  (``quota_window_reset_at`` differs) no longer backs a pages credit, and its
  release would not decrement the counter either (D5).
- Pages DELETED earlier in the current window are not counted — the recount
  errs in the user's favour. The report says so too.

Behaviour:

- **Dry run (default, and with explicit ``--dry-run``):** prints every user
  whose counters differ from the expected values (8-char user-id prefix,
  meter vs expected and the delta for BOTH counters) plus totals. NO writes.
- **``--apply``:** requires a fresh backup first (``--backup-file`` must
  exist and be younger than 1 hour) and writes a JSON snapshot of EVERY
  ``user_quotas`` row it is about to change (all columns) to ``--snapshot``
  (stdout when omitted) BEFORE the first UPDATE. Each user is then repaired
  in its OWN transaction: lock the quota row ``FOR UPDATE``, recompute the
  expected values under the lock, set both counters. Only LOWERS counters by
  default — under-counted rows are reported and left unchanged unless
  ``--allow-increase``. Idempotent: a second run with no ingest activity
  reports zero drifting users and writes nothing.
- **Backup gate override:** ``--skip-backup-check`` alone is rejected; it
  needs the second explicit confirmation flag ``--yes`` (no interactive
  prompt on purpose — the documented invocation pipes this script into
  python's stdin, so there is no TTY to prompt on).
- **Ledger gate:** the script REFUSES to run (exit 2) when the
  ``quota_reservations`` table does not exist — the reservation ledger (D3)
  and the D1/D2 fixes must be deployed first, otherwise leaks resume and
  in-flight reservations are invisible to the formula.

Exit codes: 0 ok (report/no-op included); 2 precondition or usage failure
(ledger missing, backup gate, bad arguments); 1 unexpected runtime failure.

``--db-url`` overrides the environment ``DB_URL`` (testability; production
uses the container's env). Import strategy: inside the archive-service
container the WORKDIR /app holds the service modules (``import models`` via
cwd); from a repo checkout the script adds
``<repo>/pagepocket/services/archive-service`` to ``sys.path`` — either way
the same ``models``/``db`` modules the service itself uses are imported, and
a ``models`` already registered in ``sys.modules`` (the per-service aliasing
contract used by the test suites) is reused rather than re-imported.
"""

import argparse
import importlib
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

WINDOW_DAYS = 30
BACKUP_MAX_AGE_SECONDS = 3600
USER_PREFIX_CHARS = 8

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_PRECONDITION = 2

# ---------------------------------------------------------------------------
# Import path strategy (see module docstring): make the archive-service
# models importable whether this runs as `python - <script>` inside the
# container (WORKDIR /app) or is imported from a repo checkout / the tests.
# ---------------------------------------------------------------------------


def _archive_service_dirs() -> list[str]:
    """Candidate dirs holding the archive-service ``models.py``, in order.

    - file execution from a repo checkout: relative to this script's dir
      (``scripts/prod/`` → ``pagepocket/services/archive-service``);
    - stdin execution (``python - < script`` — ``__file__`` is '<stdin>'
      then, so the script-dir branch degrades to the cwd): the runbook runs
      it from ``pagepocket/`` (the compose files live there) and the design
      D10 snippet equivalently from the repo root — both covered below;
    - inside the archive-service container: the WORKDIR itself (/app), which
      IS the cwd the compose exec runs in.
    """
    script_dir = os.path.dirname(os.path.abspath(__file__))
    cwd = os.getcwd()
    candidates = [
        os.path.normpath(
            os.path.join(script_dir, "..", "..", "pagepocket", "services", "archive-service")
        ),
        os.path.join(cwd, "pagepocket", "services", "archive-service"),
        os.path.join(cwd, "services", "archive-service"),
        cwd,
    ]
    seen: set[str] = set()
    return [c for c in candidates if not (c in seen or seen.add(c))]


def _import_models():
    """Import the archive-service ``models`` (Page/UserQuota/QuotaReservation).

    Reuses an already-registered ``models`` module when it is this service's
    (has QuotaReservation) — the test suites alias per-service modules under
    sys.modules and re-importing would clash on SQLAlchemy metadata.
    """
    existing = sys.modules.get("models")
    if existing is not None and hasattr(existing, "QuotaReservation"):
        return existing
    for candidate in _archive_service_dirs():
        if not os.path.isfile(os.path.join(candidate, "models.py")):
            continue
        if candidate not in sys.path:
            sys.path.insert(0, candidate)
        module = sys.modules.get("models")
        try:
            if module is None or not hasattr(module, "QuotaReservation"):
                module = importlib.import_module("models")
            if hasattr(module, "QuotaReservation"):
                return module
        except Exception:  # noqa: BLE001 — a broken candidate must not abort the probe
            sys.modules.pop("models", None)
            continue
    raise ImportError(
        "cannot import the archive-service models — run this script inside the "
        "archive-service container or from a repository checkout"
    )


models = _import_models()
UserQuota = models.UserQuota  # the one ORM entity the script reads/repairs

# Imports after the sys.path setup are deliberate (the models import above
# must come first); E402 is not enabled in this repo's ruff config.
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

# Per-user usage + expected values. One statement per user with scalar
# subqueries: portable across MySQL (prod) and SQLite (tests), no GROUP BY,
# and it maps 1:1 onto the locked recompute in --apply.
_USAGE_SQL = text(
    """
    SELECT
        (SELECT COALESCE(SUM(p.size_bytes), 0) FROM pages p
          WHERE p.user_id = :user_id)                            AS stored_bytes,
        (SELECT COUNT(*) FROM pages p
          WHERE p.user_id = :user_id
            AND p.archived_at >= :window_start)                  AS window_pages,
        (SELECT COALESCE(SUM(p.size_bytes), 0) FROM pages p
          WHERE p.user_id = :user_id
            AND p.archived_at >= :window_start)                  AS window_bytes,
        (SELECT COALESCE(SUM(r.bytes), 0) FROM quota_reservations r
          WHERE r.user_id = :user_id)                            AS reserved_bytes,
        (SELECT COUNT(*) FROM quota_reservations r
          WHERE r.user_id = :user_id)                            AS reserved_rows,
        (SELECT COUNT(*) FROM quota_reservations r
          WHERE r.user_id = :user_id
            AND r.created_at >= :window_start
            AND r.quota_window_reset_at = :reset_at)             AS reserved_pages
    """
)


# ---------------------------------------------------------------------------
# Pure logic (unit-tested without a database)
# ---------------------------------------------------------------------------


def window_start(quota_reset_at: datetime) -> datetime:
    """The current quota window opens ``quota_reset_at - 30 days`` (D10)."""
    return quota_reset_at - timedelta(days=WINDOW_DAYS)


def expected_totals(usage: dict[str, int]) -> dict[str, int]:
    """D10 formula: stored bytes/pages in window + pending reservations."""
    return {
        "expected_bytes": int(usage["stored_bytes"]) + int(usage["reserved_bytes"]),
        "expected_pages": int(usage["window_pages"]) + int(usage["reserved_pages"]),
    }


def detect_drift(
    meter_bytes: int, meter_pages: int, expected_bytes: int, expected_pages: int
) -> dict[str, int] | None:
    """Per-counter deltas (meter - expected); None when nothing drifts.

    A positive delta is a leak (meter ahead of the truth); a negative delta
    is an under-count (meter below the truth).
    """
    delta_bytes = int(meter_bytes) - int(expected_bytes)
    delta_pages = int(meter_pages) - int(expected_pages)
    if delta_bytes == 0 and delta_pages == 0:
        return None
    return {
        "delta_bytes": delta_bytes,
        "delta_pages": delta_pages,
        "bytes_leak": delta_bytes > 0,
        "pages_leak": delta_pages > 0,
        "under_counted": delta_bytes < 0 or delta_pages < 0,
    }


def decide_actions(delta_bytes: int, delta_pages: int, allow_increase: bool) -> dict[str, str]:
    """Per-counter repair action: lower (default), raise (--allow-increase), keep.

    Only LOWERS counters by default (D10): a meter below the expected value
    is reported but left unchanged unless the operator passes
    ``--allow-increase``.
    """
    def _action(delta: int) -> str:
        if delta > 0:
            return "lower"
        if delta < 0:
            return "raise" if allow_increase else "keep"
        return "keep"

    return {"bytes": _action(delta_bytes), "pages": _action(delta_pages)}


def redact_db_url(url: str) -> str:
    """Mask the password component of a DB URL for operator-facing output."""
    return re.sub(r"(://[^:/@\s]+:)[^@\s]+(@)", r"\1***\2", url)


def backup_is_fresh(path: str, *, now: datetime | None = None) -> bool:
    """``--backup-file`` must exist and be modified within the last hour.

    ``st_mtime`` is compared against the matching LOCAL wall clock (both
    naive): comparing local mtime against UTC would shift the window by the
    host's UTC offset and could accept a hours-old dump as fresh.
    """
    moment = now or datetime.now()  # local wall clock — matches st_mtime's basis
    if moment.tzinfo is not None:
        moment = moment.astimezone().replace(tzinfo=None)
    try:
        mtime = datetime.fromtimestamp(os.stat(path).st_mtime)
    except OSError:
        return False
    return (moment - mtime) <= timedelta(seconds=BACKUP_MAX_AGE_SECONDS)


def _iso(value: Any) -> str | None:
    """Naive-UTC datetime (or ISO string from a raw driver) → ISO + Z."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC).replace(tzinfo=None)
        return value.isoformat() + "Z"
    return str(value)


def build_snapshot_doc(rows: list[dict[str, Any]], generated_at: datetime) -> dict[str, Any]:
    """JSON snapshot payload: EVERY column of every ``user_quotas`` row the
    apply is about to change — the rollback source of truth (D10 step 1)."""
    return {
        "tool": "scripts/prod/repair-quota-drift.py",
        "change": "fix-quota-meter-drift (D10)",
        "generated_at": _iso(generated_at),
        "note": "Pre-repair snapshot of user_quotas rows (all columns) taken "
        "before the first UPDATE. Restore counters from here to roll back.",
        "rows": [
            {**row, "quota_reset_at": _iso(row.get("quota_reset_at"))} for row in rows
        ],
    }


def _fmt_bytes(n: int) -> str:
    n = int(n)
    sign = "-" if n < 0 else ""
    n = abs(n)
    for unit, div in (("TB", 1024**4), ("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if n >= div:
            return f"{sign}{n / div:.1f} {unit}"
    return f"{sign}{n} B"


def _user_prefix(user_id: str) -> str:
    return str(user_id)[:USER_PREFIX_CHARS]


# ---------------------------------------------------------------------------
# Database access (shared by dry run and the locked apply recompute)
# ---------------------------------------------------------------------------


def ledger_table_exists(engine) -> bool:
    from sqlalchemy import inspect

    return inspect(engine).has_table("quota_reservations")


def collect_user_usage(conn, user_id: str, quota_reset_at: datetime) -> dict[str, int]:
    """Stored bytes/pages and pending reservations for ONE user (read-only).

    ``conn`` may be a Connection (dry run) or a Session inside the locked
    apply transaction (the recompute-under-the-lock step uses the exact same
    statement).
    """
    start = window_start(quota_reset_at)
    row = conn.execute(
        _USAGE_SQL,
        {"user_id": user_id, "window_start": start, "reset_at": quota_reset_at},
    ).mappings().one()
    return {key: int(row[key] or 0) for key in row}


def load_quota_rows(conn) -> list[dict[str, Any]]:
    """Every user_quotas row as plain mappings (Core execution — works for
    both the dry-run planning pass and the apply snapshot pass)."""
    rows = conn.execute(select(UserQuota).order_by(UserQuota.user_id)).mappings().all()
    return [dict(r) for r in rows]


def count_orphan_data(conn) -> int:
    """Users with stored pages but NO user_quotas row — the meter cannot be
    repaired for them here (created before quotas existed); reported only."""
    sql = text(
        "SELECT COUNT(DISTINCT p.user_id) AS n FROM pages p WHERE p.user_id NOT IN "
        "(SELECT q.user_id FROM user_quotas q)"
    )
    return int(conn.execute(sql).scalar_one() or 0)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _report_line(user: dict[str, Any]) -> str:
    d = user["drift"]
    under = " (under-counted)" if d["under_counted"] else ""
    return (
        f"{_user_prefix(user['user_id']):<8} "
        f"{_fmt_bytes(user['meter_bytes']):>12} {_fmt_bytes(user['expected_bytes']):>16} "
        f"{_fmt_bytes(d['delta_bytes']):>11} "
        f"{user['meter_pages']:>13} {user['expected_pages']:>15} "
        f"{d['delta_pages']:>9}{under}"
    )


def format_dry_run_report(
    users: list[dict[str, Any]], checked: int, orphan_users: int, db_label: str
) -> str:
    """The dry-run table: ONLY drifting users, plus drift totals (D10)."""
    lines = [
        "== repair-quota-drift (fix-quota-meter-drift D10) — DRY RUN (no writes) ==",
        f"db: {db_label}",
        "",
        "expected_bytes  = SUM(pages.size_bytes) + SUM(quota_reservations.bytes)",
        "expected_pages  = pages archived in the current window (quota_reset_at - 30 days)",
        "                  + pending reservations in that window",
        "note: pages DELETED earlier in the current window are not counted — the",
        "      recount errs in the user's favour.",
        "note: pending quota_reservations rows (in-flight ingests) are part of the",
        "      expected values, not drift.",
        "",
        (
            f"{'user':<8} {'meter bytes':>12} {'expected bytes':>16} {'Δ bytes':>11} "
            f"{'meter pages':>13} {'expected pages':>15} {'Δ pages':>9}"
        ),
    ]
    if users:
        for user in users:
            lines.append(_report_line(user))
    else:
        lines.append("(no drifting users — every meter matches the expected values)")

    leak_bytes = sum(u["drift"]["delta_bytes"] for u in users if u["drift"]["bytes_leak"])
    leak_pages = sum(u["drift"]["delta_pages"] for u in users if u["drift"]["pages_leak"])
    under_bytes = sum(-u["drift"]["delta_bytes"] for u in users if u["drift"]["delta_bytes"] < 0)
    under_pages = sum(-u["drift"]["delta_pages"] for u in users if u["drift"]["delta_pages"] < 0)
    pending_rows = sum(u["usage"]["reserved_rows"] for u in users)
    orphan_note = (
        f", {orphan_users} user(s) with stored pages but no quota row" if orphan_users else ""
    )
    lines += [
        "",
        (
            f"drift totals: {_fmt_bytes(leak_bytes)} over-metered, {leak_pages} pages "
            f"over-counted across {len(users)} user(s)"
        ),
        (
            f"              {_fmt_bytes(under_bytes)} under-metered, {under_pages} pages "
            f"under-counted (not raised without --allow-increase)"
        ),
        f"              {pending_rows} pending reservation row(s) included as in-flight",
        f"summary: {checked} user_quotas row(s) checked, {len(users)} with drift{orphan_note}",
        "no changes written (dry run)",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="repair-quota-drift.py",
        description="One-off quota meter drift repair (fix-quota-meter-drift D10). "
        "Dry run by default; --apply repairs counters per user under lock.",
    )
    parser.add_argument(
        "--db-url",
        default=None,
        help="SQLAlchemy URL override (default: the DB_URL environment variable)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report only, write nothing (the default; mutually exclusive with --apply)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="repair drifting counters (requires a fresh --backup-file, or "
        "--skip-backup-check with --yes)",
    )
    parser.add_argument(
        "--backup-file",
        default=None,
        metavar="PATH",
        help="mysqldump from backup-mysql.sh taken within the last hour "
        "(required by --apply)",
    )
    parser.add_argument(
        "--snapshot",
        default=None,
        metavar="PATH",
        help="where to write the pre-repair JSON snapshot of every changed "
        "user_quotas row (default: stdout)",
    )
    parser.add_argument(
        "--skip-backup-check",
        action="store_true",
        help="operator override: skip the fresh-backup requirement — needs the "
        "second explicit confirmation flag --yes",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="explicit confirmation required by --skip-backup-check",
    )
    parser.add_argument(
        "--allow-increase",
        action="store_true",
        help="also RAISE under-counted counters (default: report them, leave unchanged)",
    )
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run are mutually exclusive")
    if args.skip_backup_check and not args.yes:
        parser.error(
            "--skip-backup-check needs --yes as the explicit operator confirmation "
            "(running a data repair without a fresh backup)"
        )
    return args


def _write_snapshot(doc: dict[str, Any], path: str | None) -> None:
    payload = json.dumps(doc, indent=2, ensure_ascii=False)
    if path is None:
        # Snapshot on stdout, human summary on stderr (keep stdout parseable).
        sys.stdout.write(payload + "\n")
        return
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(payload + "\n")


def _amend_snapshot(
    doc: dict[str, Any],
    path: str | None,
    user_id: str,
    current: dict[str, Any],
) -> None:
    """A row changed between the planning pass and its lock — refresh its
    snapshot record so the file always holds the exact pre-change values."""
    record = {
        "user_id": user_id,
        "pages_this_month": current["pages_this_month"],
        "total_bytes": current["total_bytes"],
        "quota_reset_at": _iso(current["quota_reset_at"]),
    }
    rows = [r for r in doc["rows"] if r["user_id"] != user_id]
    rows.append(record)
    doc["rows"] = rows
    doc["amended"] = True
    if path is not None:
        _write_snapshot(doc, path)
    else:  # stdout mode: the JSON was already printed — warn loudly instead
        print(
            f"WARNING: {user_id[:USER_PREFIX_CHARS]} changed since the snapshot "
            "was printed to stdout; use --snapshot for a re-writable file",
            file=sys.stderr,
        )


def _repair_user(
    session: Session,
    user_id: str,
    allow_increase: bool,
    snapshot_doc: dict[str, Any] | None,
    snapshot_path: str | None,
) -> dict[str, Any]:
    """One user's repair in its OWN transaction: lock, recompute, set (D10)."""
    quota = session.execute(
        select(UserQuota).where(UserQuota.user_id == user_id).with_for_update()
    ).scalar_one()
    usage = collect_user_usage(session, user_id, quota.quota_reset_at)
    expected = expected_totals(usage)
    drift = detect_drift(
        quota.total_bytes, quota.pages_this_month,
        expected["expected_bytes"], expected["expected_pages"],
    )
    result: dict[str, Any] = {
        "user_id": user_id,
        "changed": False,
        "before": {"bytes": quota.total_bytes, "pages": quota.pages_this_month},
        "after": {"bytes": quota.total_bytes, "pages": quota.pages_this_month},
        "expected": expected,
    }
    if drift is None:
        result["action"] = "no-drift"
        return result

    actions = decide_actions(drift["delta_bytes"], drift["delta_pages"], allow_increase)
    if actions["bytes"] == "keep" and actions["pages"] == "keep":
        result["action"] = "skipped-undercount"
        return result

    # Snapshot the EXACT row being overwritten (amend when it moved since the
    # planning pass) before this transaction's UPDATE.
    if snapshot_doc is not None:
        _amend_snapshot(
            snapshot_doc,
            snapshot_path,
            user_id,
            {
                "pages_this_month": quota.pages_this_month,
                "total_bytes": quota.total_bytes,
                "quota_reset_at": quota.quota_reset_at,
            },
        )

    if actions["bytes"] in ("lower", "raise"):
        quota.total_bytes = expected["expected_bytes"]
    if actions["pages"] in ("lower", "raise"):
        quota.pages_this_month = expected["expected_pages"]

    session.commit()  # this user's transaction ends here
    result["changed"] = True
    result["action"] = f"repaired ({actions['bytes']} bytes, {actions['pages']} pages)"
    result["after"] = {"bytes": quota.total_bytes, "pages": quota.pages_this_month}
    return result


def _plan_changes(engine, allow_increase: bool) -> tuple[list[dict[str, Any]], int, int]:
    """Read-only planning pass: drift per user + the rows --apply would change."""
    planned: list[dict[str, Any]] = []
    with engine.connect() as conn:
        quota_rows = load_quota_rows(conn)
        orphan_users = count_orphan_data(conn)
        for quota in quota_rows:
            usage = collect_user_usage(conn, quota["user_id"], quota["quota_reset_at"])
            expected = expected_totals(usage)
            drift = detect_drift(
                quota["total_bytes"], quota["pages_this_month"],
                expected["expected_bytes"], expected["expected_pages"],
            )
            if drift is None:
                continue
            actions = decide_actions(drift["delta_bytes"], drift["delta_pages"], allow_increase)
            will_change = actions["bytes"] != "keep" or actions["pages"] != "keep"
            planned.append(
                {
                    "user_id": quota["user_id"],
                    "meter_bytes": quota["total_bytes"],
                    "meter_pages": quota["pages_this_month"],
                    "expected_bytes": expected["expected_bytes"],
                    "expected_pages": expected["expected_pages"],
                    "usage": usage,
                    "drift": drift,
                    "will_change": will_change,
                }
            )
    return planned, len(quota_rows), orphan_users


def _run_apply(engine, args: argparse.Namespace) -> int:
    # ---- backup gate (spec: "Missing backup blocks apply") ----------------
    if args.skip_backup_check:
        print(
            "WARNING: --skip-backup-check --yes given — proceeding WITHOUT a "
            "fresh mysqldump. The JSON snapshot is the only rollback artifact.",
            file=sys.stderr,
        )
    else:
        if not args.backup_file:
            print(
                "ERROR: --apply requires --backup-file <mysqldump from "
                "backup-mysql.sh taken within the last hour> "
                "(or --skip-backup-check with --yes, discouraged).",
                file=sys.stderr,
            )
            return EXIT_PRECONDITION
        if not backup_is_fresh(args.backup_file):
            print(
                f"ERROR: backup file {args.backup_file!r} is missing or older "
                f"than {BACKUP_MAX_AGE_SECONDS // 60} minutes — run "
                "scripts/prod/backup-mysql.sh first. Refusing to write.",
                file=sys.stderr,
            )
            return EXIT_PRECONDITION
        print(f"backup gate OK: {args.backup_file}", file=sys.stderr)

    planned, checked, orphan_users = _plan_changes(engine, args.allow_increase)
    targets = [u for u in planned if u["will_change"]]
    summary_target = sys.stdout if args.snapshot is not None else sys.stderr
    print(
        f"{checked} user_quotas row(s) checked, {len(planned)} with drift, "
        f"{len(targets)} row(s) to change, {orphan_users} orphan-data user(s)",
        file=summary_target,
    )
    if not targets:
        print("no drifting rows to repair — nothing written (idempotent no-op)",
              file=summary_target)
        return EXIT_OK

    # ---- snapshot BEFORE the first UPDATE (D10 apply step 1) --------------
    with engine.connect() as conn:
        target_ids = {t["user_id"] for t in targets}
        snapshot_rows = [
            {
                "user_id": r["user_id"],
                "pages_this_month": r["pages_this_month"],
                "total_bytes": r["total_bytes"],
                "quota_reset_at": r["quota_reset_at"],
            }
            for r in load_quota_rows(conn)
            if r["user_id"] in target_ids
        ]
    snapshot_doc = build_snapshot_doc(snapshot_rows, datetime.now(UTC))
    _write_snapshot(snapshot_doc, args.snapshot)
    if args.snapshot is not None:
        print(
            f"snapshot written: {args.snapshot} ({len(snapshot_rows)} row(s)) — "
            "before the first UPDATE",
            file=sys.stderr,
        )

    # ---- per-user transactions: lock, recompute under the lock, set -------
    factory = sessionmaker(bind=engine)
    changed = 0
    bytes_reclaimed = 0
    pages_reclaimed = 0
    for target in targets:
        with factory() as session:
            result = _repair_user(
                session, target["user_id"], args.allow_increase,
                snapshot_doc, args.snapshot,
            )
        label = _user_prefix(result["user_id"])
        if not result["changed"]:
            print(
                f"{label}: under-counted (meter below expected) — left unchanged "
                "(use --allow-increase to raise)",
                file=summary_target,
            )
            continue
        d_bytes = result["after"]["bytes"] - result["before"]["bytes"]
        d_pages = result["after"]["pages"] - result["before"]["pages"]
        changed += 1
        bytes_reclaimed += -d_bytes if d_bytes < 0 else 0
        pages_reclaimed += -d_pages if d_pages < 0 else 0
        print(
            f"{label}: bytes {_fmt_bytes(result['before']['bytes'])} -> "
            f"{_fmt_bytes(result['after']['bytes'])} ({_fmt_bytes(d_bytes)}), "
            f"pages {result['before']['pages']} -> {result['after']['pages']} "
            f"({d_pages:+d}) [repaired]",
            file=summary_target,
        )

    print(
        f"totals: {changed} row(s) changed, {_fmt_bytes(bytes_reclaimed)} bytes "
        f"reclaimed, {pages_reclaimed} pages reclaimed",
        file=summary_target,
    )
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    db_url = args.db_url or os.environ.get("DB_URL")
    if not db_url:
        print(
            "ERROR: no database URL — pass --db-url or set DB_URL "
            "(inside the archive-service container it is provided by compose).",
            file=sys.stderr,
        )
        return EXIT_PRECONDITION

    try:
        engine = create_engine(db_url, pool_pre_ping=True)
        # Ledger gate FIRST: without quota_reservations the formula cannot
        # tell in-flight bytes from leaked bytes — refuse (D10).
        if not ledger_table_exists(engine):
            print(
                "ERROR: the quota_reservations table does not exist — deploy the "
                "reservation ledger first (fix-quota-meter-drift D3, alembic 004; "
                "sections 1-3 of the change must be live, otherwise leaks resume "
                "and in-flight reservations are invisible). Refusing to run.",
                file=sys.stderr,
            )
            return EXIT_PRECONDITION

        if not args.apply or args.dry_run:
            planned, checked, orphan_users = _plan_changes(engine, allow_increase=False)
            drifting = [u for u in planned if u["drift"] is not None]
            print(
                format_dry_run_report(
                    drifting, checked, orphan_users, redact_db_url(db_url)
                )
            )
            return EXIT_OK

        return _run_apply(engine, args)
    except Exception as exc:  # noqa: BLE001 — operator-facing one-line failure
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
