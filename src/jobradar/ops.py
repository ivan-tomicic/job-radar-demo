"""Charts about running Job Radar, computed live from the database (a few cheap queries each).

The sources page: how much of the hiring Job Radar watches at the source (`coverage`) and how soon a new ad reaches you
(`detection_lag`). The usage page: how well Haiku's triage predicts Opus's rating (`triage_vs_rating`) and what each
channel costs against the jobs it finds first (`channel_value`).
Each returns {"data": what the page's script draws, "sub": the takeaway, "table": the table view, ...}.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import timedelta

from sqlalchemy import func, select

from jobradar.db.models import AgentRun, Company, JobCluster, Posting, ProviderUsage, Source
from jobradar.db.session import session_scope
from jobradar.market import channel_name
from jobradar.settings import config
from jobradar.util import utcnow

OPEN_IT = (JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))
WATCHED, BOARDS_ONLY = "Careers page or ATS board watched", "Job boards only"


def _n(v: float) -> str:
    return f"{v:,.0f}"


def _pct(part: float, whole: float) -> int:
    return round(100 * part / whole) if whole else 0


def hours(h: float) -> str:
    """3.2 h, 18 h, 2.0 days (the page's script writes the same at the bar tips)."""
    if h >= 48:
        return f"{h / 24:.1f} days"
    return f"{h:.1f} h" if h < 10 else f"{h:.0f} h"


# ------------------------------------------------------------------ sources page


def _why_unwatched(c: Company, sources: list[Source]) -> str:
    health = {x.health for x in sources}
    if "no_jobs_page" in health:
        return "Its site lists no jobs"
    if "superseded" in health:
        return "Read through another source"
    if sources:
        return "Careers page switched off"
    if c.status in ("ignored", "candidate"):
        return {"ignored": "Ignored", "candidate": "Waiting for triage"}[c.status]
    if not c.website:
        return "Website not known"
    return "No careers page found" if c.careers_checked_at else "Site not checked yet"


def coverage(limit: int = 10) -> dict:
    """The employers with open IT jobs and those jobs, split by whether Job Radar watches the employer's own careers
    page or ATS board (an enabled source) or sees its ads only on job boards; the biggest of the latter, and why."""
    with session_scope() as s:
        watched = set(s.scalars(select(Source.company_id).where(
            Source.enabled.is_(True), Source.kind.in_(("careers", "ats")), Source.company_id.is_not(None))))
        jobs = Counter(s.scalars(select(JobCluster.company_id).where(*OPEN_IT, JobCluster.company_id.is_not(None))))
        top = [(cid, n) for cid, n in jobs.most_common() if cid not in watched][:limit]
        ids = [cid for cid, _ in top]
        companies = {c.id: c for c in s.scalars(select(Company).where(Company.id.in_(ids)))}
        sources: dict[int, list[Source]] = defaultdict(list)
        for src in s.scalars(select(Source).where(Source.company_id.in_(ids), Source.kind.in_(("careers", "ats")))):
            sources[src.company_id].append(src)
        unwatched = [{"name": companies[cid].name, "jobs": n, "why": _why_unwatched(companies[cid], sources[cid])}
                     for cid, n in top if cid in companies]
    employers, total = len(jobs), sum(jobs.values())
    w_emp = sum(1 for cid in jobs if cid in watched)
    w_jobs = sum(n for cid, n in jobs.items() if cid in watched)
    rows = [["Employers hiring", [w_emp, employers - w_emp]], ["Open IT jobs", [w_jobs, total - w_jobs]]]
    series = [{"label": WATCHED, "color": "series-1"}, {"label": BOARDS_ONLY, "color": "chart-context"}]
    out = {"data": {"series": series, "rows": rows if total else [], "units": ["employers", "open IT jobs"]},
           "legend": [(WATCHED, "series-1"), (BOARDS_ONLY, "chart-context")], "unwatched": unwatched,
           "table": {"cols": ["Watched", "Boards only", "Total"],
                     "rows": [[label, _n(a), _n(b), _n(a + b)] for label, (a, b) in rows]}}
    if total:
        out["sub"] = (f"Job Radar reads the careers page or ATS board of {_n(w_emp)} of the {_n(employers)} employers "
                      f"hiring now ({_pct(w_emp, employers)}%), who post {_pct(w_jobs, total)}% of the open IT jobs. "
                      f"The others' jobs reach you only through job boards.")
    return out


def detection_lag(days: int = 30) -> dict:
    """Per channel, the median hours from an ad's posting date to Job Radar finding it, over the postings first seen
    in the last `days` days (not a source's first scrape, which finds old ads). A date without a time counts from
    midday; dates that can't be right (a day after the find, or older than the window) are left out."""
    since = utcnow() - timedelta(days=days)
    lags: dict[str, list[float]] = defaultdict(list)
    cadence: dict[str, list[float]] = defaultdict(list)
    with session_scope() as s:
        for first, posted, kind, adapter in s.execute(
                select(Posting.first_seen_at, Posting.posted_at, Source.kind, Source.adapter)
                .join(Source, Source.id == Posting.source_id)
                .where(Posting.posted_at.is_not(None), Posting.is_baseline.is_(False), Posting.first_seen_at >= since)):
            if (posted.hour, posted.minute, posted.second) == (0, 0, 0):
                posted += timedelta(hours=12)
            lag = (first - posted).total_seconds() / 3600
            if -24 <= lag <= days * 24:
                lags[channel_name(kind, adapter)].append(max(lag, 0.0))
        for kind, adapter, minutes in s.execute(select(Source.kind, Source.adapter, Source.cadence_minutes)
                                                .where(Source.enabled.is_(True))):
            cadence[channel_name(kind, adapter)].append(minutes / 60)
    rows = sorted(([ch, round(statistics.median(v), 2), len(v), sum(x <= 24 for x in v)]
                   for ch, v in lags.items() if len(v) >= 5), key=lambda r: r[1])

    def every(ch: str) -> str:
        hs = cadence.get(ch)
        if not hs:
            return "–"
        lo, hi = min(hs), max(hs)
        return hours(lo) if hi - lo < 1 else f"{hours(lo)} to {hours(hi)}"

    out = {"data": rows, "table": {"cols": ["Median", "Found within a day", "Postings", "Checked every"], "rows": [
        [ch, hours(m), f"{_pct(k, n)}%", _n(n), every(ch)] for ch, m, n, k in rows]}}
    if len(rows) >= 2:
        fast, slow = rows[0], rows[-1]
        out["sub"] = (f"From an ad's posting date to Job Radar finding it, last {days} days: {fast[0]} is fastest "
                      f"({hours(fast[1])}), {slow[0]} slowest ({hours(slow[1])}, checked every {every(slow[0])}). "
                      f"A date without a time counts from midday.")
    return out


# ------------------------------------------------------------------ usage page


def triage_vs_rating() -> dict:
    """Per Haiku triage score, the IT jobs Opus rated, split by the score they got (below a good match, good, strong),
    and the ones it didn't rate (below the shortlist cutoff, or still waiting). With the API-equivalent cost of a
    rating, what each triage score's ratings cost. The chart starts at the cutoff: the few jobs below it that were
    rated anyway (before the cutoff moved, or rescored by hand) are left to the table."""
    th = config().thresholds
    good, strong = th.digest_min, th.instant_alert_min
    by: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0])  # below good, good, strong, not rated
    with session_scope() as s:
        for triage, overall in s.execute(select(JobCluster.triage_score, JobCluster.overall_score).where(
                JobCluster.prefilter_pass.is_(True), JobCluster.triage_score.is_not(None))):
            by[int(triage)][3 if overall is None else (overall >= good) + (overall >= strong)] += 1
        cost, items = s.execute(select(func.sum(AgentRun.cost_usd), func.sum(AgentRun.items)).where(
            AgentRun.kind == "rating", AgentRun.outcome == "ok")).one()
    per_rating = cost / items if cost and items else None
    cut = th.triage_shortlist_min
    rated = sorted(k for k, r in by.items() if sum(r[:3]) and k >= cut)
    labels = [f"Below {good:g}", f"{good:g} to {strong - 0.1:g}", f"{strong:g} or more"]
    out = {"data": {"series": [{"label": labels[0], "color": "chart-context"}, {"label": labels[1], "color": "ramp-1"},
                               {"label": labels[2], "color": "series-1"}],
                    "rows": [[str(k), by.get(k, [0, 0, 0])[:3]] for k in range(cut, 11)] if rated else []},
           "legend": [(labels[0], "chart-context"), (labels[1], "ramp-1"), (labels[2], "series-1")],
           "table": {"cols": ["Rated", *labels, "Not rated", "Opus cost"], "rows": [
               [str(k), _n(sum(r[:3])), *map(_n, r), f"${sum(r[:3]) * per_rating:.2f}" if per_rating else "–"]
               for k, r in sorted(by.items())]}}
    if rated:
        low = rated[0]
        n, (_, g, st, _) = sum(by[low][:3]), by[low]
        out["sub"] = (f"Jobs Haiku triages {cut} or more go to Opus. Of the {_n(n)} it triaged "
                      f"{low}, {_pct(g + st, n)}% scored {good:g} or more ({_n(st)} of them {strong:g} or more)"
                      + (f", for ${n * per_rating:.2f} of Opus time (API-equivalent)" if per_rating else ""))
    return out


def channel_value(days: int = 30) -> dict:
    """Per channel over the last `days` days: what scraping it cost (list price, from the ledger) against the new IT
    jobs it found first (before any other channel) and how many of those were good matches."""
    since = utcnow() - timedelta(days=days)
    good = config().thresholds.digest_min
    spend: Counter[str] = Counter()
    other = 0.0
    first: dict[int, tuple[str, float | None]] = {}
    with session_scope() as s:
        channel = {x.id: channel_name(x.kind, x.adapter) for x in s.scalars(select(Source))}
        for sid, cost in s.execute(select(ProviderUsage.source_id, func.sum(ProviderUsage.cost_usd))
                                   .where(ProviderUsage.ts >= since).group_by(ProviderUsage.source_id)):
            if sid in channel:
                spend[channel[sid]] += cost or 0
            else:
                other += cost or 0
        for cid, sid, score in s.execute(
                select(Posting.cluster_id, Posting.source_id, JobCluster.overall_score)
                .join(JobCluster, JobCluster.id == Posting.cluster_id)
                .where(JobCluster.prefilter_pass.is_(True), JobCluster.is_baseline.is_(False),
                       JobCluster.first_seen_at >= since).order_by(Posting.first_seen_at, Posting.id)):
            first.setdefault(cid, (channel.get(sid, "Other"), score))
    found: Counter[str] = Counter(ch for ch, _ in first.values())
    matched: Counter[str] = Counter(ch for ch, score in first.values() if score is not None and score >= good)
    channels = sorted(set(spend) | set(found), key=lambda c: (-spend[c], -found[c]))
    labels = (f"Rated {good:g} or more", "Other new IT jobs")
    out = {"data": {"spend": [[c, round(spend[c], 2)] for c in channels],
                    "found": {"series": [{"label": labels[0], "color": "series-1"},
                                         {"label": labels[1], "color": "chart-context"}],
                              "rows": [[c, [matched[c], found[c] - matched[c]]] for c in channels]}},
           "legend": [(labels[0], "series-1"), (labels[1], "chart-context")],
           "table": {"cols": ["Spend (list price)", "New IT jobs found first", labels[0], "Per good match"], "rows": [
               [c, f"${spend[c]:.2f}", _n(found[c]), _n(matched[c]),
                f"${spend[c] / matched[c]:.2f}" if matched[c] else "–"] for c in channels]}}
    best = sorted((c for c in channels if matched[c]), key=lambda c: -matched[c])[:2]
    if best:
        out["sub"] = (f"Last {days} days: " + "; ".join(
            f"{c} found {_n(matched[c])} good match{'es' if matched[c] != 1 else ''} first for ${spend[c]:.2f}"
            for c in best)
            + (f". Not shown: ${other:.2f} spent finding companies and learning careers pages"
               if other >= 0.01 else ""))
    return out
