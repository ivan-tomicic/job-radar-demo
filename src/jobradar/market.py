"""Market tracking: a nightly snapshot of the Croatian IT job market + a weekly email with trends.

Metrics are computed over IT-prefiltered jobs (clusters), so telecom field technicians and sales roles that sit
in the boards' "IT" categories don't distort the picture.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, timedelta

from sqlalchemy import func, select

from jobradar.db.models import Evaluation, JobCluster, MarketSnapshot, Posting, Source, TriageResult
from jobradar.db.session import session_scope
from jobradar.settings import config
from jobradar.util import utcnow

log = logging.getLogger(__name__)

TECH_ALIASES = {
    "js": "JavaScript", "javascript": "JavaScript", "typescript": "TypeScript", "ts": "TypeScript", "react": "React",
    "react.js": "React", "reactjs": "React", "angular": "Angular", "vue": "Vue", "vue.js": "Vue", "node": "Node.js",
    "node.js": "Node.js", "nodejs": "Node.js", "python": "Python", "django": "Django", "fastapi": "FastAPI",
    "java": "Java", "spring": "Spring", "spring boot": "Spring", "kotlin": "Kotlin", "c#": "C#/.NET", ".net": "C#/.NET",
    "dotnet": "C#/.NET", "asp.net": "C#/.NET", "go": "Go", "golang": "Go", "php": "PHP", "laravel": "PHP",
    "symfony": "PHP", "ruby": "Ruby", "rails": "Ruby", "c++": "C++", "c": "C", "rust": "Rust", "swift": "iOS/Swift",
    "ios": "iOS/Swift", "android": "Android", "flutter": "Flutter", "sql": "SQL", "postgresql": "PostgreSQL",
    "postgres": "PostgreSQL", "mysql": "MySQL", "mongodb": "MongoDB", "aws": "AWS", "azure": "Azure", "gcp": "GCP",
    "kubernetes": "Kubernetes", "k8s": "Kubernetes", "docker": "Docker", "terraform": "Terraform", "kafka": "Kafka",
    "sap": "SAP", "abap": "SAP", "salesforce": "Salesforce", "oracle": "Oracle", "llm": "AI/LLM", "ai": "AI/LLM",
    "machine learning": "AI/LLM", "genai": "AI/LLM",
}


def canonical_tech(t: str) -> str | None:
    k = (t or "").strip().lower()
    if not k or len(k) > 30:
        return None
    return TECH_ALIASES.get(k, t.strip() if len(k) > 2 else None)


FLOW_METRICS = ("new_it_jobs", "closed_postings", "rated_today")  # counted per complete UTC day
FLOW_DAYS = 14  # each snapshot recounts this many past days, so a missed or partial day is corrected later


def compute_flows(day: date) -> list[tuple[str, str, str, float]]:
    """What happened during `day` (UTC): new IT jobs, closed postings, jobs rated."""
    start = datetime(day.year, day.month, day.day)
    end = start + timedelta(days=1)
    with session_scope() as s:
        new = s.scalar(select(func.count()).select_from(JobCluster).where(
            JobCluster.prefilter_pass.is_(True), JobCluster.is_baseline.is_(False),
            JobCluster.first_seen_at >= start, JobCluster.first_seen_at < end)) or 0
        closed = s.scalar(select(func.count()).select_from(Posting).where(
            Posting.closed_at >= start, Posting.closed_at < end)) or 0
        rated = s.scalar(select(func.count()).select_from(Evaluation).where(
            Evaluation.created_at >= start, Evaluation.created_at < end)) or 0
    return [("all", "new_it_jobs", "", float(new)), ("all", "closed_postings", "", float(closed)),
            ("all", "rated_today", "", float(rated))]


def compute(day: date | None = None) -> list[tuple[str, str, str, float]]:
    """The market right now: (scope, metric, dimension, value) rows for the open jobs (stored under `day`)."""
    rows: list[tuple[str, str, str, float]] = []
    with session_scope() as s:
        it_open = select(JobCluster).where(JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))
        rows.append(("all", "open_it_jobs", "", float(len(s.scalars(it_open).all()))))
        for name, n in s.execute(
            select(Source.key, func.count()).join(Posting, Posting.source_id == Source.id)
            .where(Posting.status == "open").group_by(Source.key)
        ).all():
            rows.append((name, "open_postings", "", float(n)))
        for city, n in s.execute(select(JobCluster.city, func.count()).where(
                JobCluster.status == "open", JobCluster.prefilter_pass.is_(True)).group_by(JobCluster.city)).all():
            rows.append(("all", "by_city", city or "unknown", float(n)))
        # tech & seniority from triage extraction of currently open IT jobs (the latest triage of each)
        techs: Counter[str] = Counter()
        seniority: Counter[str] = Counter()
        latest_triage = select(func.max(TriageResult.id)).group_by(TriageResult.cluster_id)
        for tr in s.execute(select(TriageResult.extracted).join(JobCluster, JobCluster.id == TriageResult.cluster_id)
                            .where(JobCluster.status == "open", TriageResult.id.in_(latest_triage))).scalars():
            for t in {canonical_tech(x) for x in (tr or {}).get("stack") or []}:
                if t:
                    techs[t] += 1
            seniority[(tr or {}).get("seniority") or "unknown"] += 1
        rows += [("all", "by_tech", t, float(n)) for t, n in techs.most_common(25)]
        rows += [("all", "by_seniority", k, float(n)) for k, n in seniority.items()]
        companies: Counter[str] = Counter(
            c.company_norm for c in s.scalars(it_open) if c.company_norm and c.company_norm != "unknown")
        rows += [("all", "top_companies", k, float(n)) for k, n in companies.most_common(15)]
        sal = [p.salary_min for p in s.scalars(select(Posting).where(
            Posting.status == "open", Posting.salary_min.is_not(None), Posting.salary_currency.in_(("EUR", "eur")),
            Posting.salary_period.in_(("month", None))))]
        if sal:
            sal.sort()
            rows.append(("all", "salary_min_median_eur", "", float(sal[len(sal) // 2])))
            rows.append(("all", "postings_with_salary", "", float(len(sal))))
    return rows


def snapshot(day: date | None = None) -> int:
    """Store the open market under `day` (today), and recount the flows of the past FLOW_DAYS complete days.

    Flows used to be counted for the day the snapshot runs, at its first tick: right after midnight, so nearly always
    0, and the weekly email reported no new jobs."""
    day = day or utcnow().date()
    stocks = compute(day)
    flows = {d: compute_flows(d) for d in (day - timedelta(days=i) for i in range(1, FLOW_DAYS + 1))}
    with session_scope() as s:
        s.query(MarketSnapshot).filter(MarketSnapshot.day == day).delete()
        s.query(MarketSnapshot).filter(MarketSnapshot.day.in_(list(flows)),
                                       MarketSnapshot.metric.in_(FLOW_METRICS)).delete(synchronize_session=False)
        for scope, metric, dim, val in stocks:
            s.add(MarketSnapshot(day=day, scope=scope, metric=metric, dimension=dim, value=val))
        for d, rows in flows.items():
            for scope, metric, dim, val in rows:
                s.add(MarketSnapshot(day=d, scope=scope, metric=metric, dimension=dim, value=val))
    return len(stocks) + sum(len(r) for r in flows.values())


def series(metric: str, scope: str = "all", days: int = 90) -> list[tuple[date, float]]:
    since = utcnow().date() - timedelta(days=days)
    with session_scope() as s:
        return [(d, v) for d, v in s.execute(select(MarketSnapshot.day, func.sum(MarketSnapshot.value)).where(
            MarketSnapshot.metric == metric, MarketSnapshot.scope == scope, MarketSnapshot.day >= since)
            .group_by(MarketSnapshot.day).order_by(MarketSnapshot.day)).all()]


def latest(metric: str, scope: str = "all") -> list[tuple[str, float]]:
    with session_scope() as s:
        day = s.scalar(select(func.max(MarketSnapshot.day)).where(MarketSnapshot.metric == metric))
        if day is None:
            return []
        return [(d, v) for d, v in s.execute(select(MarketSnapshot.dimension, MarketSnapshot.value).where(
            MarketSnapshot.day == day, MarketSnapshot.metric == metric, MarketSnapshot.scope == scope)
            .order_by(MarketSnapshot.value.desc())).all()]


def weekly_report() -> str:
    from jobradar.pipeline.notify import render, send_email

    new7 = sum(v for d, v in series("new_it_jobs", days=7))
    new_prev = sum(v for d, v in series("new_it_jobs", days=14)) - new7
    open_now = (series("open_it_jobs", days=2) or [(None, 0)])[-1][1]
    ctx = {
        "heading": "Weekly market report",
        "intro": f"{int(new7)} new IT jobs this week ({'+' if new7 >= new_prev else ''}{int(new7 - new_prev)} vs last week); "
                 f"{int(open_now)} open right now.",
        "cards": [],
        "market": {"tech": latest("by_tech")[:12], "companies": latest("top_companies")[:10],
                   "cities": latest("by_city")[:8], "seniority": latest("by_seniority")},
    }
    html = render("email/market.html", **ctx)
    text = ctx["intro"] + "\n\nTop technologies: " + ", ".join(f"{t} ({int(n)})" for t, n in ctx["market"]["tech"])
    return send_email("[Job Radar] Weekly market report", html, text, kind="market")


def maybe_snapshot_and_report(now_local: datetime) -> dict | None:
    from jobradar.pipeline.notify import get_state, set_state

    sched = config().schedule
    out: dict = {}
    today = utcnow().date()
    with session_scope() as s:
        st = get_state(s, "market")
    if now_local.hour >= sched.market_snapshot_hour and st.get("snapshot_day") != today.isoformat():
        out["snapshot_rows"] = snapshot(today)
        st["snapshot_day"] = today.isoformat()
    week = f"{now_local:%G-W%V}"
    # The first tick at/after the configured weekday+hour in this ISO week, so a laptop asleep on Monday still gets it.
    due = (now_local.weekday(), now_local.hour) >= (sched.market_email_weekday, sched.market_email_hour)
    if due and st.get("report_week") != week and series("open_it_jobs", days=8):
        out["report"] = weekly_report()
        st["report_week"] = week
    if out:
        with session_scope() as s:
            set_state(s, "market", st)
    return out or None
