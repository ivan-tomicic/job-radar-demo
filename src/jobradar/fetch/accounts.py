"""Live provider account state and this month's outlook.

BrightData: prepaid balance and the monthly free tier (5,000 requests, resets on the 1st), read with an Admin or
Finance key. Other apps may spend the same balance (budgets.brightdata_shared_with), so how long it lasts is worked out
from the requests of all of them. Firecrawl: plan credits left until the billing period ends. Both are combined with the
app's own ledger to project the month at the recent pace (never beyond the app's caps) and to raise warnings worth an
email.
"""

from __future__ import annotations

import calendar
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from sqlalchemy import func, select

from jobradar.db.models import ProviderUsage
from jobradar.db.session import session_scope
from jobradar.settings import config, env
from jobradar.util import utcnow

log = logging.getLogger(__name__)

FREE_REQUESTS = 5000  # BrightData's free requests a month; they renew on the 1st, unless the account is suspended
DAY = timedelta(days=1)


@dataclass
class Runout:
    """A limit the app hits before it resets, at the recent pace."""

    key: str  # e.g. "firecrawl:reserve:2026-11-30": the event within its period, so it's announced once
    when: datetime
    message: str
    within: float  # days before it that it's worth an email; 0 = never


@dataclass
class Account:
    provider: str
    error: str | None = None
    balance_usd: float | None = None  # BrightData prepaid funds
    pending_usd: float | None = None  # BrightData's paid requests this month: already taken off the balance
    spendable_usd: float | None = None  # what the balance can still pay for (see brightdata_account)
    pace: dict[str, float | None] = field(default_factory=dict)  # BrightData requests a day, the last 7 days, by app
    empty_on: datetime | None = None  # when the balance is used up at that pace; None = not within a year
    included: float | None = None  # BrightData free-tier requests / Firecrawl plan credits this period
    used: float | None = None
    left: float | None = None
    period_end: str | None = None  # Firecrawl billing period end (BrightData's free tier resets on the 1st)
    app_used: float = 0.0  # the app's ledger, this calendar month
    app_cap: float = 0.0
    reserve: float = 0.0  # Firecrawl: the app stops using it at this many credits left (0 = it uses app_cap)
    projected: float | None = None  # the app's month total at the recent pace, capped by app_cap / the reserve
    cap_day: str | None = None  # when the app reaches its cap (or the reserve) at that pace, if this month
    expected_bill_usd: float | None = None  # BrightData only; Firecrawl's plan is prepaid
    rate: float = 0.0  # units a day, recent pace
    warnings: list[str] = field(default_factory=list)
    runouts: list[Runout] = field(default_factory=list)  # limits reached before they reset, soonest first

    @property
    def pace_text(self) -> str:
        """'669 requests a day (Job Radar 381, My other app 288)'"""
        known = {name: n for name, n in self.pace.items() if n is not None}
        apps = ", ".join(f"{name} {n:.0f}" for name, n in known.items())
        return f"{sum(known.values()):.0f} requests a day" + (f" ({apps})" if len(self.pace) > 1 else "")

    @property
    def lasts(self) -> str:
        """How long the balance lasts: 'until about Jan 18 (7 days)'"""
        if self.spendable_usd <= 0 and not self.left:
            return "0 days: it is used up"
        if self.empty_on is None:
            return "over a year"
        days = round((self.empty_on - utcnow()) / DAY)
        return f"until about {self.empty_on:%b %d} ({days} day{'s' if days != 1 else ''})"

    def add_runout(self, kind: str, units_left: float, resets: datetime, period: str, text, rate: float | None = None) -> None:
        """Record a limit `units_left` away if the recent pace (the app's own, unless another `rate` is given) reaches it
        before `resets`; `text(when)` says what happens then."""
        rate = self.rate if rate is None else rate
        if rate <= 0 or units_left <= 0:
            return
        when = utcnow() + timedelta(days=units_left / rate)
        if when < resets:
            self.runouts.append(Runout(f"{self.provider}:{kind}:{period}", when, text(f"{when:%b %d}"),
                                       config().budgets.runout_alert_days))
            self.runouts.sort(key=lambda r: r.when)


def _next_month(now: datetime) -> datetime:
    return (now.replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=32)).replace(day=1)


def recent_daily_rate(provider: str, days: int = 3) -> float:
    since = utcnow() - timedelta(days=days)
    with session_scope() as s:
        units, first = s.execute(
            select(func.coalesce(func.sum(ProviderUsage.units), 0.0), func.min(ProviderUsage.ts))
            .where(ProviderUsage.provider == provider, ProviderUsage.ts >= since)
        ).one()
    if not units or first is None:
        return 0.0
    return float(units) / max((utcnow() - first).total_seconds() / 86400, 1.0)


def _units_in(database: str, since: datetime) -> float | None:
    """What another app on the BrightData account used since then, from its own database; None = it can't be read."""
    try:
        db = sqlite3.connect(f"{Path(database).resolve().as_uri()}?mode=ro", uri=True, timeout=10)
        try:
            return float(db.execute("SELECT COALESCE(SUM(units), 0) FROM usage WHERE ts >= ?", (since.isoformat(" "),)).fetchone()[0])
        finally:
            db.close()
    except sqlite3.Error as ex:
        log.warning("can't read the BrightData usage in %s: %s", database, ex)
        return None


def brightdata_pace(now: datetime, days: int = 7) -> dict[str, float | None]:
    """Requests a day of every app on the BrightData account over the last week (or since this app's first request)."""
    since = now - timedelta(days=days)
    mine = ProviderUsage.provider == "brightdata"
    with session_scope() as s:
        first = s.scalar(select(func.min(ProviderUsage.ts)).where(mine))
        units = s.scalar(select(func.coalesce(func.sum(ProviderUsage.units), 0.0)).where(mine, ProviderUsage.ts >= since))
    span = min(max((now - first) / DAY, 1.0), days) if first else days
    used = {"Job Radar": float(units), **{name: _units_in(db, since) for name, db in config().budgets.brightdata_shared_with.items()}}
    return {name: None if n is None else n / span for name, n in used.items()}


def balance_end(now: datetime, pace: float, usd: float, price_per_1k: float, free_left: float, free_monthly: float) -> datetime | None:
    """When the money is used up at this many requests a day. Each month's free requests go first."""
    paid = max(usd, 0.0) / price_per_1k * 1000  # the requests it can pay for
    at, free = now, free_left
    while pace > 0 and at < now + 366 * DAY:
        month_end = _next_month(at)
        need = pace * ((month_end - at) / DAY)
        if need >= free + paid:
            return at + (free + paid) / pace * DAY
        paid -= max(need - free, 0.0)
        at, free = month_end, free_monthly
    return None


def _month_end(now: datetime) -> datetime:
    return now.replace(day=calendar.monthrange(now.year, now.month)[1], hour=23, minute=59, second=59, microsecond=0)


def _project(acc: Account, rate: float, now: datetime) -> None:
    """Fill projected / cap_day from the app's ledger usage, recent pace and cap."""
    days_left = max((_month_end(now) - now).total_seconds() / 86400, 0.0)
    acc.projected = acc.app_used + rate * days_left
    if acc.app_cap and acc.projected >= acc.app_cap:
        acc.projected = acc.app_cap
        if rate > 0:
            acc.cap_day = (now + timedelta(days=max(acc.app_cap - acc.app_used, 0) / rate)).strftime("%b %d")


def _ledger_month(provider: str) -> float:
    from jobradar.fetch.ledger import Ledger

    return Ledger(config()).month_usage(provider)


def brightdata_account() -> Account | None:
    e, b = env(), config().budgets
    if not e.brightdata_api_key:
        return None
    acc = Account("brightdata", app_used=_ledger_month("brightdata"), app_cap=float(b.brightdata_monthly_requests))
    try:
        from jobradar.fetch.providers import BrightDataClient

        data = BrightDataClient(e.brightdata_api_key, e.brightdata_zone or "").account()
    except httpx.HTTPStatusError as ex:
        code = ex.response.status_code
        acc.error = "the API key can't read billing (needs Admin or Finance permission)" if code in (401, 403) else f"HTTP {code}"
        return acc
    except httpx.HTTPError as ex:
        acc.error = f"unreachable: {str(ex)[:100]}"
        return acc
    ft = data.get("free_tier") or {}
    if "is_enabled" not in ft:  # that call failed: without the free requests nobody can say how long the balance lasts
        acc.error = "the free requests can't be read"
        return acc
    acc.balance_usd = float(data.get("balance") or 0)
    acc.pending_usd = float(data.get("pending_costs") or 0)
    if ft["is_enabled"]:
        acc.included = float(ft.get("included_credits") or 0)
        acc.used = float(ft.get("used_credits") or 0)
        acc.left = float(ft.get("left_credits") or 0)
    now, price = utcnow(), b.brightdata_price_per_1k / 1000
    acc.rate = recent_daily_rate("brightdata")
    _project(acc, acc.rate, now)
    # The balance and the free requests belong to all apps on the account.
    acc.pace = brightdata_pace(now)
    pace = sum(v or 0.0 for v in acc.pace.values())
    # Once the month's free requests are used up (none "included" any more), the balance BrightData shows has their price
    # in it, and the invoice on the 1st takes it back: it charges for all of the month's requests, not only the ones that
    # weren't free. So that part can't pay for anything.
    held = FREE_REQUESTS * price if ft.get("is_enabled") and not acc.included else 0.0
    acc.spendable_usd = acc.balance_usd - held
    acc.empty_on = balance_end(now, pace, acc.spendable_usd, b.brightdata_price_per_1k, acc.left or 0.0,
                               FREE_REQUESTS if ft.get("is_enabled") else 0.0)
    resets, period = _next_month(now), f"{now:%Y-%m}"  # the free tier and the app's monthly cap reset on the 1st
    acc.expected_bill_usd = round(acc.pending_usd + max(0.0, pace * ((resets - now) / DAY) - (acc.left or 0.0)) * price, 2)
    if acc.left:
        acc.add_runout("free", acc.left, resets, period, lambda when: (
            f"BrightData: the {acc.left:.0f} free requests left this month run out around {when}; after that each "
            f"1,000 requests cost ${b.brightdata_price_per_1k:.2f} from your balance (${acc.balance_usd:.2f})."), rate=pace)
    soft = acc.app_cap * b.soft_limit_ratio
    acc.add_runout("soft", soft - acc.app_used, resets, period, lambda when: (
        f"BrightData: the app reaches {soft:.0f} requests this month ({b.soft_limit_ratio:.0%} of its cap) around "
        f"{when}; careers pages and discovery pause until the 1st (budgets.brightdata_monthly_requests)."))
    acc.add_runout("cap", acc.app_cap - acc.app_used, resets, period, lambda when: (
        f"BrightData: the app reaches its monthly cap of {acc.app_cap:.0f} requests around {when}; all scraping "
        "stops until the 1st (budgets.brightdata_monthly_requests)."))
    if acc.empty_on:
        left = (acc.empty_on - now) / DAY
        text = "BrightData: the balance " + (
            f"lasts about {left:.0f} more day{'s' if round(left) != 1 else ''}, until around {acc.empty_on:%b %d}." if round(left)
            else "runs out today." if left > 0 else "is used up.")
        text += (f" ${max(acc.spendable_usd, 0):.2f} is left to spend" + (
            f" (BrightData shows ${acc.balance_usd:.2f}, but ${held:.2f} of it goes on the 1st for this month's free requests)" if held else "")
            + f". The last 7 days took {acc.pace_text}. When it's used up, BrightData suspends the account until you add funds. "
            f"A month at this pace costs about ${max(pace * 30 - (FREE_REQUESTS if ft.get('is_enabled') else 0), 0) * price:.0f}.")
        acc.runouts.append(Runout("brightdata:balance", acc.empty_on, text, b.balance_alert_days))
        acc.runouts.sort(key=lambda r: r.when)
        if left <= b.balance_alert_days:
            acc.warnings.append(text)
    if not acc.warnings and not acc.left and acc.balance_usd <= 0:
        acc.warnings.append("BrightData: the balance is $0 and there are no free requests left, so requests fail until you add funds.")
    elif not acc.warnings and acc.spendable_usd < b.brightdata_low_balance_usd:
        acc.warnings.append(f"BrightData balance is low: ${max(acc.spendable_usd, 0):.2f}.")
    for name, n in acc.pace.items():
        if n is None:
            acc.warnings.append(f"BrightData: {name}'s requests can't be read from {b.brightdata_shared_with[name]}, so the balance "
                                "may not last as long as estimated (budgets.brightdata_shared_with).")
    return acc


def firecrawl_account() -> Account | None:
    e, b = env(), config().budgets
    if not e.firecrawl_api_key:
        return None
    reserve = float(b.firecrawl_reserve_credits)
    acc = Account("firecrawl", app_used=_ledger_month("firecrawl"), reserve=reserve,
                  app_cap=0.0 if reserve else float(b.firecrawl_monthly_credits))
    try:
        from jobradar.fetch.providers import FirecrawlClient

        data = FirecrawlClient(e.firecrawl_api_key).credit_usage()
    except httpx.HTTPError as ex:
        acc.error = f"unreachable: {str(ex)[:100]}"
        return acc
    acc.included = float(data.get("planCredits") or 0)
    acc.left = float(data.get("remainingCredits") or 0)
    acc.used = acc.included - acc.left
    acc.period_end = str(data.get("billingPeriodEnd") or "")[:10] or None
    now = utcnow()
    rate = acc.rate = recent_daily_rate("firecrawl")
    _project(acc, rate, now)
    try:
        renews = datetime.fromisoformat(acc.period_end) if acc.period_end else _next_month(now)
    except ValueError:
        renews = _next_month(now)
    period = acc.period_end or f"{now:%Y-%m}"
    if reserve:
        acc.add_runout("reserve", acc.left - reserve, renews, period, lambda when: (
            f"Firecrawl: {acc.left:.0f} credits left; around {when} the app reaches its {reserve:.0f}-credit reserve "
            f"and stops using Firecrawl (careers pages that need it pause) until the plan renews on {period}."))
    else:
        acc.add_runout("credits", acc.left, renews, period, lambda when: (
            f"Firecrawl: the {acc.left:.0f} plan credits left run out around {when}, before the plan renews on {period}."))
        soft = acc.app_cap * b.soft_limit_ratio
        acc.add_runout("soft", soft - acc.app_used, renews, period, lambda when: (
            f"Firecrawl: the app reaches {soft:.0f} credits this month ({b.soft_limit_ratio:.0%} of its cap) around "
            f"{when}; careers pages and discovery stop using it (budgets.firecrawl_monthly_credits)."))
    if reserve:
        usable = max(acc.left - reserve, 0.0)  # what the app may still spend before it stops at the reserve
        if acc.projected is not None and acc.projected > acc.app_used + usable:
            acc.projected = acc.app_used + usable
            if rate > 0:
                acc.cap_day = (now + timedelta(days=usable / rate)).strftime("%b %d")
        if acc.period_end and rate > 0:
            stop_on = now + timedelta(days=usable / rate)
            if stop_on.strftime("%Y-%m-%d") < acc.period_end:
                acc.warnings.append(f"Firecrawl: {acc.left:.0f} credits left; at the recent pace the app reaches its "
                                    f"{reserve:.0f}-credit reserve around {stop_on:%b %d} and stops using Firecrawl "
                                    f"until the plan renews on {acc.period_end}.")
        return acc
    room = max(acc.app_cap - acc.app_used, 0) if acc.app_cap else float("inf")
    if acc.period_end and rate > 0 and acc.left < min(room, rate * 31):
        out_on = now + timedelta(days=acc.left / rate)
        if out_on.strftime("%Y-%m-%d") < acc.period_end:
            acc.warnings.append(f"Firecrawl: {acc.left:.0f} plan credits left; at the recent pace they run out around "
                                f"{out_on:%b %d}, before the plan renews on {acc.period_end}.")
    return acc


_cache: tuple[float, list[Account]] | None = None


def accounts(max_age_s: float = 900) -> list[Account]:
    """Both providers' account state (cached for `max_age_s`; account APIs are free but slow-ish)."""
    global _cache
    if _cache and time.monotonic() - _cache[0] < max_age_s:
        return _cache[1]
    out = [a for a in (brightdata_account(), firecrawl_account()) if a is not None]
    _cache = (time.monotonic(), out)
    return out


def account_warnings() -> list[str]:
    try:
        return [w for a in accounts() for w in a.warnings]
    except Exception:  # noqa: BLE001 - account checks must never break a digest
        log.exception("provider account check failed")
        return []


def describe(acc: Account) -> list[str]:
    """Human-readable lines for the CLI / doctor."""
    if acc.error:
        return [f"{acc.provider}: {acc.error}"]
    if acc.provider == "brightdata":
        lines = [f"BrightData balance ${acc.balance_usd:.2f}" + (f" (after ${acc.pending_usd:.2f} for this month's paid requests)" if acc.pending_usd else "")]
        if acc.included:
            lines.append(f"free requests {acc.used:.0f} of {acc.included:.0f} used this month, {acc.left:.0f} left (resets on the 1st)")
        if acc.spendable_usd != acc.balance_usd:
            lines.append(f"this month's free requests are used up; ${acc.balance_usd - acc.spendable_usd:.2f} of the balance goes for them "
                         f"on the 1st, so ${max(acc.spendable_usd, 0):.2f} is left to spend")
        lines.append(f"last 7 days: {acc.pace_text} → the balance lasts {acc.lasts}")
    else:
        lines = [f"Firecrawl plan credits {acc.left:.0f} of {acc.included:.0f} left" + (f", renews {acc.period_end}" if acc.period_end else "")
                 + (f"; the app stops at {acc.reserve:.0f} left" if acc.reserve else "")]
    proj = f"app this month: {acc.app_used:.0f} so far, ~{acc.projected:.0f} projected"
    if acc.cap_day:
        proj += (f" (reaches the {acc.reserve:.0f}-credit reserve around {acc.cap_day})" if acc.reserve
                 else f" (reaches its cap of {acc.app_cap:.0f} around {acc.cap_day})")
    if acc.expected_bill_usd is not None:
        proj += f" → expected bill ${acc.expected_bill_usd:.2f}"
    lines.append(proj)
    return lines
