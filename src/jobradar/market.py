"""Market tracking: a nightly snapshot of the Croatian IT job market + a weekly email with trends.

Metrics are computed over IT-prefiltered jobs (clusters), so telecom field technicians and sales roles that sit
in the boards' "IT" categories don't distort the picture.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import date, datetime, timedelta
from itertools import combinations

from sqlalchemy import func, select

from jobradar.agent.prompts import ROLES
from jobradar.db.models import Company, Evaluation, JobCluster, MarketSnapshot, Posting, Source, TriageResult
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


def profile_techs(entries: list[str]) -> set[str]:
    """The technologies profile entries name, lowercased: "Docker/Kubernetes" names both, "Spring Boot" is Spring."""
    out: set[str] = set()
    for entry in entries:
        for part in (entry, *re.split(r"[/,]", entry)):
            if t := canonical_tech(part):
                out.add(t.lower())
    return out


# Spellings that are also plain words ("go", "rest") count in a CV only as written here
_CASED = {"go": "Go", "rest": "REST", "c": "C", "ai": "AI", "spring": "Spring", "swift": "Swift", "rails": "Rails",
          "ruby": "Ruby"}
_SQL_DATABASES = ("postgresql", "postgres", "mysql", "mariadb", "sqlite", "mssql", "sql server", "oracle", "t-sql",
                  "pl/sql")


def cv_mentions(cv: str, tech: str) -> bool:
    """Whether the CV names a technology in any of its spellings (any SQL database counts as SQL): tells a skill you
    have but didn't list from a new one."""
    names = {k for k, v in TECH_ALIASES.items() if v == tech} | {tech.lower()}
    if tech == "SQL":
        names |= set(_SQL_DATABASES)
    low = cv.lower()
    for name in names:
        hay, needle, letters = (cv, _CASED[name], "A-Za-z") if name in _CASED else (low, name, "a-z")
        if re.search(rf"(?<![{letters}0-9]){re.escape(needle)}(?![{letters}0-9+#])", hay):
            return True
    return False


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
               "itjobscroatia": "IT Jobs Croatia", "workable_search": "Workable job search",
               "cybersecurityjobsite": "CyberSecurityJobsite"}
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


# Named by nearly every ad, so they say nothing about the job: left out of the pairs, the fit and the skills to learn
GENERIC_TECH = {"git", "ci/cd", "rest", "rest api", "restful", "api", "apis", "agile", "scrum", "jira", "oop"}
PAIR_TECHS = 18  # technologies in the "go together" heatmap
NEAR_FIT_MIN = 5.0  # "jobs you nearly fit": rated from this up to a strong match (instant_alert_min)
SIZES = ("<20", "20-50", "51-100", "101-250", "251-500", "501-1000", "1000+")  # Company.size, smallest first


def compute(day: date | None = None) -> list[tuple[str, str, str, float]]:
    """The market right now: (scope, metric, dimension, value) rows for the open jobs (stored under `day`)."""
    rows: list[tuple[str, str, str, float]] = []
    open_it = (JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))
    th = config().thresholds
    with session_scope() as s:
        n_open = s.scalar(select(func.count()).select_from(JobCluster).where(*open_it)) or 0
        rows.append(("all", "open_it_jobs", "", float(n_open)))
        for name, n in s.execute(
            select(Source.key, func.count()).join(Posting, Posting.source_id == Source.id)
            .where(Posting.status == "open").group_by(Source.key)
        ).all():
            rows.append((name, "open_postings", "", float(n)))
        for city, n in s.execute(select(JobCluster.city, func.count()).where(*open_it).group_by(JobCluster.city)).all():
            rows.append(("all", "by_city", city or "unknown", float(n)))

        # What the ads ask for, from the latest triage of each open IT job: tech, seniority, work mode, experience,
        # the kind of work; with Claude's rating where there is one, how each technology fits you
        techs: Counter[str] = Counter()
        tech_band: Counter[tuple[str, str]] = Counter()
        seniority: Counter[str] = Counter()
        work_mode: Counter[str] = Counter()
        years: Counter[str] = Counter()
        band_years: Counter[str] = Counter()
        roles: Counter[str] = Counter()
        stacks: list[set[str]] = []
        rated_tech: dict[str, list[float]] = {}
        near_tech: Counter[str] = Counter()
        stack_scores: list[float] = []  # the rated jobs that name a technology: the baseline of the fit per technology
        n_near = with_salary = 0
        latest_triage = select(func.max(TriageResult.id)).group_by(TriageResult.cluster_id)
        for x, score in s.execute(select(TriageResult.extracted, JobCluster.overall_score)
                                  .join(JobCluster, JobCluster.id == TriageResult.cluster_id)
                                  .where(*open_it, TriageResult.id.in_(latest_triage))):
            x = x or {}
            level = x.get("seniority") or "unknown"
            band = SENIORITY_BANDS.get(level, "unknown")
            seniority[level] += 1
            stack = {t for t in map(canonical_tech, x.get("stack") or []) if t}
            stacks.append(stack)
            for t in stack:
                techs[t] += 1
                tech_band[(t, band)] += 1
            mode = x.get("remote_policy")
            work_mode[mode if mode in WORK_MODES else "unknown"] += 1
            y = _number(x.get("years_required"))
            years[str(min(int(y), 10)) if y is not None and y >= 0 else "unknown"] += 1
            if y is not None and y >= 0:
                band_years[f"{band}|{min(int(y), 10)}"] += 1
            roles[x["role"] if x.get("role") in ROLES else "unknown"] += 1
            with_salary += bool(x.get("salary_eur_month_min") or x.get("salary_eur_month_max"))
            if score is not None:
                if stack:
                    stack_scores.append(score)
                for t in stack:
                    rated_tech.setdefault(t, []).append(score)
                if NEAR_FIT_MIN <= score < th.instant_alert_min:
                    n_near += 1
                    near_tech.update(stack)
        top_tech = techs.most_common(25)
        rows += [("all", "by_tech", t, float(n)) for t, n in top_tech]
        rows += [("all", "by_tech_seniority", f"{t}|{b}", float(tech_band[(t, b)]))
                 for t, _ in top_tech for b in BANDS if tech_band[(t, b)]]
        rows += [("all", "by_seniority", k, float(n)) for k, n in seniority.items()]
        rows += [("all", "by_work_mode", k, float(n)) for k, n in work_mode.items()]
        rows += [("all", "by_years_required", k, float(n)) for k, n in years.items()]
        rows += [("all", "years_by_band", k, float(n)) for k, n in band_years.items()]
        rows += [("all", "by_role", k, float(n)) for k, n in roles.items()]
        rows.append(("all", "ads_with_salary", "", float(with_salary)))
        # Which technologies the ads ask for together (the most asked ones, the near-universal git & co. left out)
        paired = [t for t, _ in techs.most_common() if t.lower() not in GENERIC_TECH][:PAIR_TECHS]
        pairs: Counter[str] = Counter()
        for stack in stacks:
            pairs.update(f"{a}|{b}" for a, b in combinations(sorted(stack.intersection(paired)), 2))
        rows += [("all", "pair_techs", t, float(techs[t])) for t in paired]
        rows += [("all", "tech_pairs", k, float(n)) for k, n in pairs.items()]
        # How each technology's jobs fit you (5+ rated jobs), and what the jobs you nearly fit ask for
        for t, xs in rated_tech.items():
            if len(xs) >= 5:
                rows += [("all", "fit_tech_n", t, float(len(xs))), ("all", "fit_tech_avg", t, sum(xs) / len(xs)),
                         ("all", "fit_tech_good", t, float(sum(v >= th.digest_min for v in xs)))]
        rows += [("all", "near_fit_tech", t, float(n)) for t, n in near_tech.most_common(40)]
        if stack_scores:
            rows.append(("all", "rated_stack_avg", "", sum(stack_scores) / len(stack_scores)))
        rows.append(("all", "near_fit_jobs", "", float(n_near)))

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
        funnel = {"open": n_open, "rated": len(rated), "maybe": sum(v in ("maybe", "apply") for _, v in rated),
                  "apply": sum(v == "apply" for _, v in rated),
                  "strong": sum(o >= th.instant_alert_min for o, _ in rated)}
        rows += [("all", "fit_funnel", k, float(n)) for k, n in funnel.items()]
        if rated:
            rows.append(("all", "rated_avg", "", sum(o for o, _ in rated) / len(rated)))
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

        # Who is hiring: the most active employers (and how many of their ads are always open), employer size
        sizes = dict(s.execute(select(Company.id, Company.size)).all())
        companies: Counter[str] = Counter()
        always: Counter[str] = Counter()  # evergreen: talent-pool ads, and ads up for longer than evergreen_days
        by_size: Counter[str] = Counter()
        n_always = 0
        for company_id, norm, evergreen in s.execute(
                select(JobCluster.company_id, JobCluster.company_norm, JobCluster.is_evergreen).where(*open_it)):
            size = sizes.get(company_id)
            by_size[size if size in SIZES else "unknown"] += 1
            n_always += bool(evergreen)
            if norm and norm != "unknown":
                companies[norm] += 1
                always[norm] += bool(evergreen)
        top = companies.most_common(15)
        rows += [("all", "top_companies", k, float(n)) for k, n in top]
        rows += [("all", "top_companies_evergreen", k, float(always[k])) for k, _ in top if always[k]]
        rows.append(("all", "evergreen_jobs", "", float(n_always)))
        rows += [("all", "by_company_size", k, float(n)) for k, n in by_size.items()]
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
NOT_LABELLED = "Not labelled yet"
SIZE_UNKNOWN = "Size not known"
RECEDE = [NOT_STATED, NOT_LABELLED, SIZE_UNKNOWN, ROLES["other"]]  # bars drawn in the context grey
BAND_LABELS = {"entry": "Intern or junior", "mid": "Medior", "senior": "Senior or lead", "unknown": NOT_STATED}
BAND_PROSE = {"entry": "intern and junior", "mid": "medior", "senior": "senior and lead"}
BAND_COLORS = {"entry": "ramp-1", "mid": "ramp-2", "senior": "ramp-3", "unknown": "chart-context"}  # CSS variables
WORK_MODE_LABELS = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site", "unknown": NOT_STATED}
SENIORITY_ORDER = ("intern", "junior", "medior", "senior", "lead")
SIZE_LABELS = {"<20": "Under 20", "20-50": "20 to 50", "51-100": "51 to 100", "101-250": "101 to 250",
               "251-500": "251 to 500", "501-1000": "501 to 1,000", "1000+": "Over 1,000"}
FIT_TECH_MIN = 10  # rated open jobs a technology needs to show in "How each technology fits you"
# Technologies the jobs you nearly fit ask for, by how close each is to you (closest darkest): label, CSS colour
GAP_KINDS = {"cv": ("In your CV, not your stack", "ramp-3"), "learn": ("On your learning list", "ramp-2"),
             "new": ("New to you", "ramp-1"), "avoid": ("On your avoid list", "chart-context")}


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


def _median(counts: dict[int, float]) -> int:
    """The median of values given as {value: how many}."""
    half, seen = sum(counts.values()) / 2, 0.0
    for value, n in sorted(counts.items()):
        seen += n
        if seen >= half:
            return value
    return 0


def _companies(view: dict, names: dict[str, str]) -> None:
    """The most active employers, each bar split into current openings and always-open ads (talent pools, ads up for
    longer than evergreen_days)."""
    top = latest("top_companies")[:12]
    always = dict(latest("top_companies_evergreen"))
    n_always = dict(latest("evergreen_jobs")).get("")
    rows = [[names.get(k) or k.title(), [n - always.get(k, 0), always.get(k, 0)] if n_always is not None else [n]]
            for k, n in top]
    split = [{"label": "Current openings", "color": "series-1"}, {"label": "Always open", "color": "chart-context"}]
    plain = [{"label": "Open IT jobs", "color": "series-1"}]  # a snapshot from before the split
    view["data"]["companies"] = {"series": split if n_always is not None else plain, "rows": rows}
    if n_always is None or not top:
        return
    n_open = dict(latest("open_it_jobs")).get("", 0)
    days = config().thresholds.evergreen_days
    view["sub"]["companies"] = (f"{_n(n_always)} of the {_n(n_open)} open IT jobs ({_pct(n_always, n_open)}%) are "
                                f"always open: talent-pool ads, or up for more than {days} days")
    view["legend"]["companies"] = [(x["label"], x["color"]) for x in view["data"]["companies"]["series"]]
    view["tables"]["companies"] = {"cols": ["Current openings", "Always open", "Total"],
                                   "rows": [[name, _n(a), _n(b), _n(a + b)] for name, (a, b) in rows]}


def _roles(view: dict) -> None:
    """The kinds of IT jobs, biggest first; Other and the jobs not labelled yet last, in grey."""
    roles = dict(latest("by_role"))
    named = sorted((k for k in roles if k in ROLES and k != "other"), key=lambda k: -roles[k])
    rows = [(ROLES[k], roles[k]) for k in named]
    rows += [(ROLES["other"], roles["other"])] if roles.get("other") else []
    rows += [(NOT_LABELLED, roles["unknown"])] if roles.get("unknown") else []
    view["data"]["roles"] = rows
    labelled = sum(v for k, v in roles.items() if k in ROLES)
    if not named or not labelled:
        return
    first, then = named[0], [f"{ROLES[k]} ({_pct(roles[k], labelled)}%)" for k in named[1:3]]
    view["sub"]["roles"] = (f"{ROLES[first]} leads with {_pct(roles[first], labelled)}% of the "
                            f"{'labelled ' if roles.get('unknown') else ''}jobs"
                            + (f", then {' and '.join(then)}" if then else "")
                            + (f". {_n(roles['unknown'])} not labelled yet" if roles.get("unknown") else ""))
    view["tables"]["roles"] = {"cols": ["Jobs", "Share"], "rows": [
        [label, _n(n), f"{_pct(n, labelled)}%" if label != NOT_LABELLED else ""] for label, n in rows]}


def _sizes(view: dict) -> None:
    """Open IT jobs by the employer's size, smallest first, unknown last."""
    size = dict(latest("by_company_size"))
    known = sum(size.get(k, 0) for k in SIZES)
    rows = [(SIZE_LABELS[k], size.get(k, 0)) for k in SIZES] if known else []
    rows += [(SIZE_UNKNOWN, size["unknown"])] if known and size.get("unknown") else []
    view["data"]["size"] = rows
    if not known:
        return
    small, big = sum(size.get(k, 0) for k in SIZES[:3]), sum(size.get(k, 0) for k in SIZES[5:])
    view["sub"]["size"] = (f"Where the size is known ({_n(known)} of {_n(known + size.get('unknown', 0))} jobs): "
                           f"{_pct(small, known)}% are at companies of up to 100 people, {_pct(big, known)}% over 500")
    view["tables"]["size"] = {"cols": ["Open IT jobs", "Where the size is known"], "rows": [
        [label, _n(n), f"{_pct(n, known)}%" if label != SIZE_UNKNOWN else ""] for label, n in rows]}


def _levels_vs_you(view: dict, mine: float) -> None:
    """Per level, the ads that state the years asked: within your experience or more, and the median."""
    by = dict(latest("years_by_band"))
    levels = []
    for band in ("entry", "mid", "senior"):
        counts = {int(k.split("|")[1]): v for k, v in by.items() if k.split("|")[0] == band}
        if n := sum(counts.values()):
            within = sum(v for y, v in counts.items() if y <= mine)
            levels.append((band, within, n - within, _median(counts)))
    view["data"]["levels"] = {"series": [{"label": f"Up to {_years(mine)}", "color": "series-1"},
                                         {"label": "More", "color": "chart-context"}],
                              "rows": [[BAND_LABELS[b], [w, more]] for b, w, more, _ in levels]}
    if not levels:
        return
    view["legend"]["levels"] = [(f"Up to {_years(mine)}", "series-1"), ("More", "chart-context")]
    view["sub"]["levels"] = (f"With {_years(mine)} you have what " + ", ".join(
        f"{_pct(w, w + more)}% of the {BAND_PROSE[b]}" for b, w, more, _ in levels)
        + " ads ask for (medians: " + ", ".join(f"{m:g}" for *_, m in levels) + " years)")
    view["tables"]["levels"] = {"cols": [f"Up to {_years(mine)}", "More", "Median asked"],
                                "rows": [[BAND_LABELS[b], _n(w), _n(more), _years(m)] for b, w, more, m in levels]}


def _fit_by_tech(view: dict) -> None:
    """Claude's average score for the open jobs asking for each technology (the 15 with the most rated jobs, at
    least FIT_TECH_MIN each), best first, against the average of the rated jobs that name any technology."""
    n_by, avg_by, good_by = dict(latest("fit_tech_n")), dict(latest("fit_tech_avg")), dict(latest("fit_tech_good"))
    mean = dict(latest("rated_stack_avg")).get("")
    shown = sorted((t for t, n in n_by.items() if n >= FIT_TECH_MIN and t.lower() not in GENERIC_TECH),
                   key=lambda t: -n_by[t])[:15]
    shown.sort(key=lambda t: -avg_by[t])
    view["data"]["fit_tech"] = [(t, round(avg_by[t], 2), n_by[t], good_by.get(t, 0)) for t in shown] if mean else []
    view["data"]["fit_mean"] = round(mean, 2) if mean else None
    if not mean or len(shown) < 2:
        return
    good = config().thresholds.digest_min
    best, worst = shown[0], shown[-1]
    view["sub"]["fit_tech"] = (f"Jobs asking for {best} suit you best ({avg_by[best]:.1f} on average), {worst} least "
                               f"({avg_by[worst]:.1f}). The dashed line: {mean:.1f}, all the rated open jobs that "
                               f"name a technology")
    view["legend"]["fit_tech"] = [("Above the average", "series-1"), ("Below it", "ramp-1")]
    view["tables"]["fit_tech"] = {"cols": ["Average (0-10)", "Rated jobs", f"Rated {good:g} or more"], "rows": [
        [t, f"{a:.1f}", _n(n), f"{_n(g)} ({_pct(g, n)}%)"] for t, a, n, g in view["data"]["fit_tech"]]}


def _skill_gaps(view: dict, profile) -> None:
    """What the open jobs you nearly fit ask for that your preferred stack doesn't list, marked by how close it is
    to you: in your CV already, on your learning list, new, or on your avoid list."""
    p = profile.preferences
    have, learn, avoid = (profile_techs(x) for x in (p.preferred_stack, p.open_to_learn, p.avoid_stack))
    near = dict(latest("near_fit_jobs")).get("", 0)
    gaps = []
    for t, n in latest("near_fit_tech"):
        k = t.lower()
        if k not in have and k not in GENERIC_TECH and len(gaps) < 15:
            kind = ("avoid" if k in avoid else "learn" if k in learn
                    else "cv" if cv_mentions(profile.cv_markdown or "", t) else "new")
            gaps.append((t, n, kind))
    view["data"]["gaps"] = [(t, n, GAP_KINDS[kind][1]) for t, n, kind in gaps]
    if not gaps or not near:
        return
    top, n_top, _ = gaps[0]
    strong = config().thresholds.instant_alert_min
    view["sub"]["gaps"] = (f"What the {_n(near)} open jobs you nearly fit (rated {NEAR_FIT_MIN:g} to "
                           f"{strong - 0.1:g}) ask for beyond your preferred stack. {top} would open the most: "
                           f"{_n(n_top)} of them")
    view["legend"]["gaps"] = [GAP_KINDS[k] for k in GAP_KINDS if any(kind == k for *_, kind in gaps)]
    view["tables"]["gaps"] = {"cols": ["Jobs you nearly fit", "Of those jobs", "You"], "rows": [
        [t, _n(n), f"{_pct(n, near)}%", GAP_KINDS[kind][0]] for t, n, kind in gaps]}


def weekly_matches(weeks: int = 12) -> list[tuple[str, int, int, str]]:
    """(week's Monday, good, strong, note) for the last `weeks` weeks since Job Radar started finding new jobs: new IT
    jobs rated digest_min up to a strong match, and strong ones (instant_alert_min), by the week they were found. The
    start-up baseline is left out: those jobs weren't new. `note` marks a week counted only in part: the one Job Radar
    started in, and the current one."""
    th = config().thresholds
    today = utcnow().date()
    start = today - timedelta(days=today.weekday(), weeks=weeks - 1)
    counts = {start + timedelta(weeks=i): [0, 0] for i in range(weeks)}
    new_it = (JobCluster.prefilter_pass.is_(True), JobCluster.is_baseline.is_(False))
    with session_scope() as s:
        first = s.scalar(select(func.min(JobCluster.first_seen_at)).where(*new_it))
        for seen, score in s.execute(select(JobCluster.first_seen_at, JobCluster.overall_score).where(
                *new_it, JobCluster.first_seen_at >= datetime(start.year, start.month, start.day),
                JobCluster.overall_score >= th.digest_min)):
            if (week := counts.get(seen.date() - timedelta(days=seen.weekday()))) is not None:
                week[score >= th.instant_alert_min] += 1
    if first is None:
        return []
    first_week = first.date() - timedelta(days=first.weekday())
    current = today - timedelta(days=today.weekday())
    return [(week.isoformat(), good, top,
             "so far" if week == current else "Job Radar started that week" if week == first_week else "")
            for week, (good, top) in sorted(counts.items()) if week >= first_week]


def _weekly(view: dict) -> None:
    th = config().thresholds
    weeks = weekly_matches()
    good, strong = f"{th.digest_min:g} to {th.instant_alert_min - 0.1:g}", f"{th.instant_alert_min:g} or more"
    view["data"]["weekly"] = {"series": [{"label": good, "color": "ramp-1"}, {"label": strong, "color": "series-1"}],
                              "rows": [[w, [g, s]] for w, g, s, _ in weeks], "notes": {w: n for w, *_, n in weeks if n}}
    if not weeks:
        return
    view["legend"]["weekly"] = [(good, "ramp-1"), (strong, "series-1")]
    full = [(g, s) for _, g, s, note in weeks if not note]  # weeks counted in part would pull the average down
    if full:
        per_week, strong_week = sum(g + s for g, s in full) / len(full), sum(s for _, s in full) / len(full)
        view["sub"]["weekly"] = (f"About {per_week:.0f} good match{'' if round(per_week) == 1 else 'es'} a week, "
                                 f"{strong_week:.1f} of them strong, over "
                                 f"the last {len(full)} full week{'s' if len(full) != 1 else ''}"
                                 + (f". This week so far: {weeks[-1][1] + weeks[-1][2]}" if weeks[-1][3] else ""))
    view["tables"]["weekly"] = {"cols": [good, strong, "Total"], "rows": [
        [f"Week of {_day(w)}" + (f" ({note})" if note else ""), _n(g), _n(s), _n(g + s)] for w, g, s, note in weeks]}


def _day(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {MONTHS[d.month - 1]}"


def _pairs(view: dict, have: set[str]) -> dict:
    """The "go together" heatmap (an HTML table, drawn by the template): per pair of the most asked technologies, the
    open jobs asking for both; your preferred stack marked."""
    totals = dict(latest("pair_techs"))
    both = dict(latest("tech_pairs"))
    techs = list(totals)
    if len(techs) < 2:
        return {}

    def n(a: str, b: str) -> int:
        return int(both.get("|".join(sorted((a, b))), 0))

    top = max(n(a, b) for a, b in combinations(techs, 2)) or 1
    rows = []
    for a in techs:
        cells = []
        for b in techs:
            k = n(a, b)
            cells.append(None if a == b else {
                "n": k, "v": round(k / top, 3),
                "title": (f"{a} and {b}: {k} open job{'s' if k != 1 else ''} ask for both, {_pct(k, totals[a])}% of "
                          f"the {_n(totals[a])} {a} jobs and {_pct(k, totals[b])}% of the {_n(totals[b])} {b} jobs")
                if k else f"No open job asks for both {a} and {b}"})
        partners = sorted((b for b in techs if b != a and n(a, b)), key=lambda b: -n(a, b))[:3]
        rows.append({"tech": a, "total": int(totals[a]), "mine": a.lower() in have, "cells": cells,
                     "partners": ", ".join(f"{b} ({n(a, b)})" for b in partners)})
    ranked = sorted(combinations(techs, 2), key=lambda p: -n(*p))[:3]
    view["sub"]["pairs"] = "Asked for together most: " + ", ".join(f"{a} + {b} ({n(a, b)})" for a, b in ranked)
    yours = next((r for r in rows if r["mine"] and r["partners"]), None)
    if yours:
        view["sub"]["pairs"] += f". Your {yours['tech']} comes most with {yours['partners']}"
    return {"techs": [(r["tech"], r["mine"]) for r in rows], "rows": rows}


def dashboard() -> dict:
    """What the market page shows, from the latest snapshots: `data` for the charts (also handed to the page's script),
    the stat tiles in `kpi`, each newer chart's takeaway in `sub`, their table views in `tables` and legends in `legend`
    (label, CSS colour variable), and the "go together" heatmap in `pairs`."""
    from jobradar.pipeline.notify import METRIC_LABELS
    from jobradar.settings import load_profile

    open_series, new_series = series("open_it_jobs", days=120), series("new_it_jobs", days=120)
    data: dict = {
        "open": [(d.isoformat(), v) for d, v in open_series],
        "events": coverage_events([d for d, _ in open_series]),
        "new": [(d.isoformat(), v) for d, v in new_series],
        "cities": _cities(latest("by_city")), "seniority": _levels(latest("by_seniority")), "recede": RECEDE,
    }
    with session_scope() as s:  # snapshots keep normalised names ("globallogic"); show the company's own
        names = dict(s.execute(select(Company.norm_name, Company.name).where(
            Company.norm_name.in_([k for k, _ in latest("top_companies")]))).all())
    sub: dict[str, str] = {}
    tables: dict[str, dict] = {}
    legend: dict[str, list[tuple[str, str]]] = {}
    view = {"data": data, "sub": sub, "tables": tables, "legend": legend}
    profile = load_profile()
    _companies(view, names)
    _roles(view)
    _sizes(view)
    _levels_vs_you(view, profile.preferences.years_experience)
    _weekly(view)
    _fit_by_tech(view)
    _skill_gaps(view, profile)
    pairs = _pairs(view, profile_techs(profile.preferences.preferred_stack))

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
    mine = profile.preferences.years_experience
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
           "company": next(((name, sum(parts)) for name, parts in data["companies"]["rows"]), None),
           "salary": (salary, _pct(salary, opened[-1])) if salary is not None and opened else None}
    return {"data": data, "kpi": kpi, "sub": sub, "tables": tables, "legend": legend, "pairs": pairs}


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
