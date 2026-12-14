from __future__ import annotations

from datetime import timedelta

import pytest

from jobradar import settings
from jobradar.fetch import accounts
from jobradar.fetch.ledger import Ledger
from jobradar.fetch.types import BudgetExceeded


def _unreadable() -> float:
    raise RuntimeError("Firecrawl API down")


def test_firecrawl_runs_down_to_the_reserve_then_stops(db):
    ledger = Ledger(settings.config(), firecrawl_credits_left=lambda: 103)
    ledger.ensure("firecrawl", 1.0, priority=40)  # 103 left on the account
    for _ in range(3):
        ledger.record("firecrawl", "scrape")  # spent since the reading: 100 left
    with pytest.raises(BudgetExceeded, match="100 credits left"):
        ledger.ensure("firecrawl", 1.0, priority=40)


def test_firecrawl_reserve_replaces_the_monthly_cap(db):
    cfg = settings.config()
    cfg.budgets.firecrawl_monthly_credits = 10
    ledger = Ledger(cfg, firecrawl_credits_left=lambda: 500)
    for _ in range(50):
        ledger.record("firecrawl", "scrape")  # far past the old cap and its 80% soft limit for careers pages...
    ledger.ensure("firecrawl", 1.0, priority=40)  # ...but the account still has 500 credits, so careers pages may go on


def test_firecrawl_falls_back_to_the_monthly_cap_when_the_account_cant_be_read(db):
    cfg = settings.config()
    cfg.budgets.firecrawl_monthly_credits = 10
    ledger = Ledger(cfg, firecrawl_credits_left=_unreadable)
    for _ in range(8):
        ledger.record("firecrawl", "scrape")
    with pytest.raises(BudgetExceeded, match="soft budget"):
        ledger.ensure("firecrawl", 1.0, priority=40)


def test_reserve_zero_keeps_the_monthly_cap(db):
    cfg = settings.config()
    cfg.budgets.firecrawl_reserve_credits = 0
    cfg.budgets.firecrawl_monthly_credits = 10

    def never() -> float:
        raise AssertionError("the account must not be read when the reserve is off")

    ledger = Ledger(cfg, firecrawl_credits_left=never)
    for _ in range(8):
        ledger.record("firecrawl", "scrape")
    with pytest.raises(BudgetExceeded, match="soft budget"):
        ledger.ensure("firecrawl", 1.0, priority=40)
    ledger.ensure("firecrawl", 1.0, priority=90)  # the job boards may still use the whole cap


def test_firecrawl_account_projects_to_the_reserve(db, monkeypatch):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-key")
    settings.reset_caches()
    monkeypatch.setattr("jobradar.fetch.providers.FirecrawlClient.credit_usage",
                        lambda self: {"planCredits": 1500, "remainingCredits": 589, "billingPeriodEnd": "2099-01-01T00:00:00Z"})
    # The projection stops at the end of the month: pretend 20 days are left (near month-end this test used to fail).
    monkeypatch.setattr(accounts, "_month_end", lambda now: now + timedelta(days=20))
    Ledger(settings.config()).record("firecrawl", "scrape", units=300)  # a fast pace: 300 credits today
    acc = accounts.firecrawl_account()
    assert acc.reserve == 100 and acc.left == 589
    assert acc.projected == 300 + 489, "the app can still spend what's left above the reserve, not more"
    assert any("100-credit reserve" in w for w in acc.warnings)
    assert "the app stops at 100 left" in accounts.describe(acc)[0]
