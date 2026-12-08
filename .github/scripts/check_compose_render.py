#!/usr/bin/env python3
"""Compose render check (deploy-pipeline-hardening 7A.6 + CI part of 3.3).

For each production stack — the pagepocket stack (base + prod overlay) and
the monolith ``server/`` stack:

1. Discover the REQUIRED variables dynamically: every ``${VAR:?...}``
   interpolation found in that stack's compose files. Parsing the files
   (not hardcoding a list) means required vars added later (e.g. the
   ``${MYSQL_ROOT_PASSWORD:?}`` / ``${JWT_SECRET:?}`` prod-overlay guards)
   are picked up without touching this script.
2. Render with dummy values for those variables:
   ``docker compose --env-file /dev/null -f ... config --format json``.
   ``--env-file /dev/null`` makes the render hermetic — committed ``.env``
   files or host secrets cannot influence the check.
3. Fail if ANY rendered service lacks ``deploy.resources.limits.memory``
   (production-runtime: Memory Limits for Every Production Container).

Then the task-3.3 assertion (pagepocket only): rendering the prod stack
WITHOUT ``MYSQL_ROOT_PASSWORD`` must FAIL (compose exits non-zero). This
requires the prod overlay/base to carry ``${MYSQL_ROOT_PASSWORD:?...}``;
if that guard is missing the check fails with that message — fail-closed,
because an absent guard is exactly what the spec forbids (deployment-
routing: Production Secrets Have No Committed Defaults).

``server/docker-compose.yml`` declares ``env_file: .env``: if that file
does not exist (fresh CI checkout), a dummy one is created for the render
and removed afterwards; an EXISTING file is never modified.

Requires ``docker compose`` (preinstalled on ubuntu-latest runners).
Usage (repo root):
    python3 .github/scripts/check_compose_render.py
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

REQUIRED_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\s*:\s*[?]")

STACKS = [
    {
        "name": "pagepocket (base + prod overlay)",
        "files": [
            "pagepocket/docker-compose.yml",
            "pagepocket/docker-compose.prod.yml",
        ],
        # CI part of task 3.3: this variable must be REQUIRED by the prod
        # config, i.e. rendering without it must fail.
        "must_be_required": "MYSQL_ROOT_PASSWORD",
    },
    {
        "name": "server (monolith stack, base + pagepocket overlay)",
        "files": [
            "server/docker-compose.yml",
            "server/docker-compose.pagepocket.yml",
        ],
        "must_be_required": None,
    },
]

failures: list[str] = []


def esc(msg: str) -> str:
    return msg.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def fail(stack: str, msg: str) -> None:
    failures.append(f"FAIL [{stack}] {msg}")
    print(f"::error::{esc('[' + stack + '] ' + msg)}")
    print(f"FAIL [{stack}] {msg}")


def ok(stack: str, msg: str) -> None:
    print(f"OK   [{stack}] {msg}")


def human_bytes(value) -> str:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return str(value)
    if n % (1024**3) == 0:
        return f"{n // 1024**3}G"
    if n % (1024**2) == 0:
        return f"{n // 1024**2}M"
    return f"{n}B"


def compose_render(root: Path, files: list[str], env: dict) -> subprocess.CompletedProcess:
    cmd = ["docker", "compose", "--env-file", "/dev/null"]
    for f in files:
        cmd += ["-f", f]
    cmd += ["config", "--format", "json"]
    return subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, check=False)


def discover_required_vars(root: Path, files: list[str]) -> set[str]:
    required: set[str] = set()
    for rel in files:
        # Ignore full-line comments — they may mention the ${VAR:?} form
        # without actually requiring VAR.
        lines = [
            ln
            for ln in (root / rel).read_text().splitlines()
            if not ln.lstrip().startswith("#")
        ]
        required |= set(REQUIRED_VAR_RE.findall("\n".join(lines)))
    return required


def render_stack(root: Path, stack: dict) -> None:
    name = stack["name"]
    files = stack["files"]
    required = discover_required_vars(root, files)
    ok(name, f"required vars discovered from compose files: {sorted(required) or '(none)'}")

    env = dict(os.environ)
    for var in sorted(required):
        env[var] = f"ci-render-dummy-{var.lower()}"

    proc = compose_render(root, files, env)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        fail(name, "docker compose config failed to render:\n      " + "\n      ".join(tail))
        return
    rendered = json.loads(proc.stdout)

    services = rendered.get("services", {})
    limits = {}
    missing = []
    for svc, cfg in sorted(services.items()):
        mem = (
            ((cfg.get("deploy") or {}).get("resources") or {}).get("limits") or {}
        ).get("memory")
        if mem in (None, "", 0):
            missing.append(svc)
        else:
            limits[svc] = mem

    if missing:
        fail(
            name,
            f"service(s) without deploy.resources.limits.memory: {', '.join(missing)} "
            f"(production-runtime: Memory Limits for Every Production Container)",
        )
    else:
        table = ", ".join(f"{svc}={human_bytes(mem)}" for svc, mem in sorted(limits.items()))
        ok(name, f"every service ({len(services)}) has a memory limit: {table}")

    must = stack.get("must_be_required")
    if not must:
        return

    # --- task 3.3: rendering WITHOUT the must-be-required var must fail. ---
    if must not in required:
        fail(
            name,
            f"${{{must}:?...}} guard not found in {', '.join(files)} — the prod "
            f"config must REFUSE to render without {must} "
            f"(deployment-routing: Production Secrets Have No Committed Defaults)",
        )
        return

    neg_env = dict(os.environ)
    neg_env.pop(must, None)
    for var in sorted(required):
        if var != must:
            neg_env[var] = f"ci-render-dummy-{var.lower()}"
    neg = compose_render(root, files, neg_env)
    if neg.returncode == 0:
        fail(
            name,
            f"rendering SUCCEEDED without {must} — compose must fail instead of "
            f"falling back to a committed default (task 3.3)",
        )
    else:
        first_err = (neg.stderr or neg.stdout).strip().splitlines()
        msg = first_err[-1] if first_err else "(no output)"
        ok(name, f"render without {must} correctly failed: {msg.strip()}")


def main() -> int:
    root = Path(__file__).resolve().parents[2]

    docker = subprocess.run(
        ["docker", "compose", "version"], capture_output=True, text=True, check=False
    )
    if docker.returncode != 0:
        print("::error::docker compose is not available — cannot run the "
              "compose-render check")
        print("FAIL docker compose unavailable: " + (docker.stderr or docker.stdout).strip())
        return 1

    # server/docker-compose.yml declares `env_file: .env` relative to server/.
    # Create a dummy for the render on fresh checkouts; never touch an
    # existing file.
    server_env = root / "server" / ".env"
    created_dummy = False
    if not server_env.exists():
        server_env.write_text(
            "# Dummy .env created by .github/scripts/check_compose_render.py\n"
            "# for the compose render check; safe to delete.\n"
            "DUMMY=1\n"
        )
        created_dummy = True
        ok("server", "created dummy server/.env for the render (none existed)")

    try:
        for stack in STACKS:
            for rel in stack["files"]:
                if not (root / rel).is_file():
                    fail(stack["name"], f"compose file missing: {rel}")
            render_stack(root, stack)
    finally:
        if created_dummy:
            server_env.unlink(missing_ok=True)

    if failures:
        print(f"\n{len(failures)} finding(s) — compose-render check FAILED")
        return 1
    print("\ncompose-render check passed: both prod stacks render, every "
          "service has a memory limit, and the required-var guards hold")
    return 0


if __name__ == "__main__":
    sys.exit(main())
