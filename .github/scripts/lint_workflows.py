#!/usr/bin/env python3
"""CI workflow / supply-chain / migration lint (deploy-pipeline-hardening).

Implements tasks 1.2 (a-d), 2.3, 2.5 and 5.4 of the
``deploy-pipeline-hardening`` change. Stdlib + PyYAML only.

Checks
------
A. ssh-action jobs are CI-gated (deployment-routing, "Frontend Deploys Are
   CI-Gated"): every job that contains a step whose ``uses:`` contains
   ``appleboy/ssh-action`` MUST list ``ci-gate`` in ``needs``. If the job's
   ``if:`` uses a status-check function that disables GitHub's implicit
   "all needs succeeded" check (``cancelled()``, ``always()``,
   ``failure()``), the ``if:`` MUST also require
   ``needs.ci-gate.result == 'success'`` (single or double quotes around
   ``success`` are both accepted).

B. Supply-chain pinning (release-process, "Supply-Chain Pinning of CI
   Actions"): every ``uses:`` reference in ``.github/workflows/*.yml`` —
   first-party ``actions/*`` included — MUST be pinned to a full
   40-character commit SHA AND carry a trailing ``# vX.Y.Z`` version
   comment on the same line (that comment is what Dependabot keeps
   current, task 2.2).

C. Single grpcio-tools version (release-process, "Single Protobuf Codegen
   Toolchain Version", task 2.5): grep every ``requirements*.txt`` under
   the repo and every workflow file for ``grpcio-tools==``; fail if more
   than one distinct version appears, naming every pin.

D. Irreversible-migration marker (deployment-routing, "One authoritative
   schema-migration mechanism" / task 5.4): for migration files CHANGED
   relative to a base ref — ``**/alembic/versions/*.py`` (pagepocket
   services) and ``server/app/db/migrations/versions/*.py`` — a file is
   considered destructive when ANY of the following conservative patterns
   matches (conservative on purpose, to avoid false positives; documented
   here so future edits know the contract):

   * ``.drop_column(``  — a column is dropped;
   * ``.drop_table(``   — a table is dropped;
   * ``nullable=False`` inside the balanced parentheses of an
     ``op.alter_column(...)`` call — a nullability TIGHTENING. (A
     ``nullable=False`` in the downgrade section also matches; the escape
     hatch is a doc-only ``IRREVERSIBLE:`` marker, so over-matching the
     downgrade side is accepted.);
   * a bulk UPDATE setting values to NULL: a balanced ``op.update(...)``
     call text, or a balanced ``.values(...)`` call text within 200
     characters AFTER a ``.update(`` call, containing ``sa.null`` /
     ``sqlalchemy.null`` or a ``name=None`` / ``"name": None`` /
     ``[None]`` style value. Plain ``.values(x=None)`` on an INSERT-only
     chain (no ``.update(`` nearby) is NOT flagged;
   * ``SET <col> = NULL`` inside a balanced ``op.execute(...)`` call
     (raw-SQL bulk NULL-out).

   If destructive, the file MUST contain the docstring marker
   ``IRREVERSIBLE:`` (plain substring) — otherwise fail naming the file
   and the matching line. Unchanged (pre-existing) migrations are
   grandfathered; retroactive marking is task 5.5's separate doc-only
   edit, not this lint's job.

   Known limitation: balanced-paren extraction does not parse Python
   strings, so a literal ``)`` inside a string argument could truncate a
   call's extracted text; that can only UNDER-report (conservative
   direction), never over-report.

Base ref resolution (check D): the ``--base`` argument (CI passes
``github.event.pull_request.base.sha || github.event.before``). When it is
empty, all-zero (branch creation), or missing locally, fall back to
``origin/pagepocket``, then ``origin/main``, then ``HEAD~1``. If none
resolve, check D is skipped with a warning (the other checks still run).

Output: one ``FAIL <file>[:<line>]: <message>`` per finding plus a matching
``::error file=... line=...::`` GitHub annotation; exit status 1 if there
were any findings, 0 otherwise.

Usage:
    python3 .github/scripts/lint_workflows.py [--base REF]
        [--repo-root DIR] [--workflows-dir DIR]
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------

# Status-check functions that disable the implicit "all needs succeeded"
# check (deployment-routing spec). `success()` is deliberately NOT in this
# list — it keeps the implicit semantics.
STATUS_FN_RE = re.compile(r"\b(?:cancelled|always|failure)\s*\(")

# The explicit gate-result comparison the spec requires. Both quote styles
# are accepted; the whitespace-normalized form must appear literally.
GATE_EQ_RE = re.compile(r"needs\.ci-gate\.result\s*==\s*['\"]success['\"]")

# A `uses:` line in a workflow: value + optional same-line comment.
USES_LINE_RE = re.compile(
    r"^[ \t]*(?:-[ \t]+)?uses[ \t]*:[ \t]*([^\s#]+)[ \t]*(#.*)?$", re.M
)

FULL_SHA_RE = re.compile(r"[0-9a-fA-F]{40}")
VERSION_COMMENT_RE = re.compile(r"#\s*v\d+\.\d+\.\d+")

# grpcio-tools pin, e.g. `grpcio-tools==1.84.0`.
GRPCIO_PIN_RE = re.compile(r"grpcio-tools[ \t]*==[ \t]*([0-9A-Za-z][^\s#]*)")

# Migration files under any alembic/versions or migrations/versions dir.
MIGRATION_PATH_RE = re.compile(r"(^|/)(?:alembic|migrations)/versions/[^/]+\.py$")

NULL_VALUE_RE = re.compile(
    r"\b(?:sa|sqlalchemy)\s*\.\s*null\b"  # sa.null(...) / sqlalchemy.null
    r"|(?::|=)\s*None\b"  # api_key=None / "api_key": None
    r"|\[\s*None\b"  # [None, ...]
)

SET_NULL_SQL_RE = re.compile(r"\bSET\s+[`\"\[]?[\w]+[`\"\]]?\s*=\s*NULL\b", re.I)

EXCLUDED_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".next",
    "zip",
    "zip_test",
}

# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------

failures: list[str] = []


def esc(msg: str) -> str:
    """Sanitize a message for a GitHub workflow annotation."""
    return msg.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def fail(rel: str, line: int | None, msg: str) -> None:
    where = f"{rel}:{line}" if line else rel
    failures.append(f"FAIL {where}: {msg}")
    ann = f"::error file={rel}" + (f",line={line}" if line else "") + f"::{esc(msg)}"
    print(ann)


def warn(msg: str) -> None:
    print(f"::warning::{esc(msg)}")
    print(f"WARN {msg}")


def ok(msg: str) -> None:
    print(f"OK   {msg}")


# ---------------------------------------------------------------------------
# YAML loading with line numbers (injects '__line__' into every mapping,
# keyed on the line of the mapping's key, 1-based).
# ---------------------------------------------------------------------------


class _LineLoader(yaml.SafeLoader):
    """SafeLoader that records source lines for mappings."""


def _construct_mapping(loader: yaml.Loader, node: yaml.Node, deep: bool = False):
    loader.flatten_mapping(node)
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        try:
            hash(key)
        except TypeError:
            key = str(key)
        value = loader.construct_object(value_node, deep=True)
        if isinstance(value, dict):
            value.setdefault("__line__", key_node.start_mark.line + 1)
        result[key] = value
    return result


_LineLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


# ---------------------------------------------------------------------------
# Check A: ssh-action jobs are CI-gated
# ---------------------------------------------------------------------------


def check_ssh_action_gating(rel: str, text: str) -> None:
    try:
        data = yaml.load(text, Loader=_LineLoader)
    except yaml.YAMLError as exc:
        fail(rel, None, f"workflow YAML does not parse: {exc}")
        return
    if not isinstance(data, dict):
        fail(rel, None, "workflow document is not a mapping")
        return

    jobs = data.get("jobs") or {}
    if not isinstance(jobs, dict):
        fail(rel, None, "'jobs' is not a mapping")
        return

    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        steps = job.get("steps") or []
        has_ssh = any(
            isinstance(step, dict)
            and "appleboy/ssh-action" in str(step.get("uses") or "")
            for step in steps
        )
        if not has_ssh:
            continue

        job_line = job.get("__line__", 1)

        needs = job.get("needs")
        if isinstance(needs, str):
            need_items = [n.strip() for n in needs.split(",")]
        elif isinstance(needs, list):
            need_items = [str(n).strip() for n in needs]
        else:
            need_items = []
        need_items = [n for n in need_items if n]

        if "ci-gate" not in need_items:
            fail(
                rel,
                job_line,
                f"job '{job_name}' contains an appleboy/ssh-action step but does not "
                f"list 'ci-gate' in needs — production deploys must be CI-gated "
                f"(deployment-routing: Frontend Deploys Are CI-Gated)",
            )

        if_text = str(job.get("if") or "")
        if STATUS_FN_RE.search(if_text) and not GATE_EQ_RE.search(if_text):
            fail(
                rel,
                job_line,
                f"job '{job_name}' if: uses a status-check function "
                f"(!cancelled()/always()/failure()) without requiring "
                f"needs.ci-gate.result == 'success' — the status function "
                f"disables the implicit all-needs-succeeded check "
                f"(deployment-routing: Frontend Deploys Are CI-Gated)",
            )


# ---------------------------------------------------------------------------
# Check B: every uses: is SHA-pinned with a version comment
# ---------------------------------------------------------------------------


def check_action_pins(rel: str, text: str) -> None:
    for m in USES_LINE_RE.finditer(text):
        line = text.count("\n", 0, m.start()) + 1
        ref = m.group(1)
        comment = m.group(2) or ""
        if "@" not in ref:
            fail(
                rel,
                line,
                f"uses: {ref} is not pinned to a commit SHA (no @ref) "
                f"— pin to a full 40-hex SHA with a '# vX.Y.Z' comment",
            )
            continue
        sha = ref.rsplit("@", 1)[1]
        if not FULL_SHA_RE.fullmatch(sha):
            fail(
                rel,
                line,
                f"uses: {ref} is not pinned to a full 40-character commit SHA "
                f"(release-process: Supply-Chain Pinning of CI Actions)",
            )
        if not VERSION_COMMENT_RE.search(comment):
            fail(
                rel,
                line,
                f"uses: {ref} lacks the trailing '# vX.Y.Z' version comment "
                f"(required so Dependabot can keep the pin current)",
            )


# ---------------------------------------------------------------------------
# Check C: single grpcio-tools version
# ---------------------------------------------------------------------------


def check_grpcio_single_version(root: Path, workflow_files: list[Path]) -> None:
    pins: dict[str, list[tuple[str, int]]] = {}
    scan_targets: list[tuple[Path, str]] = []

    for path in sorted(root.rglob("requirements*.txt")):
        if any(part in EXCLUDED_DIRS or part.startswith(".") for part in path.parts):
            continue
        scan_targets.append(
            (path, os.path.relpath(path, root).replace(os.sep, "/"))
        )
    for path in workflow_files:
        scan_targets.append(
            (path, os.path.relpath(path, root).replace(os.sep, "/"))
        )

    for path, rel in scan_targets:
        try:
            lines = path.read_text().splitlines()
        except OSError as exc:
            fail(rel, None, f"cannot read file: {exc}")
            continue
        for idx, line in enumerate(lines, 1):
            for m in GRPCIO_PIN_RE.finditer(line):
                pins.setdefault(m.group(1), []).append((rel, idx))

    if len(pins) > 1:
        detail = "; ".join(
            f"{version} at {', '.join(f'{f}:{l}' for f, l in locs)}"
            for version, locs in sorted(pins.items())
        )
        fail(
            "requirements*/workflows",
            None,
            f"grpcio-tools pin drift — {len(pins)} distinct versions "
            f"(release-process: Single Protobuf Codegen Toolchain Version): {detail}",
        )
    elif pins:
        (version, locs) = next(iter(pins.items()))
        ok(f"single grpcio-tools pin {version} ({len(locs)} file(s))")
    else:
        warn("no grpcio-tools== pin found anywhere (is that intended?)")


# ---------------------------------------------------------------------------
# Check D: IRREVERSIBLE marker on destructive/changed migrations
# ---------------------------------------------------------------------------


def balanced_from_open_paren(text: str, open_idx: int) -> str | None:
    """Return the text from ``open_idx`` (a '(') through its matching ')'."""
    depth = 0
    for j in range(open_idx, len(text)):
        ch = text[j]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[open_idx : j + 1]
    return None  # unbalanced (truncated/generated fragment) — ignore


def balanced_calls(text: str, name: str) -> list[tuple[int, str]]:
    """Find ``name(...)`` call texts (balanced parens) starting at each
    occurrence of ``name``. Returns (offset_of_name, call_text)."""
    out = []
    name_re = re.compile(re.escape(name) + r"\b")
    for m in name_re.finditer(text):
        idx = m.end()
        while idx < len(text) and text[idx] in " \t\r\n":
            idx += 1
        if idx < len(text) and text[idx] == "(":
            call = balanced_from_open_paren(text, idx)
            if call is not None:
                out.append((m.start(), call))
    return out


def find_destructive_ops(text: str) -> list[tuple[int, str]]:
    """Return [(1-based line, human reason)] for conservative destructive-op
    matches. The patterns are documented in the module docstring."""
    findings: list[tuple[int, str]] = []

    def add(offset: int, reason: str) -> None:
        findings.append((text.count("\n", 0, offset) + 1, reason))

    for m in re.finditer(r"\.\s*drop_column\s*\(", text):
        add(m.start(), "op.drop_column (column dropped)")
    for m in re.finditer(r"\.\s*drop_table\s*\(", text):
        add(m.start(), "op.drop_table (table dropped)")

    for pos, call in balanced_calls(text, "op.alter_column"):
        if re.search(r"nullable\s*=\s*False", call):
            add(pos, "op.alter_column(..., nullable=False) (nullability tightened)")

    for pos, call in balanced_calls(text, "op.update"):
        if NULL_VALUE_RE.search(call):
            add(pos, "op.update(...).values(... <NULL>) (bulk NULL-out)")

    for pos, call in balanced_calls(text, "op.execute"):
        if SET_NULL_SQL_RE.search(call):
            add(pos, 'op.execute("... SET col = NULL ...") (bulk NULL-out)')

    # Chained form used by sa.table objects:  t.update().where(...).values(x=None)
    # Only flagged when a `.update(` call precedes the `.values(` closely, so a
    # plain INSERT().values(x=None) is not a false positive.
    for m in re.finditer(r"\.\s*values\s*\(", text):
        call = balanced_from_open_paren(text, m.end() - 1)
        if call is None:
            continue
        if NULL_VALUE_RE.search(call) and ".update(" in text[
            max(0, m.start() - 200) : m.start()
        ]:
            add(m.start(), ".update(...).values(... <NULL>) (bulk NULL-out)")

    seen: set[tuple[int, str]] = set()
    deduped = []
    for item in findings:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=False
    )


def resolve_base(root: Path, base_arg: str | None) -> str | None:
    candidates: list[str] = []
    stripped = (base_arg or "").strip()
    if stripped and not re.fullmatch(r"0+", stripped):
        candidates.append(stripped)
    candidates += ["origin/pagepocket", "origin/main", "HEAD~1"]
    for cand in candidates:
        probe = git(root, "cat-file", "-e", f"{cand}^{{commit}}")
        if probe.returncode == 0:
            return cand
    return None


def check_migrations(root: Path, base_arg: str | None) -> None:
    base = resolve_base(root, base_arg)
    if base is None:
        warn(
            "migration IRREVERSIBLE lint skipped: no base ref could be resolved "
            "(pass --base, or fetch origin/pagepocket)"
        )
        return

    diff = git(root, "diff", "--name-only", f"{base}...HEAD")
    if diff.returncode != 0:
        warn(
            f"migration IRREVERSIBLE lint skipped: 'git diff --name-only "
            f"{base}...HEAD' failed: {diff.stderr.strip()}"
        )
        return

    changed = [ln.strip() for ln in diff.stdout.splitlines() if ln.strip()]
    migrations = [f for f in changed if MIGRATION_PATH_RE.search(f)]
    if not migrations:
        ok(f"no changed migration files vs {base}")
        return

    for rel in migrations:
        path = root / rel
        if not path.is_file():
            continue  # deleted relative to the working tree
        try:
            content = path.read_text()
        except OSError as exc:
            fail(rel, None, f"cannot read changed migration: {exc}")
            continue
        findings = find_destructive_ops(content)
        if findings and "IRREVERSIBLE:" not in content:
            for line, reason in findings:
                fail(
                    rel,
                    line,
                    f"migration performs {reason} but carries no 'IRREVERSIBLE:' "
                    f"docstring marker (deployment-routing: One authoritative "
                    f"schema-migration mechanism / task 5.4)",
                )
        elif findings:
            ok(f"{rel}: destructive ops marked IRREVERSIBLE")
        else:
            ok(f"{rel}: no destructive ops detected")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--repo-root",
        default=".",
        help="repository root (default: current directory)",
    )
    parser.add_argument(
        "--workflows-dir",
        default=".github/workflows",
        help="workflow directory relative to --repo-root",
    )
    parser.add_argument(
        "--base",
        default="",
        help="base ref for the migration IRREVERSIBLE diff (PR base SHA or "
        "push 'before' SHA; falls back to origin/pagepocket)",
    )
    args = parser.parse_args(argv)

    root = Path(args.repo_root).resolve()
    workflows_dir = root / args.workflows_dir
    workflow_files = sorted(
        list(workflows_dir.glob("*.yml")) + list(workflows_dir.glob("*.yaml"))
    )
    if not workflow_files:
        fail(str(args.workflows_dir), None, "no workflow files found")

    for path in workflow_files:
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        text = path.read_text()
        check_ssh_action_gating(rel, text)  # 1.2 a
        check_action_pins(rel, text)  # 1.2 b / 2.3

    check_grpcio_single_version(root, workflow_files)  # 1.2 c / 2.5
    check_migrations(root, args.base)  # 1.2 d / 5.4

    if failures:
        print(f"\n{len(failures)} finding(s) — workflow lint FAILED")
        for line in failures:
            print(line)
        return 1
    print("\nworkflow lint passed: ssh-action gating, SHA pins, grpcio-tools "
          "pin and migration markers all OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
