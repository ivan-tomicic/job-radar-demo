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


SENIORITY_BANDS = {"intern": "entry", "junior": "entry", "medior": "mid", "senior": "senior", "lead": "senior"}
BANDS = ("entry", "mid", "senior", "unknown")
WORK_MODES = ("remote", "hybrid", "onsite")
BOARD_NAMES = {"linkedin": "LinkedIn", "mojposao": "MojPosao", "posaohr": "Posao.hr", "joberty": "Joberty",
               "itjobscroatia": "IT Jobs Croatia", "workable_search": "Workable job search"}
COMPANY_SITES = "Company sites"


def channel_name(kind: str, adapter: str) -> str:
    """Where a posting was found, grouped as a job seeker would look: a company's careers page and its ATS board are
    both the company's own site."""
    if kind in ("careers", "ats"):
        return COMPANY_SITES
    if kind == "remote":
        return "Remote job boards"
    return BOARD_NAMES.get(adapter, adapter.replace("_", " ").title())


def _number(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def compute(day: date | None = None) -> list[tuple[str, str, str, float]]:
    """The market right now: (scope, metric, dimension, value) rows for the open jobs (stored under `day`)."""
    rows: list[tuple[str, str, str, float]] = []
    open_it = (JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))
    with session_scope() as s:
        it_open = select(JobCluster).where(*open_it)
        n_open = s.scalar(select(func.count()).select_from(JobCluster).where(*open_it)) or 0
        rows.append(("all", "open_it_jobs", "", float(n_open)))
        for name, n in s.execute(
            select(Source.key, func.count()).join(Posting, Posting.source_id == Source.id)
            .where(Posting.status == "open").group_by(Source.key)
        ).all():
            rows.append((name, "open_postings", "", float(n)))
        for city, n in s.execute(select(JobCluster.city, func.count()).where(*open_it).group_by(JobCluster.city)).all():
            rows.append(("all", "by_city", city or "unknown", float(n)))

        # What the ads ask for, from the latest triage of each open IT job: tech, seniority, work mode, experience
        techs: Counter[str] = Counter()
        tech_band: Counter[tuple[str, str]] = Counter()
        seniority: Counter[str] = Counter()
        work_mode: Counter[str] = Counter()
        years: Counter[str] = Counter()
        with_salary = 0
        latest_triage = select(func.max(TriageResult.id)).group_by(TriageResult.cluster_id)
        for x in s.execute(select(TriageResult.extracted).join(JobCluster, JobCluster.id == TriageResult.cluster_id)
                           .where(*open_it, TriageResult.id.in_(latest_triage))).scalars():
            x = x or {}
            level = x.get("seniority") or "unknown"
            seniority[level] += 1
            for t in {canonical_tech(v) for v in x.get("stack") or []}:
                if t:
                    techs[t] += 1
                    tech_band[(t, SENIORITY_BANDS.get(level, "unknown"))] += 1
            mode = x.get("remote_policy")
            work_mode[mode if mode in WORK_MODES else "unknown"] += 1
            y = _number(x.get("years_required"))
            years[str(min(int(y), 10)) if y is not None and y >= 0 else "unknown"] += 1
            with_salary += bool(x.get("salary_eur_month_min") or x.get("salary_eur_month_max"))
        top_tech = techs.most_common(25)
        rows += [("all", "by_tech", t, float(n)) for t, n in top_tech]
        rows += [("all", "by_tech_seniority", f"{t}|{b}", float(tech_band[(t, b)]))
                 for t, _ in top_tech for b in BANDS if tech_band[(t, b)]]
        rows += [("all", "by_seniority", k, float(n)) for k, n in seniority.items()]
        rows += [("all", "by_work_mode", k, float(n)) for k, n in work_mode.items()]
        rows += [("all", "by_years_required", k, float(n)) for k, n in years.items()]
        rows.append(("all", "ads_with_salary", "", float(with_salary)))

        # Where each open IT job was found: on one channel only, or on several
        found: dict[int, set[str]] = {}
        for cid, kind, adapter in s.execute(
                select(Posting.cluster_id, Source.kind, Source.adapter).join(Source, Source.id == Posting.source_id)
                .join(JobCluster, JobCluster.id == Posting.cluster_id).where(*open_it, Posting.status == "open")):
            found.setdefault(cid, set()).add(channel_name(kind, adapter))
        only: Counter[str] = Counter()
        also: Counter[str] = Counter()
        for channels in found.values():
            for c in channels:
                (only if len(channels) == 1 else also)[c] += 1
        rows += [("all", "channel_only", c, float(n)) for c, n in only.items()]
        rows += [("all", "channel_also", c, float(n)) for c, n in also.items()]
        rows.append(("all", "jobs_on_several_channels", "", float(sum(len(c) > 1 for c in found.values()))))

        # How the open jobs fit the CV: Claude's verdicts, and its 0-10 score per factor averaged over the rated jobs
        rated = s.execute(select(JobCluster.overall_score, JobCluster.verdict)
                          .where(*open_it, JobCluster.overall_score.is_not(None))).all()
        strong = config().thresholds.instant_alert_min
        funnel = {"open": n_open, "rated": len(rated), "maybe": sum(v in ("maybe", "apply") for _, v in rated),
                  "apply": sum(v == "apply" for _, v in rated), "strong": sum(o >= strong for o, _ in rated)}
        rows += [("all", "fit_funnel", k, float(n)) for k, n in funnel.items()]
        factors: dict[str, list[float]] = {}
        latest_rating = select(func.max(Evaluation.id)).group_by(Evaluation.cluster_id)
        for scores in s.execute(  # the jobs counted as rated above: a rescore clears the score until the new rating
                select(Evaluation.scores).join(JobCluster, JobCluster.id == Evaluation.cluster_id)
                .where(*open_it, JobCluster.overall_score.is_not(None), Evaluation.id.in_(latest_rating))).scalars():
            for k, v in (scores or {}).items():
                if (score := _number(v)) is not None:
                    factors.setdefault(k, []).append(score)
        for k, xs in factors.items():
            rows += [("all", "fit_factor_avg", k, sum(xs) / len(xs)), ("all", "fit_factor_n", k, float(len(xs))),
                     ("all", "fit_factor_low", k, float(sum(v <= 4 for v in xs)))]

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


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def coverage_events(days: list[date]) -> list[dict]:
    """config's market_events within the charted `days` (ascending), each on the first charted day on or after it: an
    open count shows a change at the next snapshot, and some days have none. Earlier and later ones are left out."""
    out: list[dict] = []
    for e in sorted(config().market_events, key=lambda e: e.day):
        at = next((d for d in days if d >= e.day), None)
        if at is None or e.day < days[0]:
            continue
        out.append({"n": len(out) + 1, "day": at.isoformat(), "date": e.day.isoformat(),
                    "when": f"{e.day.day} {MONTHS[e.day.month - 1]}", "label": e.label, "detail": e.detail})
    return out


def latest(metric: str, scope: str = "all") -> list[tuple[str, float]]:
    with session_scope() as s:
        day = s.scalar(select(func.max(MarketSnapshot.day)).where(MarketSnapshot.metric == metric))
        if day is None:
            return []
        return [(d, v) for d, v in s.execute(select(MarketSnapshot.dimension, MarketSnapshot.value).where(
            MarketSnapshot.day == day, MarketSnapshot.metric == metric, MarketSnapshot.scope == scope)
            .order_by(MarketSnapshot.value.desc())).all()]


# ------------------------------------------------------------------ the market page
NOT_STATED = "Not stated"  # the page draws these bars in the receding context grey
BAND_LABELS = {"entry": "Intern or junior", "mid": "Medior", "senior": "Senior or lead", "unknown": NOT_STATED}
BAND_COLORS = {"entry": "ramp-1", "mid": "ramp-2", "senior": "ramp-3", "unknown": "chart-context"}  # CSS variables
WORK_MODE_LABELS = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site", "unknown": NOT_STATED}
SENIORITY_ORDER = ("intern", "junior", "medior", "senior", "lead")


def _levels(rows: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """Seniority in its own order (intern to lead), anything else after it, the jobs that don't say last."""
    rank = {k: i for i, k in enumerate(SENIORITY_ORDER)}
    rows = sorted(rows, key=lambda r: (r[0] == "unknown", rank.get(r[0], len(rank)), -r[1]))
    return [(NOT_STATED if k == "unknown" else k.capitalize(), v) for k, v in rows]


def _cities(rows: list[tuple[str, float]], n: int = 10) -> list[tuple[str, float]]:
    """The biggest cities, then the jobs whose ad names none."""
    unknown = sum(v for k, v in rows if k == "unknown")
    named = [(k, v) for k, v in rows if k != "unknown"]
    return named[:n - 1] + [(NOT_STATED, unknown)] if unknown else named[:n]


def _pct(part: float, whole: float) -> int:
    return round(100 * part / whole) if whole else 0


def _n(v: float) -> str:
    return f"{v:,.0f}"


def _years(y: float) -> str:
    return f"{y:g} year" + ("" if y == 1 else "s")


def dashboard() -> dict:
    """What the market page shows, from the latest snapshots: `data` for the charts (also handed to the page's script),
    the stat tiles in `kpi`, each newer chart's takeaway in `sub`, their table views in `tables` and legends in `legend`
    (label, CSS colour variable)."""
    from jobradar.db.models import Company
    from jobradar.pipeline.notify import METRIC_LABELS
    from jobradar.settings import load_profile

    open_series, new_series = series("open_it_jobs", days=120), series("new_it_jobs", days=120)
    data: dict = {
        "open": [(d.isoformat(), v) for d, v in open_series],
        "events": coverage_events([d for d, _ in open_series]),
        "new": [(d.isoformat(), v) for d, v in new_series],
        "companies": latest("top_companies")[:12], "cities": _cities(latest("by_city")),
        "seniority": _levels(latest("by_seniority")),
    }
    with session_scope() as s:  # snapshots keep normalised names ("globallogic"); show the company's own
        names = dict(s.execute(select(Company.norm_name, Company.name).where(
            Company.norm_name.in_([k for k, _ in data["companies"]]))).all())
    data["companies"] = [(names.get(k) or k.title(), v) for k, v in data["companies"]]
    sub: dict[str, str] = {}
    tables: dict[str, dict] = {}
    legend: dict[str, list[tuple[str, str]]] = {}

    # Technologies, each bar split by the seniority its ads ask for (plain bars before that split was snapshotted)
    tech = latest("by_tech")[:15]
    split = dict(latest("by_tech_seniority"))
    bands = BANDS if split else ()
    data["tech"] = {"series": [{"label": BAND_LABELS[b], "color": BAND_COLORS[b]} for b in bands]
                    or [{"label": "Open jobs", "color": "series-1"}],
                    "rows": [[t, [split.get(f"{t}|{b}", 0) for b in bands] or [n]] for t, n in tech]}
    if split:
        legend["tech"] = [(BAND_LABELS[b], BAND_COLORS[b]) for b in BANDS]
        tables["tech"] = {"cols": [BAND_LABELS[b] for b in BANDS] + ["Total"],
                          "rows": [[t, *map(_n, parts), _n(sum(parts))] for t, parts in data["tech"]["rows"]]}
        sub["tech"] = "Each bar split by the seniority the ads ask for"

    # Experience asked for, against the years on your profile
    years = dict(latest("by_years_required"))
    mine = load_profile().preferences.years_experience
    stated = sum(v for k, v in years.items() if k != "unknown")
    data["experience"] = [(f"{k}+" if k == 10 else str(k), years.get(str(k), 0), k <= mine) for k in range(11)] \
        if stated else []
    if stated:
        within = sum(n for _, n, ok in data["experience"] if ok)
        sub["experience"] = (f"{_n(within)} of the {_n(stated)} ads that state it ask for {_years(mine)} or less, "
                             f"your experience. {_n(years.get('unknown', 0))} don't say.")
        legend["experience"] = [(f"Up to {_years(mine)}", "series-1"), ("More", "chart-context")]
        tables["experience"] = {"cols": ["Ads"], "rows": [[label, _n(n)] for label, n, _ in data["experience"]]}

    # Work mode
    mode = dict(latest("by_work_mode"))
    said = sum(mode.get(k, 0) for k in WORK_MODES)
    data["work_mode"] = [(WORK_MODE_LABELS[k], mode.get(k, 0)) for k in (*WORK_MODES, "unknown")] if mode else []
    if said:
        sub["work_mode"] = f"Of the {_n(said)} ads that say: " + ", ".join(
            f"{_pct(mode.get(k, 0), said)}% {WORK_MODE_LABELS[k].lower()}" for k in WORK_MODES)
        tables["work_mode"] = {"cols": ["Jobs", "Of the ads that say"],
                               "rows": [[label, _n(n), f"{_pct(n, said)}%" if label != NOT_STATED else ""]
                                        for label, n in data["work_mode"]]}

    # Where the jobs were found: on that channel only, or also on another
    only, also = dict(latest("channel_only")), dict(latest("channel_also"))
    several = dict(latest("jobs_on_several_channels")).get("", 0)
    found = sum(only.values()) + several
    channels = sorted(set(only) | set(also), key=lambda c: -(only.get(c, 0) + also.get(c, 0)))
    data["channels"] = {"series": [{"label": "Found only here", "color": "series-1"},
                                   {"label": "Also on another channel", "color": "chart-context"}],
                        "rows": [[c, [only.get(c, 0), also.get(c, 0)]] for c in channels]}
    if found:
        sub["channels"] = (f"{_pct(only.get(COMPANY_SITES, 0), found)}% of open IT jobs were found only on the "
                           f"companies' own careers pages or ATS boards, on no job board Job Radar reads")
        legend["channels"] = [(s["label"], s["color"]) for s in data["channels"]["series"]]
        tables["channels"] = {"cols": ["Found only here", "Also elsewhere", "Total"],
                              "rows": [[c, _n(a), _n(b), _n(a + b)] for c, (a, b) in data["channels"]["rows"]]}

    # How the open jobs fit you: Claude's verdicts, then its score per factor
    funnel = dict(latest("fit_funnel"))
    strong = config().thresholds.instant_alert_min
    stages = {"open": "Open IT jobs", "rated": "Rated by Claude", "maybe": "Verdict maybe or apply",
              "apply": "Verdict apply", "strong": f"Rated {strong:g} or more"}
    data["funnel"] = [(label, funnel.get(k, 0)) for k, label in stages.items()] if funnel else []
    if funnel.get("open"):
        top = funnel.get("strong", 0)
        sub["funnel"] = (f"Claude says apply to {_n(funnel.get('apply', 0))} of the {_n(funnel['open'])} open IT jobs; "
                         f"{_n(top)} {'is' if top == 1 else 'are'} rated {strong:g} or more")
        tables["funnel"] = {"cols": ["Jobs", "Of the open IT jobs"],
                            "rows": [[label, _n(n), f"{_pct(n, funnel['open'])}%"] for label, n in data["funnel"]]}
    avg, rated_n, low = dict(latest("fit_factor_avg")), dict(latest("fit_factor_n")), dict(latest("fit_factor_low"))
    most = max(rated_n.values(), default=0)

    def factor(k: str) -> str:  # a factor scored on fewer jobs (salary: only where the ad states it) says on how many
        label = METRIC_LABELS.get(k, k.replace("_", " ").capitalize())
        return label if rated_n.get(k, 0) >= most else f"{label} ({_n(rated_n.get(k, 0))} jobs)"

    order = sorted(avg, key=lambda k: avg[k])  # weakest first
    data["factors"] = [(factor(k), round(avg[k], 2), rated_n.get(k, 0), low.get(k, 0)) for k in order]
    if len(order) >= 2:
        weak = [k for k in order if rated_n.get(k, 0) >= most][:2]
        sub["factors"] = ("Weakest on average: " + " and ".join(
            f"{METRIC_LABELS.get(k, k).lower()} ({avg[k]:.1f})" for k in weak)
            + f", over the {_n(most)} open jobs Claude rated")
        tables["factors"] = {"cols": ["Average (0-10)", "Rated jobs", "Scored 4 or lower"],
                             "rows": [[label, f"{a:.1f}", _n(n), f"{_pct(lo, n)}%"]
                                      for label, a, n, lo in data["factors"]]}

    opened, new = [v for _, v in data["open"]], [v for _, v in data["new"]]
    salary = dict(latest("ads_with_salary")).get("")
    kpi = {"open": opened[-1] if opened else None,
           "open_delta": opened[-1] - opened[-8] if len(opened) >= 8 else None,
           "new7": sum(new[-7:]) if new else None,
           "new_delta": sum(new[-7:]) - sum(new[-14:-7]) if len(new) >= 14 else None,
           "tech": tech[0] if tech else None,
           "company": data["companies"][0] if data["companies"] else None,
           "salary": (salary, _pct(salary, opened[-1])) if salary is not None and opened else None}
    return {"data": data, "kpi": kpi, "sub": sub, "tables": tables, "legend": legend}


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
