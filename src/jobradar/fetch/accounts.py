"""Live provider account state and this month's outlook.

BrightData: prepaid balance and the monthly free tier (5,000 requests, resets on the 1st), read with an Admin or
Finance key. Firecrawl: plan credits left until the billing period ends. Both are combined with the app's own
ledger to project the month at the recent pace (never beyond the app's caps) and to raise warnings worth an email.
"""

from __future__ import annotations

import calendar
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import func, select

from jobradar.db.models import ProviderUsage
from jobradar.db.session import session_scope
from jobradar.settings import config, env
from jobradar.util import utcnow

log = logging.getLogger(__name__)


@dataclass
class Runout:
    """A limit the app hits before it resets, at the recent pace."""

    key: str  # e.g. "firecrawl:reserve:2026-11-30": the event within its period, so it's announced once
    when: datetime
    message: str


@dataclass
class Account:
    provider: str
    error: str | None = None
    balance_usd: float | None = None  # BrightData prepaid funds
    pending_usd: float | None = None  # BrightData costs already due on the next invoice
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

    def add_runout(self, kind: str, units_left: float, resets: datetime, period: str, text) -> None:
        """Record a limit `units_left` away if the recent pace reaches it before `resets`; `text(when)` says what
        happens then."""
        if self.rate <= 0 or units_left <= 0:
            return
        when = utcnow() + timedelta(days=units_left / self.rate)
        if when < resets:
            self.runouts.append(Runout(f"{self.provider}:{kind}:{period}", when, text(f"{when:%b %d}")))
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
    acc.balance_usd = float(data.get("balance") or 0)
    acc.pending_usd = float(data.get("pending_costs") or 0)
    ft = data.get("free_tier") or {}
    if ft.get("is_enabled"):
        acc.included = float(ft.get("included_credits") or 0)
        acc.used = float(ft.get("used_credits") or 0)
        acc.left = float(ft.get("left_credits") or 0)
    now = utcnow()
    acc.rate = recent_daily_rate("brightdata")
    _project(acc, acc.rate, now)
    paid = max(0.0, (acc.projected or 0) - (acc.included or 0))
    acc.expected_bill_usd = round(paid / 1000 * b.brightdata_price_per_1k, 2)
    # Everything here resets on the 1st: the free tier and the app's monthly cap.
    resets, period = _next_month(now), f"{now:%Y-%m}"
    if acc.left:
        acc.add_runout("free", acc.left, resets, period, lambda when: (
            f"BrightData: the {acc.left:.0f} free requests left this month run out around {when}; after that each "
            f"1,000 requests cost ${b.brightdata_price_per_1k:.2f} from your balance (${acc.balance_usd:.2f})."))
    if acc.left is not None:
        paid_requests = acc.balance_usd / b.brightdata_price_per_1k * 1000
        acc.add_runout("funds", acc.left + paid_requests, resets, period, lambda when: (
            f"BrightData: the free requests and your ${acc.balance_usd:.2f} balance run out around {when}; requests "
            "fail from then until you add funds or the free tier resets on the 1st."))
    soft = acc.app_cap * b.soft_limit_ratio
    acc.add_runout("soft", soft - acc.app_used, resets, period, lambda when: (
        f"BrightData: the app reaches {soft:.0f} requests this month ({b.soft_limit_ratio:.0%} of its cap) around "
        f"{when}; careers pages and discovery pause until the 1st (budgets.brightdata_monthly_requests)."))
    acc.add_runout("cap", acc.app_cap - acc.app_used, resets, period, lambda when: (
        f"BrightData: the app reaches its monthly cap of {acc.app_cap:.0f} requests around {when}; all scraping "
        "stops until the 1st (budgets.brightdata_monthly_requests)."))
    if acc.left == 0 and acc.balance_usd <= 0:
        acc.warnings.append("BrightData: free requests are used up and the balance is $0, so requests fail until you "
                            "add funds or the free tier resets on the 1st.")
    elif acc.balance_usd < b.brightdata_low_balance_usd:
        acc.warnings.append(f"BrightData balance is low: ${acc.balance_usd:.2f}.")
    if acc.expected_bill_usd > acc.balance_usd:
        acc.warnings.append(f"BrightData: this month's expected bill (${acc.expected_bill_usd:.2f}) is more than your "
                            f"balance (${acc.balance_usd:.2f}).")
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
        lines = [f"BrightData balance ${acc.balance_usd:.2f}" + (f" (pending ${acc.pending_usd:.2f})" if acc.pending_usd else "")]
        if acc.included:
            lines.append(f"free requests {acc.used:.0f} of {acc.included:.0f} used this month, {acc.left:.0f} left (resets on the 1st)")
        elif acc.included is not None:
            lines.append("no free requests on this account: every request is paid from the balance")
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
