from __future__ import annotations

import pytest

from jobradar import settings
from jobradar.fetch import accounts
from jobradar.fetch.ledger import Ledger
from jobradar.pipeline import notify


@pytest.fixture
def bd_account(db, monkeypatch):
    """A configured BrightData key whose account API returns `state` (no network)."""
    state: dict = {}
    monkeypatch.setenv("BRIGHTDATA_API_KEY", "test-key")
    monkeypatch.setenv("BRIGHTDATA_ZONE", "z")
    settings.reset_caches()
    monkeypatch.setattr("jobradar.fetch.providers.BrightDataClient.account", lambda self: state)
    monkeypatch.setattr(accounts, "_cache", None)
    return state


def test_brightdata_projection_and_expected_bill(bd_account):
    bd_account.update(balance=25, pending_costs=0,
                      free_tier={"is_enabled": True, "included_credits": 5000, "used_credits": 2341, "left_credits": 2659})
    for _ in range(30):
        Ledger(settings.config()).record("brightdata", "request")
    acc = accounts.brightdata_account()
    assert acc.balance_usd == 25 and acc.left == 2659
    assert acc.app_used == 30 and acc.projected >= 30
    assert acc.expected_bill_usd == 0, "a month well inside the free 5,000 costs nothing"
    assert not acc.warnings


def test_brightdata_warnings_reach_the_daily_digest(bd_account):
    bd_account.update(balance=0, pending_costs=0,
                      free_tier={"is_enabled": True, "included_credits": 5000, "used_credits": 5000, "left_credits": 0})
    acc = accounts.brightdata_account()
    assert any("requests fail" in w for w in acc.warnings)
    assert notify.send_daily_digest() == 0  # no job cards, but the digest still goes out for the warning
    html = sorted(notify.outbox_dir().glob("*-digest.html"))[-1].read_text(encoding="utf-8")
    assert "requests fail" in html


def test_key_without_billing_permission(db, monkeypatch):
    import httpx

    monkeypatch.setenv("BRIGHTDATA_API_KEY", "test-key")
    settings.reset_caches()

    def denied(self):
        req = httpx.Request("GET", "https://api.brightdata.com/customer/balance")
        raise httpx.HTTPStatusError("403", request=req, response=httpx.Response(403, request=req))

    monkeypatch.setattr("jobradar.fetch.providers.BrightDataClient.account", denied)
    acc = accounts.brightdata_account()
    assert "Admin or Finance" in acc.error and not acc.warnings


NOV_10 = __import__("datetime").datetime(2026, 11, 10, 12, 0)


@pytest.fixture
def fixed_pace(monkeypatch):
    """Today is Nov 10 and each provider's recent pace is whatever the test sets (units a day)."""
    pace: dict[str, float] = {}
    monkeypatch.setattr(accounts, "utcnow", lambda: NOV_10)
    monkeypatch.setattr(notify, "utcnow", lambda: NOV_10)
    monkeypatch.setattr(accounts, "recent_daily_rate", lambda provider, days=3: pace.get(provider, 0.0))
    return pace


def test_brightdata_free_requests_running_out_are_emailed_once(bd_account, fixed_pace):
    bd_account.update(balance=25, pending_costs=0,
                      free_tier={"is_enabled": True, "included_credits": 5000, "used_credits": 4700, "left_credits": 300})
    fixed_pace["brightdata"] = 100.0  # 300 free requests left: gone in 3 days
    acc = accounts.brightdata_account()
    assert [r.key for r in acc.runouts] == ["brightdata:free:2026-11"], "balance and caps last past the 1st"
    assert "run out around Nov 13" in acc.runouts[0].message
    assert notify.send_provider_alerts() == 1
    html = sorted(notify.outbox_dir().glob("*-limits.html"))[-1].read_text(encoding="utf-8")
    assert "free requests left this month run out around Nov 13" in html
    assert notify.send_provider_alerts() == 0, "checked within the last 6 hours"
    from jobradar.db.session import session_scope

    with session_scope() as s:
        state = notify.get_state(s, "provider_alerts")
        notify.set_state(s, "provider_alerts", {**state, "checked_at": "2026-11-09T00:00:00"})
    assert notify.send_provider_alerts() == 0, "each limit is announced once per period"
    assert notify.send_provider_alerts(force=True) == 1


def test_app_cap_and_firecrawl_reserve(db, monkeypatch, fixed_pace):
    monkeypatch.setenv("FIRECRAWL_API_KEY", "test-key")
    settings.reset_caches()
    monkeypatch.setattr("jobradar.fetch.providers.FirecrawlClient.credit_usage",
                        lambda self: {"planCredits": 1500, "remainingCredits": 400, "billingPeriodEnd": "2026-11-30T00:00:00Z"})
    fixed_pace["firecrawl"] = 20.0  # 300 usable credits above the 100 reserve: 15 days, still before Nov 30
    acc = accounts.firecrawl_account()
    assert [r.key for r in acc.runouts] == ["firecrawl:reserve:2026-11-30"] and "Nov 25" in acc.runouts[0].message
    assert notify.send_provider_alerts() == 0, "15 days away: not within 5 days yet"
    fixed_pace["firecrawl"] = 100.0
    assert notify.send_provider_alerts(force=True) == 1


def test_brightdata_app_cap_runouts(bd_account, fixed_pace):
    bd_account.update(balance=25, pending_costs=0, free_tier={"is_enabled": False})
    Ledger(settings.config()).record("brightdata", "request", units=3900)  # cap 5000 by default; careers stop at 4000
    fixed_pace["brightdata"] = 100.0
    acc = accounts.brightdata_account()
    assert [r.key for r in acc.runouts] == ["brightdata:soft:2026-11", "brightdata:cap:2026-11"]
    assert "careers pages and discovery pause" in acc.runouts[0].message and "Nov 11" in acc.runouts[0].message
    assert "Nov 21" in acc.runouts[1].message
    fixed_pace["brightdata"] = 50.0
    assert [r.key for r in accounts.brightdata_account().runouts] == ["brightdata:soft:2026-11"], \
        "the cap is 22 days away at this pace: after the Dec 1 reset"
