from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from jobradar import settings
from jobradar.db.models import ProviderUsage
from jobradar.db.session import session_scope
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


NOV_10 = datetime(2026, 11, 10, 12, 0)
USED_UP = {"is_enabled": True, "included_credits": 0, "used_credits": 0, "left_credits": 0}  # what BrightData says then


@pytest.fixture
def fixed_pace(monkeypatch):
    """Today is Nov 10 and each provider's recent pace is whatever the test sets (units a day)."""
    pace: dict[str, float] = {}
    monkeypatch.setattr(accounts, "utcnow", lambda: NOV_10)
    monkeypatch.setattr(notify, "utcnow", lambda: NOV_10)
    monkeypatch.setattr(accounts, "recent_daily_rate", lambda provider, days=3: pace.get(provider, 0.0))
    monkeypatch.setattr(accounts, "brightdata_pace", lambda now: {"Job Radar": pace.get("brightdata", 0.0)})
    return pace


def state() -> dict:
    with session_scope() as s:
        return notify.get_state(s, "provider_alerts")


def six_hours_later() -> None:
    kept = {**state(), "checked_at": "2026-11-09T00:00:00"}
    with session_scope() as s:
        notify.set_state(s, "provider_alerts", kept)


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
    six_hours_later()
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
    bd_account.update(balance=1000, pending_costs=0, free_tier={"is_enabled": False})  # lasts for years
    Ledger(settings.config()).record("brightdata", "request", units=3900)  # cap 5000 by default; careers stop at 4000
    fixed_pace["brightdata"] = 100.0
    acc = accounts.brightdata_account()
    assert [r.key for r in acc.runouts] == ["brightdata:soft:2026-11", "brightdata:cap:2026-11"]
    assert "careers pages and discovery pause" in acc.runouts[0].message and "Nov 11" in acc.runouts[0].message
    assert "Nov 21" in acc.runouts[1].message
    fixed_pace["brightdata"] = 50.0
    assert [r.key for r in accounts.brightdata_account().runouts] == ["brightdata:soft:2026-11"], \
        "the cap is 22 days away at this pace: after the Dec 1 reset"


def test_the_balance_lasts_until_money_and_free_requests_are_used_up():
    end = lambda pace, usd, free_left=0, free_monthly=5000: accounts.balance_end(NOV_10, pace, usd, 1.5, free_left, free_monthly)  # noqa: E731
    assert end(100, 1.5) == NOV_10 + timedelta(days=10), "1,000 requests"
    assert end(100, 1.5, free_left=500) == NOV_10 + timedelta(days=15)
    # 20.5 days to Dec 1 take 20,500 of the 25,000 that $37.50 pays for; December's 5,000 free ones go first
    assert end(1000, 37.5) == datetime(2026, 12, 10, 12, 0)
    assert end(1000, 37.5, free_monthly=0) == datetime(2026, 12, 5, 12, 0)
    assert end(200, 0) == end(200, -3) == NOV_10, "nothing left"
    assert end(100, 5) is None, "$5 is enough for November, and every later month is within the free requests"
    assert end(0, 0) is None


@pytest.fixture
def other_app(tmp_path, monkeypatch):
    """Another app on the same BrightData account, with its own `usage` table."""
    path = tmp_path / "other app" / "other.db"
    path.parent.mkdir()
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE usage (id INTEGER PRIMARY KEY, ts DATETIME, units INTEGER, url TEXT)")
    monkeypatch.setattr(settings.config().budgets, "brightdata_shared_with", {"Other App": str(path)})
    yield db
    db.close()


def test_every_app_on_the_account_counts(bd_account, other_app):
    bd_account.update(balance=14, pending_costs=1, free_tier=USED_UP)
    now = accounts.utcnow()
    with session_scope() as s:
        for days, units in ((9, 5000), (6, 900), (1, 500)):
            s.add(ProviderUsage(provider="brightdata", operation="request", units=units, ts=now - timedelta(days=days)))
        s.add(ProviderUsage(provider="firecrawl", operation="scrape", units=70, ts=now - timedelta(days=1)))
    other_app.executemany("INSERT INTO usage (ts, units) VALUES (?, ?)", [
        (str(now - timedelta(days=8)), 7000), (str(now - timedelta(days=6)), 600), (str(now - timedelta(hours=1)), 100)])
    other_app.commit()
    acc = accounts.brightdata_account()
    assert acc.pace == {"Job Radar": 200, "Other App": 100}, "only the last 7 days, whichever day the requests were made"
    assert acc.pace_text == "300 requests a day (Job Radar 200, Other App 100)"
    assert abs(acc.empty_on - accounts.balance_end(now, 300, 6.5, 1.5, 0, 5000)) < timedelta(minutes=1)
    lines = "\n".join(accounts.describe(acc))
    assert "$14.00" in lines and "$6.50 is left to spend" in lines and "300 requests a day" in lines


def test_a_new_app_isnt_averaged_over_days_before_it_existed(db):
    now = accounts.utcnow()
    with session_scope() as s:
        s.add(ProviderUsage(provider="brightdata", operation="request", units=400, ts=now - timedelta(days=2)))
    assert accounts.brightdata_pace(now) == {"Job Radar": 200}


def test_an_app_whose_requests_cant_be_read_is_said(bd_account, monkeypatch, tmp_path):
    bd_account.update(balance=25, pending_costs=0, free_tier=USED_UP)
    missing = tmp_path / "moved.db"
    monkeypatch.setattr(settings.config().budgets, "brightdata_shared_with", {"Other App": str(missing)})
    Ledger(settings.config()).record("brightdata", "request", units=100)
    acc = accounts.brightdata_account()
    assert acc.pace == {"Job Radar": 100, "Other App": None} and acc.pace_text == "100 requests a day (Job Radar 100)"
    assert any("Other App's requests can't be read" in w and str(missing) in w for w in acc.warnings)
    assert not missing.exists(), "reading never creates a database"


@pytest.fixture
def no_cap(monkeypatch):
    """Only the balance matters: the app's own monthly cap, a limit with its own email, is off."""
    monkeypatch.setattr(settings.config().budgets, "brightdata_monthly_requests", 0)


@pytest.fixture
def check(bd_account):
    """The next check, with this balance shown: how many limits it emails"""
    def run(shown: float) -> int:
        bd_account["balance"] = shown
        six_hours_later()
        return notify.send_provider_alerts()
    return run


def test_a_low_balance_is_emailed_once_until_funds_are_added(bd_account, fixed_pace, no_cap, check):
    fixed_pace["brightdata"] = 1000.0  # $1.50 a day
    bd_account.update(balance=20, pending_costs=5, free_tier=USED_UP)  # $7.50 of the balance is the free requests' price
    assert notify.send_provider_alerts() == 0, "$12.50: more than 8 days"
    assert check(18.1) == 0
    assert check(18) == 1, "$10.50: 7 days"
    with session_scope() as s:
        from jobradar.db.models import Notification

        assert s.query(Notification).one().subject == "[Job Radar] BrightData balance: about 7 days left"
    html = sorted(notify.outbox_dir().glob("*-limits.html"))[-1].read_text(encoding="utf-8")
    assert "lasts about 7 more days, until around Nov 17" in html and "$10.50 is left to spend" in html and "shows $18.00" in html
    assert check(17) == 0, "announced"
    fixed_pace["brightdata"] = 650.0
    assert check(17) == 0, "9.7 days: only the pace went down"
    fixed_pace["brightdata"] = 1000.0
    assert check(17) == 0, "and up again: that was announced"
    assert check(19) == 0, "$2 added: it lasts 7.7 days"
    assert check(18) == 1, "low again, though it never lasted much longer than 7 days"
    assert check(38) == 0, "$20 added"
    assert check(17) == 1, "low again"


def test_an_old_announcement_is_forgotten_when_it_lasts_longer(bd_account, fixed_pace, no_cap, check):
    bd_account.update(pending_costs=0, free_tier=USED_UP)
    fixed_pace["brightdata"] = 1000.0
    assert check(17) == 1
    kept = {**state(), "sent": {"brightdata:balance": "2026-11-03T00:00:00"}}
    with session_scope() as s:
        notify.set_state(s, "provider_alerts", kept)
    assert check(17) == 0, "a week ago, and still low"
    fixed_pace["brightdata"] = 100.0
    assert check(17) == 0
    fixed_pace["brightdata"] = 1000.0
    assert check(17) == 1


def test_the_new_months_free_requests_arent_added_funds(bd_account, fixed_pace, no_cap, check, monkeypatch):
    for m in (accounts, notify):
        monkeypatch.setattr(m, "utcnow", lambda: datetime(2026, 11, 24, 12, 0))
    bd_account.update(pending_costs=0, free_tier=USED_UP)
    fixed_pace["brightdata"] = 1000.0
    assert check(17.2) == 1, "$9.70: used up an hour before December"
    fixed_pace["brightdata"] = 990.0
    assert check(17.2) == 0 and accounts.brightdata_account().empty_on > datetime(2026, 12, 5), "with December's 5,000"
    fixed_pace["brightdata"] = 1000.0
    assert check(15.7) == 0, "announced before"


def test_the_balance_isnt_judged_without_the_free_requests(bd_account, fixed_pace, no_cap, check):
    bd_account.update(pending_costs=0, free_tier=USED_UP)
    fixed_pace["brightdata"] = 1000.0
    assert check(17) == 1
    known = state()["brightdata"]
    bd_account["free_tier"] = {}  # BrightData didn't answer that one
    assert check(17) == 0 and "can't be read" in accounts.brightdata_account().error
    assert state()["brightdata"] == known, "the last estimate stays"
    bd_account["free_tier"] = USED_UP
    assert check(17) == 0, "and so does the announcement"


def test_the_first_hours_of_a_month_wait(bd_account, fixed_pace, no_cap, check, monkeypatch):
    fixed_pace["brightdata"] = 1000.0
    bd_account.update(pending_costs=20, free_tier=USED_UP)  # still November's numbers
    for hour, emails in ((1, 0), (3, 1)):
        for m in (accounts, notify):
            monkeypatch.setattr(m, "utcnow", lambda hour=hour: datetime(2026, 12, 1, hour, 0))
        assert check(12) == emails


def test_a_balance_that_ends_after_the_1st_is_announced_before_it(bd_account, fixed_pace, no_cap, monkeypatch):
    nov_28 = datetime(2026, 11, 28, 12, 0)
    monkeypatch.setattr(accounts, "utcnow", lambda: nov_28)
    monkeypatch.setattr(notify, "utcnow", lambda: nov_28)
    bd_account.update(balance=7.5, pending_costs=0, free_tier={"is_enabled": False})
    fixed_pace["brightdata"] = 1000.0
    acc = accounts.brightdata_account()
    assert acc.empty_on == datetime(2026, 12, 3, 12, 0) and acc.lasts == "until about Dec 03 (5 days)"
    assert notify.send_provider_alerts() == 1
    assert acc.warnings == [acc.runouts[-1].message], "it is also on the Usage page and in the daily digest"


def test_nothing_really_left(bd_account, fixed_pace):
    fixed_pace["brightdata"] = 100.0
    bd_account.update(balance=5, pending_costs=9, free_tier=USED_UP)
    [warning] = accounts.brightdata_account().warnings
    assert "the balance is used up. $0.00 is left to spend (BrightData shows $5.00, but $7.50 of it" in warning
    fixed_pace["brightdata"] = 0.0  # nothing has got through for a week
    acc = accounts.brightdata_account()
    assert acc.lasts == "0 days: it is used up" and acc.warnings == ["BrightData balance is low: $0.00."]
    assert "so $0.00 is left to spend" in "\n".join(accounts.describe(acc))
    fixed_pace["brightdata"] = 1000.0
    bd_account["balance"] = 7.9
    assert "the balance runs out today. $0.40 is left to spend" in accounts.brightdata_account().warnings[0]


def test_the_estimate_is_kept_for_other_apps(bd_account, fixed_pace, no_cap, check):
    """An app on the same account can read these from the database."""
    bd_account.update(pending_costs=0, free_tier=USED_UP)
    fixed_pace["brightdata"] = 1000.0
    check(37.5)
    kept = state()["brightdata"]
    # $30 pays for 20,000 requests, half a day less than November; December's 5,000 free ones don't come into it
    assert kept == {"at": NOV_10.isoformat(), "spendable_usd": 30.0, "held_usd": 7.5, "pace": {"Job Radar": 1000.0},
                    "empty_on": "2026-11-30T12:00:00"}
