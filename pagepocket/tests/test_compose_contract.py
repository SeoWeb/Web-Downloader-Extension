"""Compose-contract render test (harden-pagepocket-platform 4.13).

Renders the dev compose file and the production overlay via
``docker compose ... config`` and asserts the deployment contract that
several hardening tasks depend on:

- share-service is armed in prod: ``ENVIRONMENT=production`` + real
  ``BASE_URL`` (4.8 — its fail-fast used to be dead code and prod short
  links pointed at ``http://localhost:8090``);
- the gateway gets the full env contract (REDIS_URL, ENVIRONMENT,
  CORS_ALLOW_ORIGINS, TRUSTED_PROXIES, MAX_UPLOAD_BYTES, GATEWAY_WORKERS,
  MAX_INGEST_ASSETS);
- NO service publishes a port on anything but 127.0.0.1 (5.11 contract);
- Redis always runs with ``--requirepass`` (5.10);
- per-service DB_URL is present (dev) and references the scoped
  least-privilege user — never root — in the prod overlay (D12/2.16);
- the monolith confinement plumbing exists: archive-/auth-service are
  attached to the confined ``pagepocket-monolith`` network (2.17) and the
  monolith's own compose attaches to it instead of ``pagepocket_default``.

Skips gracefully when docker is unavailable (e.g. unit mode in an
environment without the docker CLI) — the skip reason states what is NOT
being verified. CI's backend job runs on a docker-enabled runner, so the
contract is enforced there for real.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

PAGEPOCKET_DIR = Path(__file__).resolve().parents[1]
SERVER_DIR = PAGEPOCKET_DIR.parent / "server"

BASE_COMPOSE = PAGEPOCKET_DIR / "docker-compose.yml"
PROD_COMPOSE = PAGEPOCKET_DIR / "docker-compose.prod.yml"
IT_COMPOSE = PAGEPOCKET_DIR / "docker-compose.it.yml"
SERVER_COMPOSE = SERVER_DIR / "docker-compose.yml"

if shutil.which("docker") is None:  # unit mode without docker — state it loudly
    pytest.skip(
        "docker CLI not available — cannot render the compose files; "
        "the compose contract (loopback ports, redis requirepass, prod "
        "ENVIRONMENT/BASE_URL arming, scoped DB users, confinement "
        "networks) is NOT verified in this environment",
        allow_module_level=True,
    )

# Minimal scratch .env so renders are hermetic (a developer's real .env
# must not influence the contract) and the prod overlay's :? guards pass.
SCRATCH_ENV = {
    "MYSQL_ROOT_PASSWORD": "ci-root-password",
    "JWT_SECRET": "ci-jwt-secret",
    "REDIS_PASSWORD": "ci-redis-password",
    "BASE_URL": "https://pagepocket.app",
    "DB_PASSWORD_AUTH": "ci-auth-db-password",
    "DB_PASSWORD_ARCHIVE": "ci-archive-db-password",
    "DB_PASSWORD_LIBRARY": "ci-library-db-password",
    "DB_PASSWORD_SEARCH": "ci-search-db-password",
    "DB_PASSWORD_SHARE": "ci-share-db-password",
    "DB_PASSWORD_ADMIN": "ci-admin-db-password",
    "ADMIN_API_TOKEN": "ci-admin-api-token",
    # admin mail inbox (admin-mail-inbox): the prod overlay hard-requires
    # the ingest token and the SMTP submission credentials (:? guards).
    "MAIL_INGEST_TOKEN": "ci-mail-ingest-token",
    "SMTP_HOST": "smtp.mx.cloudflare.net",
    "SMTP_PASSWORD": "ci-smtp-password",
}

GRPC_SERVICES = {
    "auth-service": "auth_db",
    "archive-service": "archive_db",
    "library-service": "library_db",
    "search-service": "search_db",
    "share-service": "share_db",
}

SCOPE_USERS = {
    "auth-service": "pagepocket_auth",
    "archive-service": "pagepocket_archive",
    "library-service": "pagepocket_library",
    "search-service": "pagepocket_search",
    "share-service": "pagepocket_share",
}

# admin-dashboard: the read-only data API — not a gRPC service and not a
# schema owner (SELECT-only pagepocket_admin across auth_db/archive_db).
ADMIN_SERVICE = "admin-service"
ADMIN_DB_USER = "pagepocket_admin"


def _render(
    tmp_path: Path,
    *compose_files: Path,
    project: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "".join(f"{k}={v}\n" for k, v in sorted(SCRATCH_ENV.items())), encoding="utf-8"
    )
    cmd = ["docker", "compose"]
    if project:
        cmd += ["-p", project]
    cmd += ["--env-file", str(env_file)]
    for f in compose_files:
        cmd += ["-f", str(f)]
    cmd += ["config", "--format", "json"]
    proc = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        cwd=str(PAGEPOCKET_DIR),
        timeout=120,
        env={**os.environ, **(extra_env or {})},
    )
    if proc.returncode != 0:
        pytest.fail(
            f"docker compose config failed for {[f.name for f in compose_files]}:\n"
            f"{proc.stderr.strip()[-2000:]}"
        )
    return json.loads(proc.stdout)


def _env(config: dict[str, Any], service: str) -> dict[str, Any]:
    env = config["services"][service].get("environment") or {}
    assert isinstance(env, dict), f"{service}: expected environment mapping"
    return env


def _published_ports(config: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """service name -> list of port entries that publish a HOST port."""
    out: dict[str, list[dict[str, Any]]] = {}
    for name, svc in config["services"].items():
        ports = [
            p
            for p in (svc.get("ports") or [])
            if p.get("published") not in (None, "", [])
        ]
        if ports:
            out[name] = ports
    return out


def test_base_render_contract(tmp_path: Path) -> None:
    cfg = _render(tmp_path, BASE_COMPOSE)

    # every service the stack promises exists
    for svc in (*GRPC_SERVICES, ADMIN_SERVICE, "mysql", "redis", "api-gateway", "archive-maintenance"):
        assert svc in cfg["services"], f"base render is missing {svc}"

    # 5.11: NOTHING may publish on a non-loopback host address
    published = _published_ports(cfg)
    for svc, ports in published.items():
        for p in ports:
            assert p.get("host_ip") == "127.0.0.1", (
                f"{svc} publishes a port on {p.get('host_ip')!r} — the "
                f"loopback-only contract (5.11) forbids non-loopback binds"
            )
    assert "3306" in {str(p["published"]) for p in published["mysql"]}
    assert "8090" in {str(p["published"]) for p in published["api-gateway"]}
    assert "8091" in {str(p["published"]) for p in published[ADMIN_SERVICE]}

    # 5.10: redis requires a password
    assert "--requirepass" in (cfg["services"]["redis"].get("command") or [])

    # D12/2.16: per-service DB_URL present in dev (root fallback allowed)
    # and the mysql container receives the seed passwords for init-users.sh
    for svc, schema in GRPC_SERVICES.items():
        db_url = _env(cfg, svc).get("DB_URL", "")
        assert db_url, f"{svc} has no DB_URL"
        assert schema in db_url, f"{svc} DB_URL does not point at {schema}: {db_url}"
    # admin-dashboard: read-only API — its URL's auth_db is pymysql's default
    # schema only (statements use fully qualified auth_db./archive_db. names).
    admin_url = _env(cfg, ADMIN_SERVICE).get("DB_URL", "")
    assert admin_url, f"{ADMIN_SERVICE} has no DB_URL"
    assert "auth_db" in admin_url, f"{ADMIN_SERVICE} DB_URL does not name a default schema: {admin_url}"
    assert _env(cfg, ADMIN_SERVICE).get("ADMIN_API_TOKEN"), (
        f"{ADMIN_SERVICE} is missing ADMIN_API_TOKEN in the base render"
    )
    # D12/2.16: mysql container receives the seed passwords for init-users.sh
    for svc in GRPC_SERVICES:
        key = f"DB_PASSWORD_{svc.split('-')[0].upper()}"  # auth-service -> DB_PASSWORD_AUTH
        assert _env(cfg, "mysql").get(key), f"mysql container lacks the {key} seed for {svc}"
    assert _env(cfg, "mysql").get("DB_PASSWORD_ADMIN"), (
        "mysql container lacks the DB_PASSWORD_ADMIN seed for pagepocket_admin (init-users.sh)"
    )

    # 1.4/1.9/D2: gateway env contract (dev half)
    gw = _env(cfg, "api-gateway")
    for key in ("REDIS_URL", "TRUSTED_PROXIES", "GATEWAY_WORKERS", "MAX_INGEST_ASSETS", "MAX_UPLOAD_BYTES"):
        assert gw.get(key), f"gateway is missing {key} in the base render"

    # D12/2.17: confinement network — archive/auth attached, others not
    nets = cfg.get("networks", {})
    assert nets.get("monolith", {}).get("name") == "pagepocket-monolith"
    assert nets.get("default", {}).get("name") == "pagepocket_default"
    for svc in ("auth-service", "archive-service"):
        attached = cfg["services"][svc].get("networks") or {}
        assert "monolith" in attached, f"{svc} is not attached to the confined monolith network"
    for svc in ("search-service", "library-service", "share-service"):
        attached = cfg["services"][svc].get("networks") or {"default": None}
        assert "monolith" not in attached, (
            f"{svc} must NOT be attached to the confined monolith network"
        )

    # share short-link base has a dev default
    assert _env(cfg, "share-service").get("BASE_URL")


def test_prod_overlay_contract(tmp_path: Path) -> None:
    cfg = _render(tmp_path, BASE_COMPOSE, PROD_COMPOSE)

    # 4.8: share-service prod config is ARMED (fail-fast actually live)
    share_env = _env(cfg, "share-service")
    assert share_env.get("ENVIRONMENT") == "production", (
        "share-service ENVIRONMENT=production missing in the prod overlay — "
        "its BASE_URL fail-fast would stay dead code"
    )
    base_url = share_env.get("BASE_URL", "")
    assert base_url and base_url != "http://localhost:8090", (
        "share-service BASE_URL must be a real public host in prod"
    )

    # auth-service Google-credential fail-fast is armed only by
    # ENVIRONMENT=production (services/auth-service/config.py).
    assert _env(cfg, "auth-service").get("ENVIRONMENT") == "production", (
        "auth-service ENVIRONMENT=production missing in the prod overlay — "
        "its GOOGLE_CLIENT_* fail-fast would stay dead code"
    )

    # admin-dashboard: the token fail-fast is armed the same way
    # (services/admin-service/config.py refuses the dev default in prod).
    assert _env(cfg, ADMIN_SERVICE).get("ENVIRONMENT") == "production", (
        f"{ADMIN_SERVICE} ENVIRONMENT=production missing in the prod overlay — "
        "its ADMIN_API_TOKEN fail-fast would stay dead code"
    )
    assert _env(cfg, ADMIN_SERVICE).get("ADMIN_API_TOKEN"), (
        f"{ADMIN_SERVICE} is missing ADMIN_API_TOKEN in the prod render"
    )

    # gateway env contract (prod half)
    gw = _env(cfg, "api-gateway")
    for key in (
        "REDIS_URL",
        "ENVIRONMENT",
        "CORS_ALLOW_ORIGINS",
        "TRUSTED_PROXIES",
        "MAX_UPLOAD_BYTES",
        "GATEWAY_WORKERS",
        "MAX_INGEST_ASSETS",
    ):
        assert gw.get(key), f"gateway is missing {key} in the prod render"
    assert gw.get("ENVIRONMENT") == "production"
    assert "*" not in str(gw.get("CORS_ALLOW_ORIGINS")), "CORS allow-list must never contain *"

    # D12/2.16: scoped least-privilege users — never root — in prod DB_URLs.
    # NB: compose's config output masks the tail of values that embed a
    # required (`:?`) secret, so assert on the user prefix + absence of root
    # rather than the full URL.
    for svc, user in SCOPE_USERS.items():
        db_url = _env(cfg, svc).get("DB_URL", "")
        assert db_url.startswith(f"mysql+pymysql://{user}:"), (
            f"{svc} prod DB_URL does not use the scoped user {user}: {db_url}"
        )
        assert "root:" not in db_url, f"{svc} prod DB_URL still connects as root"

    # admin-dashboard: prod connects as the SELECT-only pagepocket_admin
    # user — never root (masked by the :? render, so assert the prefix).
    admin_url = _env(cfg, ADMIN_SERVICE).get("DB_URL", "")
    assert admin_url.startswith(f"mysql+pymysql://{ADMIN_DB_USER}:"), (
        f"{ADMIN_SERVICE} prod DB_URL does not use the scoped user {ADMIN_DB_USER}: {admin_url}"
    )
    assert "root:" not in admin_url, f"{ADMIN_SERVICE} prod DB_URL still connects as root"

    # Regression (2026-10-16 deploy-day incident): the prod DB_URL lines were
    # committed WITHOUT the `@mysql:3306/<db>` host suffix. Compose happily
    # renders a hostless URL and SQLAlchemy crash-loops on it at boot — the
    # rendered-config assertions above cannot catch it (masking), so assert
    # on the RAW overlay text: every scoped DB_URL carries its host part.
    prod_lines = [ln for ln in PROD_COMPOSE.read_text().splitlines() if "DB_URL:" in ln]
    for svc, user in SCOPE_USERS.items():
        schema = user.removeprefix("pagepocket_")
        line = next((ln for ln in prod_lines if f"pagepocket_{schema}:" in ln), "")
        assert f"@mysql:3306/{schema}_db" in line, (
            f"{svc} prod DB_URL lost its @mysql:3306/{schema}_db host part — "
            "SQLAlchemy would crash-loop on a hostless URL: " + line.strip()
        )
    admin_line = next((ln for ln in prod_lines if f"{ADMIN_DB_USER}:" in ln), "")
    assert "@mysql:3306/auth_db" in admin_line, (
        f"{ADMIN_SERVICE} prod DB_URL lost its @mysql:3306/auth_db host part — "
        "SQLAlchemy would crash-loop on a hostless URL: " + admin_line.strip()
    )

    # 5.11: loopback-only. Only the gateway (8090, for the web app) and the
    # admin-service (8091, for admin.pagepocket.app's nginx vhost) publish
    # anything in prod — both loopback-only.
    published = _published_ports(cfg)
    assert set(published) == {"api-gateway", ADMIN_SERVICE}, (
        f"prod overlay must leave only the gateway and {ADMIN_SERVICE} published, "
        f"got {sorted(published)}"
    )
    for svc in ("api-gateway", ADMIN_SERVICE):
        for p in published[svc]:
            assert p.get("host_ip") == "127.0.0.1"
    assert {str(p["published"]) for p in published["api-gateway"]} == {"8090"}
    assert {str(p["published"]) for p in published[ADMIN_SERVICE]} == {"8091"}

    # 5.10: redis requirepass survived the overlay
    assert "--requirepass" in (cfg["services"]["redis"].get("command") or [])


def test_integration_project_is_isolated(tmp_path: Path) -> None:
    """4.6: the -p pagepocket-it project must own its network + volume names."""
    cfg = _render(tmp_path, BASE_COMPOSE, IT_COMPOSE, project="pagepocket-it")
    nets = cfg.get("networks", {})
    assert nets.get("default", {}).get("name") == "pagepocket-it_default", (
        "integration stack must not share the dev/prod pagepocket_default bridge"
    )
    assert not nets.get("default", {}).get("external", False)
    assert nets.get("monolith", {}).get("name") == "pagepocket-it-monolith"
    vols = cfg.get("volumes", {})
    assert vols.get("mysql_data", {}).get("name") == "pagepocket-it_mysql_data", (
        "integration stack must own a project-prefixed mysql volume so a "
        "`down -v` teardown can never wipe prod pagepocket_mysql_data"
    )


SERVER_OVERLAY = SERVER_DIR / "docker-compose.pagepocket.yml"

_server_compose_present = pytest.mark.skipif(
    not (SERVER_COMPOSE.exists() and SERVER_OVERLAY.exists()),
    reason="server/docker-compose{,.pagepocket}.yml not present",
)


def _render_server(tmp_path: Path, *compose_files: Path) -> dict[str, Any]:
    """Render server compose file(s) with dummy env (df6a887 split)."""
    # server/docker-compose.yml declares `env_file: .env` (gitignored, present
    # on dev/prod hosts but NOT on CI runners) — `docker compose config` fails
    # outright when it's missing, so provision a minimal dummy for the render.
    env_path = SERVER_COMPOSE.parent / ".env"
    created_dummy = False
    if not env_path.exists():
        env_path.write_text(
            "SERVER_HOST=127.0.0.1\n"
            "SERVER_PORT=8000\n"
            "MYSQL_CONNECTION_STRING=mysql+aiomysql://dummy:dummy@db:3306/website_downloader\n"
            "STORAGE_ROOT=/tmp/monolith-contract-probe\n"
        )
        created_dummy = True
    try:
        # server/docker-compose.yml requires ${MYSQL_USER:?} etc. for
        # interpolation; supply dummies via the process env for the render.
        return _render(
            tmp_path,
            *compose_files,
            project="server-contract-probe",
            extra_env={
                "MYSQL_USER": "test",
                "MYSQL_PASSWORD": "test",
                "MYSQL_ROOT_PASSWORD": "test",
            },
        )
    finally:
        if created_dummy:
            env_path.unlink()


@_server_compose_present
def test_monolith_compose_is_confined(tmp_path: Path) -> None:
    """2.17: base + pagepocket overlay (the prod COMPOSE_FILE combination)
    attaches the monolith to the confined network, not pagepocket_default."""
    cfg = _render_server(tmp_path, SERVER_COMPOSE, SERVER_OVERLAY)
    app = cfg["services"]["app"]
    attached = set((app.get("networks") or {}).keys())
    assert "pagepocket-monolith" in attached, (
        "monolith app must attach to pagepocket-monolith (confinement)"
    )
    assert "pagepocket_default" not in attached, (
        "monolith app must NOT sit on pagepocket_default — it would reach "
        "search/library/share again"
    )
    assert "default" in attached, "monolith still needs its own db network"
    ext = cfg.get("networks", {}).get("pagepocket-monolith", {})
    assert ext.get("external") is True, "pagepocket-monolith must be external for server/"


@_server_compose_present
def test_monolith_base_compose_is_standalone(tmp_path: Path) -> None:
    """The base file alone must work on a clean checkout: no pagepocket
    network, no cert mounts, no proto bundle (those live in the overlay)."""
    cfg = _render_server(tmp_path, SERVER_COMPOSE)
    app = cfg["services"]["app"]
    attached = set((app.get("networks") or {}).keys())
    assert "pagepocket-monolith" not in attached
    assert "pagepocket-monolith" not in (cfg.get("networks") or {})
    mounts = json.dumps(app.get("volumes") or [])
    assert "certs" not in mounts and "proto_generated" not in mounts, (
        "base compose must not mount pagepocket certs/proto (overlay's job)"
    )
    assert not app.get("group_add"), "group_add 10002 belongs to the overlay"


def _archive_shutdown_grace_default() -> int:
    """SHUTDOWN_GRACE_SECONDS env default from archive-service/main.py (D9).

    The compose contract test must stay self-contained (CI renders compose
    without a running archive-service), so the in-process SIGTERM drain
    budget is parsed from the entry point's env default — the single source
    of truth for that number.
    """
    source = (
        PAGEPOCKET_DIR / "services" / "archive-service" / "main.py"
    ).read_text(encoding="utf-8")
    match = re.search(r"""SHUTDOWN_GRACE_SECONDS["']\s*,\s*["'](\d+)["']""", source)
    assert match, (
        "archive-service main.py must declare the SHUTDOWN_GRACE_SECONDS env "
        "default (fix-quota-meter-drift D9)"
    )
    return int(match.group(1))


def _compose_duration_seconds(value: str) -> int:
    """Parse a compose-rendered duration ("150s", "2m30s", "1h5m") to seconds.

    ``docker compose config`` normalizes stop_grace_period to its own Go-
    style units, so the contract test must not assume the literal "<n>s"
    written in the overlay.
    """
    match = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m(?!s))?(?:(\d+)s)?(?:(\d+)ms)?", str(value).strip())
    assert match, f"unparseable compose duration: {value!r}"
    hours, minutes, seconds, millis = match.groups()
    return (
        int(hours or 0) * 3600
        + int(minutes or 0) * 60
        + int(seconds or 0)
        + (1 if millis and int(millis) else 0)  # sub-second grace rounds up
    )


def test_archive_service_stop_grace_period_exceeds_shutdown_grace(tmp_path: Path) -> None:
    """D9 (fix-quota-meter-drift): docker's stop_grace_period must sit ABOVE
    the in-process SIGTERM drain budget (SHUTDOWN_GRACE_SECONDS), so the
    SIGKILL never lands mid-drain — an in-flight ingest can always finish (or
    be cut off and released by the shutdown release/boot reclaim) instead of
    being killed with its reservation held."""
    cfg = _render(tmp_path, BASE_COMPOSE, PROD_COMPOSE)
    svc = cfg["services"]["archive-service"]

    period = svc.get("stop_grace_period")
    assert period, (
        "archive-service must declare stop_grace_period in the prod overlay "
        "(fix-quota-meter-drift D9)"
    )

    grace = _archive_shutdown_grace_default()
    seconds = _compose_duration_seconds(period)
    assert seconds > grace, (
        f"archive-service stop_grace_period ({period!r} = {seconds}s) must "
        f"exceed SHUTDOWN_GRACE_SECONDS ({grace}s) so docker never SIGKILLs "
        "mid-drain"
    )
