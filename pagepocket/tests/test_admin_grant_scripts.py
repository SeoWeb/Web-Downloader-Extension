"""CI drift alarm for the admin dashboard DB user's grants (harden-admin-grants D2).

On 2026-12-21 a re-run of ``scripts/prod/create-admin-db-user.sh --yes``, whose
hardcoded grant list predated the admin-mail feature, REVOKE-stripped every
``mail_db`` grant from ``pagepocket_admin`` and every admin mail endpoint
returned 500. Three scripts each kept their own list, and nothing compared
them.

The canonical set now lives ONLY in ``scripts/prod/lib-admin-grants.sh``. This
suite fails the build when:

(a) the lib's set differs from the set PINNED below (a privilege change must
    update the lib, this pinned set and the spec in the same change — the
    runbook rule in scripts/prod/README.md, "Admin DB grant convergence");
(b) any of the three REVOKE-first scripts EMITS (``--print-grants``, run with
    failing docker/mysql stubs first on PATH) a set that differs from the lib
    or from each other;
(c) a script stops sourcing the lib or re-introduces a private grant list;
(d) any other script under scripts/prod/ re-grants the admin user;
(e) sourcing the lib has side effects or breaks under ``set -u``;
(f) any of the gated shell files fails ``bash -n``.

Runs via ``make test`` (listed explicitly on its pytest line).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROD_DIR = REPO_ROOT / "scripts" / "prod"
LIB = PROD_DIR / "lib-admin-grants.sh"
GRANT_SCRIPTS = (
    "create-admin-db-user.sh",
    "rotate-db-users.sh",
    "create-mail-db.sh",
)
SYNTAX_GATED = (
    *GRANT_SCRIPTS,
    "lib-admin-grants.sh",
    "verify-admin-grants.sh",
    "smoke-admin.sh",
)
ADMIN_USER = "pagepocket_admin"
ADMIN_HOST = "%"

# The canonical pagepocket_admin@'%' privilege set, PINNED. Changing it is a
# deliberate act: update scripts/prod/lib-admin-grants.sh, this set and the
# admin-grant-convergence spec in the SAME change (runbook rule 2).
PINNED_GRANTS: dict[str, frozenset[str]] = {
    "mail_db.*": frozenset({"SELECT", "INSERT", "UPDATE"}),
    "auth_db.users": frozenset({"SELECT"}),
    "auth_db.refresh_tokens": frozenset({"SELECT"}),
    "archive_db.pages": frozenset({"SELECT"}),
    "archive_db.user_quotas": frozenset({"SELECT"}),
    "archive_db.quota_reservations": frozenset({"SELECT"}),
    "auth_db.migration_tokens": frozenset({"SELECT", "INSERT", "UPDATE"}),
    "auth_db.pro_grant_tokens": frozenset({"SELECT", "INSERT", "UPDATE"}),
    "mail_db.email_templates": frozenset({"DELETE"}),
}
PINNED: frozenset[tuple[str, str]] = frozenset(
    (obj, priv) for obj, privs in PINNED_GRANTS.items() for priv in privs
)
PINNED_CHANGED = (
    "canonical set changed — update the pinned set and the spec in the same change "
    "(scripts/prod/lib-admin-grants.sh + PINNED_GRANTS in "
    "pagepocket/tests/test_admin_grant_scripts.py + "
    "openspec admin-grant-convergence spec)"
)

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash not available")

_GRANT_LINE = re.compile(
    r"^GRANT\s+(?P<privs>[A-Z ,]+?)\s+ON\s+(?P<obj>\S+)\s+"
    r"TO\s+'(?P<user>[^']*)'@'(?P<host>[^']*)';$"
)
_OBJ = re.compile(r"^`(?P<schema>[^`]+)`\.(?P<table>\*|`[^`]+`)$")


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def parse_grants(text: str, source: str) -> set[tuple[str, str]]:
    """Normalize GRANT statements into (object, PRIVILEGE) pairs.

    ``mail_db.*`` stays distinct from a backtick-quoted ``mail_db.`*```
    (a literal table named '*'), so the quoted-star bug can never compare
    equal. Any line that is not an admin GRANT statement fails the test.
    """
    pairs: set[tuple[str, str]] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _GRANT_LINE.match(line)
        assert m, f"{source}: not a GRANT statement for the admin user: {line!r}"
        assert (m["user"], m["host"]) == (ADMIN_USER, ADMIN_HOST), (
            f"{source}: GRANT targets {m['user']}@{m['host']}, expected "
            f"{ADMIN_USER}@{ADMIN_HOST}: {line!r}"
        )
        o = _OBJ.match(m["obj"])
        assert o, f"{source}: unexpected object syntax {m['obj']!r} in {line!r}"
        table = o["table"]
        obj = f"{o['schema']}.*" if table == "*" else f"{o['schema']}.{table.strip('`')}"
        if table == "`*`":
            obj = f"{o['schema']}.`*`"  # literal table '*': never the schema wildcard
        for priv in m["privs"].split(","):
            pairs.add((obj, " ".join(priv.split()).upper()))
    return pairs


def describe_diff(name: str, got: set[tuple[str, str]], want: frozenset | set) -> str:
    missing = sorted(set(want) - got)
    extra = sorted(got - set(want))
    fmt = lambda ps: ", ".join(f"{p} ON {o}" for o, p in ps) or "none"
    return f"{name}: missing [{fmt(missing)}]; extra [{fmt(extra)}]"


@pytest.fixture(scope="module")
def stub_env(tmp_path_factory) -> tuple[dict[str, str], Path]:
    """PATH with failing docker/mysql/openssl stubs first; each stub records
    its invocation in a marker file so any call fails the test."""
    root = tmp_path_factory.mktemp("grant-stubs")
    bindir = root / "bin"
    bindir.mkdir()
    marker = root / "invoked"
    for tool in ("docker", "mysql", "openssl"):
        stub = bindir / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{marker}"\nexit 97\n')
        stub.chmod(0o755)
    env = {
        "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(root),
        "LC_ALL": "C",
    }
    return env, marker


def run_bash(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, *args], capture_output=True, text=True, env=env, timeout=60, check=False
    )


def lib_dump(env: dict[str, str]) -> tuple[list[str], list[str], str]:
    script = (
        f'source "{LIB}"; '
        'printf "%s\\n" "${ADMIN_SCHEMA_GRANTS[@]}"; echo "---"; '
        'printf "%s\\n" "${ADMIN_TABLE_GRANTS[@]}"; echo "---"; '
        "admin_grant_lines"
    )
    res = run_bash(["-u", "-c", script], env)
    assert res.returncode == 0, f"sourcing the lib failed: {res.stderr}"
    schema, table, lines = res.stdout.split("---\n")
    return schema.split(), table.split(), lines


# --------------------------------------------------------------------------
# (a) the lib equals the pinned canonical set
# --------------------------------------------------------------------------


def test_pinned_set_is_the_nine_canonical_grants():
    assert len(PINNED_GRANTS) == 9
    assert len(PINNED) == 15


def test_lib_arrays_equal_pinned_set(stub_env):
    env, _ = stub_env
    schema, table, _ = lib_dump(env)
    pairs: set[tuple[str, str]] = set()
    for entry in schema:
        obj, _, privs = entry.partition(":")
        pairs |= {(f"{obj}.*", p) for p in privs.split(",")}
    for entry in table:
        obj, _, privs = entry.partition(":")
        pairs |= {(obj, p) for p in privs.split(",")}
    assert pairs == PINNED, PINNED_CHANGED + "\n" + describe_diff("lib arrays", pairs, PINNED)


def test_lib_emitted_lines_equal_pinned_set(stub_env):
    env, _ = stub_env
    _, _, lines = lib_dump(env)
    pairs = parse_grants(lines, "admin_grant_lines")
    assert pairs == PINNED, PINNED_CHANGED + "\n" + describe_diff("admin_grant_lines", pairs, PINNED)
    # One statement per canonical entry, email_templates exactly once (DELETE).
    stmts = [ln for ln in lines.splitlines() if ln.strip()]
    assert len(stmts) == 9, stmts
    tpl = [ln for ln in stmts if "email_templates" in ln]
    assert tpl == ["GRANT DELETE ON `mail_db`.`email_templates` TO 'pagepocket_admin'@'%';"], tpl
    assert "GRANT SELECT,INSERT,UPDATE ON `mail_db`.* TO 'pagepocket_admin'@'%';" in stmts
    assert "`mail_db`.`*`" not in lines


# --------------------------------------------------------------------------
# (b) the three scripts EMIT the same set as the lib
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def emitted(stub_env) -> dict[str, set[tuple[str, str]]]:
    env, marker = stub_env
    env_file = REPO_ROOT / "pagepocket" / ".env"
    before = env_file.stat().st_mtime_ns if env_file.exists() else None
    out: dict[str, set[tuple[str, str]]] = {}
    for name in GRANT_SCRIPTS:
        res = run_bash([str(PROD_DIR / name), "--print-grants"], env)
        assert res.returncode == 0, f"{name} --print-grants exited {res.returncode}: {res.stderr}"
        assert not marker.exists(), (
            f"{name} --print-grants invoked an external tool (must be side-effect free): "
            f"{marker.read_text()}"
        )
        assert "IDENTIFIED" not in res.stdout and "CREATE USER" not in res.stdout, (
            f"{name} --print-grants leaked non-GRANT SQL"
        )
        out[name] = parse_grants(res.stdout, name)
    after = env_file.stat().st_mtime_ns if env_file.exists() else None
    assert before == after, "--print-grants touched pagepocket/.env"
    return out


@pytest.mark.parametrize("name", GRANT_SCRIPTS)
def test_script_emits_lib_set(name, emitted, stub_env):
    env, _ = stub_env
    _, _, lines = lib_dump(env)
    lib_pairs = parse_grants(lines, "admin_grant_lines")
    got = emitted[name]
    assert got == lib_pairs, describe_diff(f"{name} (vs lib)", got, lib_pairs)
    assert got == PINNED, describe_diff(f"{name} (vs pinned)", got, PINNED)


def test_all_scripts_agree(emitted):
    first = GRANT_SCRIPTS[0]
    for name in GRANT_SCRIPTS[1:]:
        assert emitted[name] == emitted[first], describe_diff(
            f"{name} (vs {first})", emitted[name], emitted[first]
        )


# --------------------------------------------------------------------------
# (c) every script sources the lib and keeps no private list
# --------------------------------------------------------------------------

_SOURCES_LIB = re.compile(r"^\s*(?:source|\.)\s+[^\n#]*lib-admin-grants\.sh", re.MULTILINE)
_FORBIDDEN = ("GRANT_TABLES=(", "MAIL_TABLE_GRANTS=(", "MAIL_SCHEMA_GRANT=")


@pytest.mark.parametrize("name", GRANT_SCRIPTS)
def test_script_sources_lib_and_has_no_private_list(name):
    src = (PROD_DIR / name).read_text()
    assert _SOURCES_LIB.search(src), f"{name} must source lib-admin-grants.sh"
    for token in _FORBIDDEN:
        assert token not in src, f"{name} re-introduces a private grant list ({token})"
    assert "admin_grant_lines" in src, f"{name} must build its admin GRANTs from admin_grant_lines"


# --------------------------------------------------------------------------
# (d) no other script re-grants the admin user
# --------------------------------------------------------------------------

# GRANT ... TO 'pagepocket_admin' / '${ADMIN_USER}' / '${ADMIN_GRANT_USER}'
# (quoted with ', ` or " — or bare $VAR). Service-user grants such as
# rotate-db-users.sh's TO '${user}' do not match.
_ADMIN_REGRANT = re.compile(
    r"GRANT\b[^;\n]*?\bTO\s+[`'\"]?"
    r"(?:pagepocket_admin|\$\{?ADMIN_USER\}?|\$\{?ADMIN_GRANT_USER\}?)"
    r"[`'\"]?\s*@",
    re.IGNORECASE,
)
SWEEP_ALLOWLIST = {"lib-admin-grants.sh"}


def admin_regrant_sites(root: Path = PROD_DIR) -> list[str]:
    hits = []
    for path in sorted(root.rglob("*.sh")):
        if path.name in SWEEP_ALLOWLIST and path.parent == root:
            continue
        for lineno, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            if _ADMIN_REGRANT.search(line):
                hits.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}")
    return hits


def test_no_other_script_regrants_admin_user():
    hits = admin_regrant_sites()
    assert not hits, (
        "only scripts/prod/lib-admin-grants.sh may hold pagepocket_admin GRANT "
        "statements (runbook rule 2):\n" + "\n".join(hits)
    )


@pytest.mark.parametrize(
    ("line", "is_hit"),
    [
        ("GRANT SELECT ON a.b TO '${ADMIN_USER}'@'%';", True),
        ("GRANT SELECT ON a.b TO '$ADMIN_USER'@'%';", True),
        ("GRANT SELECT ON a.b TO 'pagepocket_admin'@'%';", True),
        ("GRANT SELECT ON a.b TO `pagepocket_admin`@`%`;", True),
        ("GRANT SELECT ON a.b TO '${ADMIN_GRANT_USER}'@'${ADMIN_GRANT_HOST}';", True),
        ("GRANT ALL PRIVILEGES ON \\`${schema}\\`.* TO '${user}'@'%';", False),
        ("REVOKE ALL PRIVILEGES, GRANT OPTION FROM '${ADMIN_USER}'@'%';", False),
        ("SHOW GRANTS FOR '${ADMIN_USER}'@'%';", False),
    ],
)
def test_regrant_pattern(line, is_hit):
    assert bool(_ADMIN_REGRANT.search(line)) is is_hit


# --------------------------------------------------------------------------
# (e) sourcing the lib is side-effect free under set -u
# --------------------------------------------------------------------------


def test_lib_source_is_side_effect_free(stub_env):
    env, marker = stub_env
    res = run_bash(["-u", "-c", f'source "{LIB}"'], env)
    assert res.returncode == 0, res.stderr
    assert res.stdout == "" and res.stderr == ""
    assert not marker.exists()


# --------------------------------------------------------------------------
# (f) bash -n syntax gate
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", SYNTAX_GATED)
def test_bash_syntax(name, stub_env):
    env, _ = stub_env
    path = PROD_DIR / name
    assert path.exists(), f"missing {path}"
    res = run_bash(["-n", str(path)], env)
    assert res.returncode == 0, f"bash -n {name} failed:\n{res.stderr}"
