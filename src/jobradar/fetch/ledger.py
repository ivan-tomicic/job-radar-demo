"""Provider usage ledger + budget guard.

Every paid call is recorded. Before a call, `ensure()` refuses work the budget doesn't allow:
* Firecrawl (with budgets.firecrawl_reserve_credits > 0): stop when the account has that many credits left, from a
  live reading of the account (refreshed every few minutes) minus what the app has spent since.
* Otherwise, the month's cap: high-priority work (the job boards) may use the whole cap; low-priority work stops at the
  soft limit. Firecrawl falls back to this when its account can't be read.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import func, select

from jobradar.db.models import ProviderUsage
from jobradar.db.session import session_scope
from jobradar.fetch.types import BudgetExceeded
from jobradar.settings import AppConfig
from jobradar.util import utcnow

log = logging.getLogger(__name__)

# Rough USD per unit, for the dashboard. Firecrawl credits are prepaid by plan, so cost is informational.
UNIT_COST_USD = {"brightdata": 0.0015, "firecrawl": 0.0, "direct": 0.0}
HIGH_PRIORITY = 80
FIRECRAWL_REFRESH_S = 600  # how long a live reading of the Firecrawl account is reused (also after a failed read)


def month_start(now: datetime | None = None) -> datetime:
    n = now or utcnow()
    return n.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def firecrawl_api_credits_left() -> float:
    """Credits left on the Firecrawl account right now (free API call)."""
    from jobradar.fetch.providers import FirecrawlClient
    from jobradar.settings import env

    key = env().firecrawl_api_key
    if not key:
        raise RuntimeError("no Firecrawl API key")
    return float(FirecrawlClient(key, timeout=20).credit_usage()["remainingCredits"])


class Ledger:
    def __init__(self, cfg: AppConfig, firecrawl_credits_left: Callable[[], float] | None = None):
        self.cfg = cfg
        self._read_firecrawl = firecrawl_credits_left or firecrawl_api_credits_left
        self._firecrawl: tuple[float, datetime, float | None] | None = None  # (monotonic, utc, credits left) of last read

    def firecrawl_left(self) -> float | None:
        """Credits left on the Firecrawl account: the last live reading minus what the app recorded since it.
        None when the account can't be read (then the monthly cap applies)."""
        if self._firecrawl is None or time.monotonic() - self._firecrawl[0] > FIRECRAWL_REFRESH_S:
            at = utcnow()
            try:
                left: float | None = float(self._read_firecrawl())
            except Exception as e:  # noqa: BLE001 - an unreadable account must not break fetching
                log.warning("can't read Firecrawl credits (%s); using the monthly cap", str(e)[:120])
                left = None
            self._firecrawl = (time.monotonic(), at, left)
        _, at, left = self._firecrawl
        if left is None:
            return None
        with session_scope() as s:
            spent = s.scalar(select(func.coalesce(func.sum(ProviderUsage.units), 0.0)).where(
                ProviderUsage.provider == "firecrawl", ProviderUsage.ts >= at))
        return left - float(spent or 0.0)

    def caps(self) -> dict[str, float]:
        b = self.cfg.budgets
        return {"brightdata": float(b.brightdata_monthly_requests), "firecrawl": float(b.firecrawl_monthly_credits)}

    def month_usage(self, provider: str) -> float:
        with session_scope() as s:
            total = s.scalar(
                select(func.coalesce(func.sum(ProviderUsage.units), 0.0)).where(
                    ProviderUsage.provider == provider, ProviderUsage.ts >= month_start()
                )
            )
        return float(total or 0.0)

    def ensure(self, provider: str, units: float = 1.0, priority: int = 50) -> None:
        reserve = self.cfg.budgets.firecrawl_reserve_credits
        if provider == "firecrawl" and reserve > 0:
            left = self.firecrawl_left()
            if left is not None:
                if left - units < reserve:
                    raise BudgetExceeded(provider, left, reserve, soft=False,
                                         message=f"firecrawl reserve reached: {left:g} credits left, the app stops at "
                                                 f"{reserve:g}")
                return
        cap = self.caps().get(provider)
        if not cap:
            return
        used = self.month_usage(provider)
        limit = cap if priority >= HIGH_PRIORITY else cap * self.cfg.budgets.soft_limit_ratio
        if used + units > limit:
            raise BudgetExceeded(provider, used, limit, soft=limit < cap)

    def record(
        self,
        provider: str,
        operation: str,
        *,
        units: float = 1.0,
        ok: bool = True,
        status_code: int | None = None,
        url: str | None = None,
        purpose: str | None = None,
        source_id: int | None = None,
        cost_usd: float | None = None,
    ) -> None:
        if cost_usd is None:
            cost_usd = units * UNIT_COST_USD.get(provider, 0.0)
        with session_scope() as s:
            s.add(
                ProviderUsage(
                    provider=provider,
                    operation=operation,
                    units=units,
                    cost_usd=cost_usd,
                    ok=ok,
                    status_code=status_code,
                    url=(url or "")[:2000] or None,
                    purpose=purpose,
                    source_id=source_id,
                )
            )

    def summary(self) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        with session_scope() as s:
            rows = s.execute(
                select(
                    ProviderUsage.provider,
                    func.sum(ProviderUsage.units),
                    func.sum(ProviderUsage.cost_usd),
                    func.count(),
                )
                .where(ProviderUsage.ts >= month_start())
                .group_by(ProviderUsage.provider)
            ).all()
        caps = self.caps()
        if self.cfg.budgets.firecrawl_reserve_credits > 0:
            caps["firecrawl"] = 0.0  # no monthly cap while the live reserve applies (see ensure)
        for provider, units, cost, calls in rows:
            out[provider] = {
                "units": float(units or 0),
                "cost_usd": float(cost or 0),
                "calls": float(calls or 0),
                "cap": caps.get(provider, 0.0),
            }
        return out
