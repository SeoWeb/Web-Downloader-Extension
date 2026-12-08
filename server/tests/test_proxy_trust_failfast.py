"""harden-login-security 3.4: production + TRUST_PROXY=false must refuse to boot."""

import inspect

import pytest

from app.config import settings
from app.main import check_proxy_trust, lifespan


def test_production_without_trust_proxy_raises(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "trust_proxy", False)
    with pytest.raises(RuntimeError, match="TRUST_PROXY"):
        check_proxy_trust()


def test_development_without_trust_proxy_starts(monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "trust_proxy", False)
    check_proxy_trust()


def test_production_with_trust_proxy_ok(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "trust_proxy", True)
    check_proxy_trust()


def test_lifespan_invokes_the_guard():
    assert "check_proxy_trust()" in inspect.getsource(lifespan)
