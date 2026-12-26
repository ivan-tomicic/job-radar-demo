"""Cross-source deduplication: postings of the same real job are grouped into one JobCluster."""

from __future__ import annotations

import re
from datetime import timedelta

from rapidfuzz import fuzz
from sqlalchemy import literal, or_, select
from sqlalchemy.orm import Session

from jobradar.db.models import Company, JobCluster, Posting
from jobradar.geo import REGIONS, detect_cities
from jobradar.settings import config
from jobradar.util import canonical_url, norm_company, norm_title, split_url, utcnow

EVERGREEN_TITLE = (
    "open application", "otvorena prijava", "general application", "spontaneous application", "open applications",
    "talent pool", "baza kandidata", "otvoreni natječaj", "otvoreni natjecaj", "inicijalna prijava", "join our team",
)


def is_evergreen_title(title: str) -> bool:
    t = norm_title(title)
    return any(norm_title(k) in t for k in EVERGREEN_TITLE)


def _description_len(p: Posting) -> int:
    return len(p.description or "")


def _best_key(p: Posting) -> tuple[bool, int]:
    """Which posting represents a job (what Claude reads and the emails show): a copy in Croatia, or with no country
    known, before one abroad (Elixirr lists the same job for Cape Town and Zagreb), then the longest description."""
    return p.country in (None, "Croatia"), _description_len(p)


_TITLE_SYNONYMS = ((re.compile(r"\bsr\b"), "senior"), (re.compile(r"\bjr\b"), "junior"),
                   (re.compile(r"\bfront end\b"), "frontend"), (re.compile(r"\bback end\b"), "backend"),
                   (re.compile(r"\bfull stack\b"), "fullstack"))


def canon_title(title: str | None) -> str:
    """A title for comparing: normalised, spelling variants made one ("Sr" = "Senior", "Front end" = "Frontend")."""
    t = norm_title(title)
    for rx, rep in _TITLE_SYNONYMS:
        t = rx.sub(rep, t)
    return t


def title_match(a: str | None, b: str | None, near: int) -> float | None:
    """How surely two titles name the same job (higher is surer), or None when they name different jobs.

    Same job: equal titles; titles spelled almost alike (token_sort_ratio >= near: "Front-end Developer" /
    "Frontend Developer"); or one title holding all the other's words ("Full Stack Developer" / "Full Stack Developer
    (Python/Next.js)", the shorter having two words at least). Until 2026-12-06 this was token_set_ratio >= 88, which
    the shared words decide: "Junior PHP Developer" / "Junior Java Developer" scored 88.9 and "Senior Back End
    Engineer" / "Senior QA Engineer" 90.9, so different jobs at one company were folded into one and never rated."""
    x, y = canon_title(a), canon_title(b)
    if not x or not y:
        return None
    if x == y:
        return 300.0
    sort = fuzz.token_sort_ratio(x, y)
    if sort >= near:
        return 200.0 + sort
    wx, wy = set(x.split()), set(y.split())
    if min(len(wx), len(wy)) >= 2 and (wx <= wy or wy <= wx):
        return 100.0 + sort
    return None


def _listed_apart(s: Session, c: JobCluster, posting: Posting, near: int) -> bool:
    """The posting's own source lists another, differently titled job of this cluster in the same run: two openings
    (Infobip's "Mid Backend Engineer" and "Mid Data Backend Engineer"), not one job named twice."""
    for title, seen in s.execute(select(Posting.title, Posting.last_seen_at).where(
            Posting.cluster_id == c.id, Posting.source_id == posting.source_id, Posting.status == "open",
            Posting.id != posting.id)):
        same = (title_match(title, posting.title, near) or 0) >= 200
        if not same and seen and posting.last_seen_at and abs(seen - posting.last_seen_at) < timedelta(hours=1):
            return True
    return False


_GENERIC_APPLY_PAGES = {"careers", "career", "karijere", "karijera", "jobs", "job", "posao", "poslovi", "zaposlenje",
                        "karriere", "join-us", "joinus", "work-with-us", "open-positions", "otvorene-pozicije", "apply",
                        "prijava", "en", "hr"}


def _specific_apply_url(url: str) -> bool:
    """An apply link that names one job, not a company's careers page (Solvd sends every job to /karriere)."""
    parts = split_url(canonical_url(url if "//" in url else "https://" + url.lstrip("/")))
    if parts is None:
        return False
    if parts.query:  # /jobs?id=123
        return True
    last = parts.path.strip("/").rsplit("/", 1)[-1].lower()
    return bool(last) and last not in _GENERIC_APPLY_PAGES


def _linked_job(s: Session, posting: Posting, near: int) -> JobCluster | None:
    """The job of the very ad this posting links to, or of an ad linking to this one. A board's copy of an ad points
    to the original on the company's site and may name the employer its own way (cybersecurityjobsite's "Aircash.eu"
    for Aircash's TalentLyft ad), so company and title alone don't find it. Only a link that names one job counts
    (careers pages that give every job the same address name several), and the titles must agree."""
    jobs: set[int] = set()
    for mine, theirs in ((posting.apply_url, Posting.url), (posting.url, Posting.apply_url)):
        if not mine or not _specific_apply_url(mine):
            continue
        target = canonical_url(mine if "//" in mine else "https://" + mine.lstrip("/"))
        host = parts.netloc if (parts := split_url(target)) else ""
        if not host:
            continue
        rows = s.execute(select(theirs, Posting.cluster_id).where(
            Posting.id != posting.id, Posting.cluster_id.is_not(None), theirs.contains(host))).all()
        jobs |= {cid for link, cid in rows if link and canonical_url(link) == target}
    if len(jobs) != 1:
        return None
    c = s.get(JobCluster, jobs.pop())
    return c if c is not None and title_match(posting.title, c.title, near) is not None else None


def _same_apply_job(s: Session, posting: Posting, near: int) -> JobCluster | None:
    """The job of another posting with the same job-specific apply link (a MojPosao ad pointing at the company's ATS
    posting, under the employer's name spelled another way). The titles must agree, as for _linked_job: a link that
    looks like one job's can be every job's: Erste's "Cloud inženjer" joined its "Business Developer" through
    local.erstebank.hr/app/human-resources (each job's id was in the #fragment), so it was never judged as itself."""
    def key(url: str) -> str:
        return canonical_url(url if "//" in url else "https://" + url.lstrip("/"))  # "firma.hr/jobs/1" has no scheme

    target = key(posting.apply_url or "")
    host = parts.netloc if (parts := split_url(target)) else ""
    if not host:
        return None
    best, best_score = None, 0.0
    for link, cid in s.execute(select(Posting.apply_url, Posting.cluster_id).where(
            Posting.id != posting.id, Posting.cluster_id.is_not(None), Posting.apply_url.contains(host))):
        if not link or key(link) != target or (best is not None and cid == best.id):
            continue
        c = s.get(JobCluster, cid)
        score = title_match(posting.title, c.title, near) if c is not None else None
        if score is not None and score > best_score and not _listed_apart(s, c, posting, near):
            best, best_score = c, score
    return best


def _same_place(s: Session, c: JobCluster, posting: Posting, posting_cities: set[str]) -> bool:
    """Different primary cities split jobs, unless one posting lists several cities ("Zagreb, Rijeka" vs "Rijeka"),
    or both are remote (some employers list one remote job once per city)."""
    if not (posting.city and c.city and posting.city != c.city):
        return True
    cities, remote = {c.city}, False
    for loc, remote_type in s.execute(select(Posting.location, Posting.remote_type).where(Posting.cluster_id == c.id)):
        cities |= detect_cities(loc)
        remote = remote or remote_type == "remote"
    return bool(posting_cities & cities) or (remote and posting.remote_type == "remote")


def _one_country(country: str | None) -> bool:
    return bool(country) and country not in REGIONS


def _countries_apart(s: Session, c: JobCluster, posting: Posting, score: float) -> bool:
    """A job placed in one country is not a job placed only in others, unless the titles are spelled alike (Elixirr
    lists one "Data Engineer" for Cape Town and for Rijeka). Until 2026-12-22 a title holding all the other's words
    was enough: EPAM's Croatian "Senior AI Solutions Engineer with Python" joined its "Senior Python Engineer with AI"
    in Lviv, and the Croatian job went by the Ukrainian ad's title."""
    if score >= 200 or not _one_country(posting.country):
        return False
    theirs = set(s.scalars(select(Posting.country).where(Posting.cluster_id == c.id, Posting.id != posting.id)))
    return bool(theirs) and all(_one_country(x) for x in theirs) and posting.country not in theirs


# Words that alone don't name an employer: "IT" / "IT Consulting" is no match.
_GENERIC_NAMES = {
    "it", "the", "and", "group", "grupa", "digital", "tech", "technology", "technologies", "solutions", "software",
    "consulting", "services", "systems", "global", "international", "croatia", "hrvatska", "zagreb", "labs", "studio",
    "agency", "media", "data", "cloud", "web", "dev", "company", "team", "jobs", "careers", "hr", "eu", "com",
    "unknown",
}
_DOMAIN_NOISE = {"www", "jobs", "careers", "career", "karijere", "com", "co", "net", "org"}


def name_variant(a: str, b: str) -> bool:
    """Two forms of one employer's name: the shorter's words begin or end the longer's ("orqa" / "orqa fpv", "epam" /
    "epam systems", "ericsson nikola tesla" / "ent ericsson nikola tesla")."""
    short, long_ = sorted((a.split(), b.split()), key=len)
    if not short or len(short) == len(long_):
        return False
    name = " ".join(short)
    if len(name) < 3 or name in _GENERIC_NAMES:
        return False
    return long_[:len(short)] == short or long_[-len(short):] == short


def _domain_words(domain: str | None) -> set[str]:
    labels = (domain or "").lower().split(".")[:-1]  # without the top-level domain
    return {x for x in labels if x not in _DOMAIN_NOISE}


def _domains_differ(s: Session, c: JobCluster, posting: Posting) -> bool:
    """Both employers have a known website and the two have nothing in common (span.eu / spanware.hr)."""
    mine = s.get(Company, posting.company_id) if posting.company_id else None
    theirs = s.get(Company, c.company_id) if c.company_id else None
    a, b = _domain_words(mine.domain if mine else None), _domain_words(theirs.domain if theirs else None)
    return bool(a and b and not a & b)


def _variant_job(s: Session, posting: Posting, company_norm: str, window_start, posting_cities: set[str],
                 near: int) -> JobCluster | None:
    """The job under another form of the employer's name: "Orqa" on its careers page is "Orqa FPV" on LinkedIn, and
    until 2026-12-21 each was a job of its own (rated and emailed twice: F24, Alfatec). Stricter than one name: the
    titles spelled alike at least, and the places and websites agreeing."""
    cn = JobCluster.company_norm
    rows = s.scalars(select(JobCluster).where(
        JobCluster.last_seen_at >= window_start, cn != company_norm, cn.not_like("%[merged into%"),
        or_(cn.like(company_norm + " %"), cn.like("% " + company_norm),
            literal(company_norm).like(cn + " %"), literal(company_norm).like("% " + cn)))).all()
    best, best_score = None, 0.0
    for c in rows:
        if not name_variant(c.company_norm, company_norm):
            continue
        score = title_match(posting.title, c.title, near)
        if (score is None or score < 200 or score <= best_score
                or not _same_place(s, c, posting, posting_cities) or _listed_apart(s, c, posting, near)
                or _domains_differ(s, c, posting)):
            continue
        best, best_score = c, score
    return best


def assign_cluster(s: Session, posting: Posting) -> JobCluster:
    """Attach `posting` to an existing cluster (same company, similar title, compatible city) or create one."""
    th = config().thresholds
    company_norm = norm_company(posting.company_name) or "unknown"
    title_norm = norm_title(posting.title)
    window_start = utcnow() - timedelta(days=th.dedup_window_days)

    best: JobCluster | None = None
    best_score = 0.0
    candidates = []
    if company_norm != "unknown":  # never merge anonymous postings with each other by title alone
        candidates = s.scalars(
            select(JobCluster).where(JobCluster.company_norm == company_norm, JobCluster.last_seen_at >= window_start)
        ).all()
    posting_cities = detect_cities(posting.location) | ({posting.city} if posting.city else set())
    for c in candidates:
        score = title_match(posting.title, c.title, th.dedup_title_score)
        if (score is None or score <= best_score or not _same_place(s, c, posting, posting_cities)
                or _countries_apart(s, c, posting, score) or _listed_apart(s, c, posting, th.dedup_title_score)):
            continue
        best, best_score = c, score

    # Same external apply URL (e.g. a MojPosao ad pointing at the company's ATS posting) under an agreeing title,
    # unless it's just the company's careers page, which every one of its jobs links to.
    if best is None and posting.apply_url and _specific_apply_url(posting.apply_url):
        best = _same_apply_job(s, posting, th.dedup_title_score)
    if best is None:
        best = _linked_job(s, posting, th.dedup_title_score)
    if best is None and company_norm != "unknown":
        best = _variant_job(s, posting, company_norm, window_start, posting_cities, th.dedup_title_score)

    if best is None:
        best = JobCluster(
            company_id=posting.company_id,
            company_norm=company_norm,
            title=posting.title,
            title_norm=title_norm,
            city=posting.city,
            mode=posting.mode,
            first_seen_at=posting.first_seen_at,
            last_seen_at=posting.last_seen_at,
            status="open",
            is_baseline=posting.is_baseline,
            is_evergreen=is_evergreen_title(posting.title),
        )
        s.add(best)
        s.flush()
        best.best_posting_id = posting.id
    else:
        best.last_seen_at = max(best.last_seen_at, posting.last_seen_at)
        best.status = "open"
        if best.company_id is None and posting.company_id:
            best.company_id = posting.company_id
        if not best.city and posting.city:
            best.city = posting.city
        # A non-baseline sighting doesn't make a baseline job "new"; but a baseline sighting can't un-new a job.
        current_best = s.get(Posting, best.best_posting_id) if best.best_posting_id else None
        if current_best is None or _best_key(posting) > _best_key(current_best):
            best.best_posting_id = posting.id
    posting.cluster_id = best.id
    return best


def refresh_cluster_status(s: Session, cluster: JobCluster) -> None:
    """Open while any posting is open; closed when all are. Evergreen (never emailed) once it's been open longer than
    `evergreen_days`: by our own first sighting, or by the posting date when every place listing it shows an old one
    (e.g. itjobscroatia jobs from 2021 still up). A fresh date anywhere (a re-advertised job) keeps it alertable."""
    rows = s.execute(select(Posting.status, Posting.posted_at).where(Posting.cluster_id == cluster.id)).all()
    cluster.status = "open" if any(st == "open" for st, _ in rows) else "closed"
    if cluster.status != "open":
        return
    too_old = timedelta(days=config().thresholds.evergreen_days)
    dates = [d for _, d in rows if d is not None]
    cluster.is_evergreen = bool(
        is_evergreen_title(cluster.title)
        or utcnow() - cluster.first_seen_at > too_old
        or (dates and utcnow() - max(dates) > too_old)
    )
