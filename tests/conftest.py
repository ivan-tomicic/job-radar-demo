from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest

from jobradar.fetch.types import FetchResult

FIXTURES = Path(__file__).parent / "fixtures"


def fixture_text(rel: str) -> str:
    return (FIXTURES / rel).read_text(encoding="utf-8")


class FakeRouter:
    """Stands in for FetchRouter: maps URL regexes to fixture files (or callables). Counts calls."""

    def __init__(self, routes: dict[str, str | Callable[[str], str]] | None = None, *, use_ledger: bool = False):
        self.routes = routes or {}
        self.calls: list[str] = []
        self.use_ledger = use_ledger

    def get(self, url: str, **kw) -> FetchResult:
        self.calls.append(url)
        if self.use_ledger:  # like the real router: writes usage rows from its own DB session mid-run
            from jobradar.fetch.ledger import Ledger
            from jobradar.settings import config

            Ledger(config()).record("brightdata", "request", url=url, purpose=kw.get("purpose"))
        for pattern, target in self.routes.items():
            if re.search(pattern, url):
                text = target(url) if callable(target) else fixture_text(target)
                return FetchResult(url=url, provider="fake", status=200, text=text)
        return FetchResult(url=url, provider="fake", status=404, text="")


SECRET_ENV = ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM", "ALERT_EMAIL_TO", "GMAIL_ADDRESS",
              "GMAIL_APP_PASSWORD", "BRIGHTDATA_API_KEY", "BRIGHTDATA_ZONE", "FIRECRAWL_API_KEY", "ANTHROPIC_API_KEY",
              "SUDREG_CLIENT_ID", "SUDREG_CLIENT_SECRET")


@pytest.fixture(autouse=True)
def _isolate_from_real_config(tmp_path, monkeypatch):
    """Tests never read the real .env and can never send email or hit providers with real keys."""
    from jobradar import settings

    monkeypatch.setenv("JOBRADAR_ENV_FILE", str(tmp_path / "no.env"))
    for k in SECRET_ENV:
        monkeypatch.delenv(k, raising=False)

    def _no_smtp(*a, **kw):
        raise AssertionError("tests must not open SMTP connections")

    monkeypatch.setattr("smtplib.SMTP_SSL", _no_smtp)
    monkeypatch.setattr("smtplib.SMTP", _no_smtp)
    settings.reset_caches()
    yield
    settings.reset_caches()


@pytest.fixture
def fake_router():
    return FakeRouter


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A fresh migrated SQLite DB + data dir for one test."""
    from jobradar import settings
    from jobradar.db import session as dbs

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("JOBRADAR_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("JOBRADAR_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.setenv("JOBRADAR_PROFILE", str(tmp_path / "profile.yaml"))
    for k in ("BRIGHTDATA_API_KEY", "BRIGHTDATA_ZONE", "FIRECRAWL_API_KEY", "SMTP_HOST"):
        monkeypatch.delenv(k, raising=False)
    settings.reset_caches()
    dbs.reset_engine_cache()
    dbs.migrate()
    yield dbs
    dbs.reset_engine_cache()
    settings.reset_caches()


def load_json(rel: str):
    return json.loads(fixture_text(rel))
