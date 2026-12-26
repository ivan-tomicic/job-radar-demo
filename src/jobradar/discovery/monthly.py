"""Monthly discovery: turn companies harvested from job boards into tracked careers pages.

1. Companies seen on boards with at least one relevant IT posting (triage score ≥ 5) are promoted.
2. Those without a known website get one guessed by Haiku (cheap) — the finder then verifies it by fetching.
3. The careers finder runs for promoted/stale companies; ATS boards become native sources, other pages go to
   the recipe agent's queue.
4. Companies marked "no jobs page" are re-checked after 60 days.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import func, select

from jobradar.db.models import Company, JobCluster, Source
from jobradar.db.session import session_scope
from jobradar.settings import config
from jobradar.util import domain_of, utcnow

log = logging.getLogger(__name__)

GUESS_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {"type": "object", "properties": {
        "key": {"type": "string"},
        "is_tech_employer": {"type": "boolean"},
        "website": {"type": ["string", "null"]},
    }, "required": ["key", "is_tech_employer", "website"], "additionalProperties": False}}},
    "required": ["results"],
    "additionalProperties": False,
}


def promote_harvested(*, use_claude: bool = True, limit: int = 60) -> dict:
    with session_scope() as s:
        rows = s.execute(
            select(Company.id, Company.name, Company.website, func.max(JobCluster.triage_score))
            .join(JobCluster, JobCluster.company_id == Company.id)
            .where(Company.status == "harvested", JobCluster.triage_score >= 5)
            .group_by(Company.id).limit(limit)
        ).all()
        titles = {cid: [c.title for c in s.scalars(select(JobCluster).where(JobCluster.company_id == cid).limit(3))]
                  for cid, *_ in rows}
    promoted, guessed = 0, 0
    need_site = [(cid, name) for cid, name, website, _ in rows if not website]
    sites: dict[int, str | None] = {}
    if need_site and use_claude:
        from jobradar.agent.runner import ClaudeDeferred, run_claude

        listing = "\n".join(f"- key c{cid}: {name} (posts: {'; '.join(titles[cid])})" for cid, name in need_site)
        try:
            res = run_claude(
                f"Companies hiring in Croatia:\n{listing}", kind="discover", model=config().claude.triage_model,
                effort="low", max_turns=3, schema=GUESS_SCHEMA,
                system="For each company give its official website (https://…) if you know it with confidence, else null. "
                       "is_tech_employer: does it employ software developers (product company, IT services, telecom, "
                       "bank IT, etc.)? Don't invent domains.",
            )
            for r in (res.data or {}).get("results", []):
                cid = int(str(r.get("key", "c0"))[1:] or 0)
                sites[cid] = r.get("website") if r.get("is_tech_employer") else ""
        except ClaudeDeferred as e:
            log.info("discovery: website guessing deferred (%s)", e)
        except Exception as e:  # noqa: BLE001 - no guesses this month: these companies wait for the next one
            log.warning("discovery: website guessing failed (%s)", e)
    with session_scope() as s:
        for cid, _name, website, _score in rows:
            c = s.get(Company, cid)
            guess = sites.get(cid)
            if not website and guess:
                c.website, c.domain = guess, domain_of(guess)
                guessed += 1
            if c.website:
                c.status = "active"
                promoted += 1
            elif guess == "":
                c.status = "ignored"
    return {"promoted": promoted, "websites_guessed": guessed}


def recheck_no_jobs(days: int = 60) -> int:
    n = 0
    with session_scope() as s:
        for src in s.scalars(select(Source).where(Source.health == "no_jobs_page", Source.updated_at < utcnow() - timedelta(days=days))):
            src.health, src.enabled = "needs_learning", True
            n += 1
    return n


def run_monthly_discovery(*, use_claude: bool = True, limit: int = 40) -> dict:
    from jobradar.discovery.lists import import_lists
    from jobradar.discovery.seed import discover_companies
    from jobradar.fetch.router import default_router

    out: dict = {"promote": promote_harvested(use_claude=use_claude)}
    # companies that newly registered on itjobscroatia.com (the other built-in lists are static rankings)
    try:
        imported = import_lists(default_router(), only=("itjobscroatia",), use_claude=use_claude)
        out["itjobscroatia_new"] = imported["new"]
    except Exception as e:  # noqa: BLE001
        out["itjobscroatia_new"] = f"error: {e}"
    out["finder"] = discover_companies(limit=limit)
    out["rechecked"] = recheck_no_jobs()
    return out


def maybe_run_monthly_discovery(now_local: datetime, *, use_claude: bool = True) -> dict | None:
    from jobradar.pipeline.notify import get_state, set_state

    # The first tick on/after the configured day (from 03:00) in this month, so a laptop asleep that day catches up.
    if (now_local.day, now_local.hour) < (config().schedule.discovery_day_of_month, 3):
        return None
    month = f"{now_local:%Y-%m}"
    with session_scope() as s:
        if get_state(s, "discovery").get("month") == month:
            return None
    result = run_monthly_discovery(use_claude=use_claude)
    with session_scope() as s:
        set_state(s, "discovery", {"month": month, "at": utcnow().isoformat(),
                                   "found": len(result.get("finder", []))})
    return result
