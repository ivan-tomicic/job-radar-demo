"""Cross-source deduplication: postings of the same real job are grouped into one JobCluster."""

from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import urlsplit

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobradar.db.models import JobCluster, Posting
from jobradar.geo import detect_cities
from jobradar.settings import config
from jobradar.util import canonical_url, norm_company, norm_title, utcnow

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


def _canon(title: str | None) -> str:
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
    x, y = _canon(a), _canon(b)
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
    parts = urlsplit(canonical_url(url if "//" in url else "https://" + url.lstrip("/")))
    if parts.query:  # /jobs?id=123
        return True
    last = parts.path.strip("/").rsplit("/", 1)[-1].lower()
    return bool(last) and last not in _GENERIC_APPLY_PAGES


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
                or _listed_apart(s, c, posting, th.dedup_title_score)):
            continue
        best, best_score = c, score

    # Same external apply URL (e.g. a MojPosao ad pointing at the company's ATS posting) is a hard match, unless it's
    # just the company's careers page, which every one of its jobs links to.
    if best is None and posting.apply_url and _specific_apply_url(posting.apply_url):
        target = canonical_url(posting.apply_url)
        for p in s.scalars(select(Posting).where(Posting.apply_url.is_not(None), Posting.cluster_id.is_not(None))).all():
            if p.id != posting.id and canonical_url(p.apply_url) == target:
                best = s.get(JobCluster, p.cluster_id)
                if best is not None:
                    break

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
