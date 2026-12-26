"""Run one source: list → upsert/diff → details → close → cluster → prefilter → queue for Claude.

The "active new posting" logic lives here:
  * first successful run of a source = baseline (stored, scored, but no instant alerts)
  * later unseen postings = new
  * complete listings close postings missing for N runs; reappearing postings are reposts
  * expiry dates and staleness close postings on incremental sources

Network I/O never happens inside a DB transaction: SQLite allows one writer, and the usage ledger writes
from its own sessions while requests are in flight. The run is split into short transactional phases, so an
interrupted run also keeps whatever it had already saved.
"""

from __future__ import annotations

import logging
import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from jobradar.db.models import Company, CompanyChannel, JobCluster, LLMTask, Posting, Source, SourceRun
from jobradar.db.session import session_scope
from jobradar.fetch.types import BudgetExceeded
from jobradar.pipeline.dedup import assign_cluster, is_evergreen_title, refresh_cluster_status, title_match
from jobradar.pipeline.prefilter import is_scope_rejection, scope_prefilter, title_prefilter
from jobradar.settings import config, load_profile
from jobradar.sources.base import Listing, PostingDraft, RunContext, get_adapter
from jobradar.util import canonical_url, domain_of, norm_company, norm_title, parse_dt, sha, slug_like, utcnow

log = logging.getLogger(__name__)

MUTABLE_FIELDS = (
    "title", "company_name", "location", "city", "country", "employment_type", "seniority", "salary_min",
    "salary_max", "salary_currency", "salary_period", "salary_text", "expires_at", "apply_url", "lang",
)
MAX_DETAIL_TRIES = 3  # runs that may fetch a posting's page without getting a description out of it
FULL_TEXT_CHARS = 300  # a description longer than this is the job's text, not a title or a one-line preview
# An incremental source's good jobs that are listed nowhere else get their own page checked (adapter.still_open):
# once not seen for `after_days`, then every `every_days`, at most `max_per_run` a run, best rated first.
RECHECK_DEFAULTS = {"after_days": 2, "every_days": 3, "max_per_run": 10, "min_score": None}


@dataclass
class RunStats:
    source_key: str
    status: str = "ok"
    seen: int = 0
    new: int = 0
    reopened: int = 0
    closed: int = 0
    details: int = 0
    requests: int = 0
    queued_triage: int = 0
    error: str | None = None
    notes: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ companies


def link_company(s: Session, name: str | None, *, channel: str, ref: str | None, website: str | None,
                 discovered_via: str) -> Company | None:
    norm = norm_company(name)
    if not norm:
        return None
    company = s.scalar(select(Company).where(Company.norm_name == norm))
    now = utcnow()
    if company is None:
        company = Company(name=name.strip(), norm_name=norm, status="harvested", discovered_via=discovered_via)
        s.add(company)
        s.flush()
    if website and not company.website and "linkedin.com" not in website and "mojposao" not in website:
        company.website = website
        company.domain = company.domain or domain_of(website)
    ref = ref or discovered_via
    ch = s.scalar(select(CompanyChannel).where(
        CompanyChannel.company_id == company.id, CompanyChannel.channel == channel, CompanyChannel.ref == ref))
    if ch is None:
        ch = CompanyChannel(company_id=company.id, channel=channel, ref=ref, first_seen_at=now)
        s.add(ch)
    ch.last_seen_at = now
    ch.postings_seen = (ch.postings_seen or 0) + 1
    return company


# ------------------------------------------------------------------ postings


def _apply_draft(p: Posting, d: PostingDraft) -> None:
    for f in MUTABLE_FIELDS:
        v = getattr(d, f)
        if f == "title" and slug_like(v) and p.title and not slug_like(p.title):
            continue  # a list that only knows URL slugs must not undo the real title read from the job's page
        if f == "country" and d.country_assumed and p.location:
            continue  # a list without places takes every job for Croatian; this one's page said where it is
        if v not in (None, ""):
            setattr(p, f, v)
    if d.remote_type and d.remote_type != "unknown":
        p.remote_type = d.remote_type
    if d.posted_at and not p.posted_at:
        p.posted_at = d.posted_at
    if d.description and (d.details_complete or not p.details_fetched):
        p.description = d.description
        p.description_hash = sha(d.description)
    if d.details_complete:
        p.details_fetched = True
    if d.tags:
        p.tags = list(dict.fromkeys((p.tags or []) + d.tags))
    if d.raw:
        p.raw = {**(p.raw or {}), **d.raw}


def _follow_rename(s: Session, p: Posting, old_title: str | None) -> None:
    """A job named after this posting takes the posting's new title. Until 2026-12-22 only a URL slug gave way to the
    real title, and renamed ads left their jobs under the old name: Vertiv's "Global Controls Engineer" became
    "Product Senior Controls Engineer" on its page, but stayed "Global Controls Engineer" here.
    The same title spelled another way is no rename: a list often gives a rougher copy of the page's title (no
    accents, lower case, cut short), and the job keeps the better one. A job renamed into another one (neither title
    holds the other's words) is judged again, as a new job would be."""
    c = s.get(JobCluster, p.cluster_id) if p.cluster_id and old_title and p.title != old_title else None
    if c is None or c.title != old_title:
        return
    slug = slug_like(old_title)
    score = None if slug else title_match(old_title, p.title, config().thresholds.dedup_title_score)
    if score is not None and score >= 200:
        return
    c.title, c.title_norm = p.title, norm_title(p.title)
    if slug or score is not None or c.best_posting_id != p.id:
        return
    ok_t, why_t = title_prefilter(p.title, p.tags)
    ok_s, why_s = scope_prefilter(country=p.country, remote_type=p.remote_type, mode=p.mode,
                                  profile_mode=load_profile().mode)
    c.prefilter_pass, c.prefilter_reason = ok_t and ok_s, why_t if not ok_t else why_s
    c.triage_score, c.overall_score, c.verdict = None, None, None
    if c.prefilter_pass:
        enqueue(s, "triage", c.id, priority=55)
    log.info("job %d renamed %r -> %r: judged again", c.id, old_title, p.title)


def upsert_posting(s: Session, src: Source, d: PostingDraft, *, baseline: bool) -> tuple[Posting, str]:
    """Returns (posting, outcome) where outcome ∈ new | seen | reopened."""
    now = utcnow()
    p = s.scalar(select(Posting).where(Posting.source_id == src.id, Posting.external_id == d.external_id))
    if p is None:
        p = Posting(
            source_id=src.id,
            external_id=d.external_id,
            url=d.url,
            title=d.title,
            first_seen_at=now,
            last_seen_at=now,
            status="open",
            is_baseline=baseline,
            mode=d.raw.get("query_mode") or src.mode,
            remote_type="unknown",
        )
        _apply_draft(p, d)
        company = link_company(s, d.company_name, channel=src.adapter, ref=d.company_url, website=d.company_url,
                               discovered_via=src.key)
        p.company_id = company.id if company else None
        s.add(p)
        s.flush()
        return p, "new"
    outcome = "seen"
    if p.status == "closed":
        p.status, p.closed_at = "open", None
        p.reopen_count = (p.reopen_count or 0) + 1
        outcome = "reopened"
    p.last_seen_at, p.missing_runs = now, 0
    if not d.stub:
        old_title = p.title
        _apply_draft(p, d)
        _follow_rename(s, p, old_title)
        if src.adapter == "careers" and d.url:
            # A careers page's job can keep its posting under a new address (careers.executor.settle_ids): follow it,
            # or its page would be read at the old one.
            p.url = d.url
    return p, outcome


def _draft_from_posting(p: Posting) -> PostingDraft:
    return PostingDraft(
        external_id=p.external_id, url=p.url, title=p.title, company_name=p.company_name, location=p.location,
        city=p.city, country=p.country, remote_type=p.remote_type, description=p.description, raw=dict(p.raw or {}),
        tags=list(p.tags or []), apply_url=p.apply_url,
    )


def _rejudge(s: Session, p: Posting, stats: RunStats) -> None:
    """A job judged on a title or a one-line preview is judged again now that this posting has its full text, unless
    it was judged on another copy's full text already."""
    c = s.get(JobCluster, p.cluster_id) if p.cluster_id else None
    if c is None or c.triage_score is None or c.status != "open":
        return
    if c.best_posting_id not in (None, p.id):
        best = s.get(Posting, c.best_posting_id)
        if best is not None and len(best.description or "") > FULL_TEXT_CHARS:
            return
    c.best_posting_id = p.id
    c.triage_score, c.overall_score, c.verdict = None, None, None
    if enqueue(s, "triage", c.id, priority=55):
        stats.notes.append(f"re-triage {c.id}: full description arrived")


def _recheck_candidates(s: Session, src: Source, cfg) -> list[tuple[int, PostingDraft]]:
    """Postings of an incremental source whose own page should be checked: only time closes them otherwise (LinkedIn
    searches see a job on the day it's posted, then `stale_days` keep it open a month after it's filled). Only jobs
    worth an email, that the user hasn't set aside, listed by no other source (which would close them itself)."""
    opts = (src.config or {}).get("recheck_open", {})
    if opts is False:
        return []
    o = {**RECHECK_DEFAULTS, **(opts if isinstance(opts, dict) else {})}
    now = utcnow()
    other = aliased(Posting)
    rows = s.scalars(
        select(Posting).join(JobCluster, JobCluster.id == Posting.cluster_id).where(
            Posting.source_id == src.id, Posting.status == "open",
            Posting.last_seen_at < now - timedelta(days=o["after_days"]),
            JobCluster.status == "open",
            JobCluster.overall_score >= (o["min_score"] if o["min_score"] is not None else cfg.thresholds.digest_min),
            or_(JobCluster.user_status.is_(None), JobCluster.user_status.not_in(("hidden", "rejected"))),
            ~exists().where(other.cluster_id == Posting.cluster_id, other.status == "open",
                            other.source_id != src.id),
        ).order_by(JobCluster.overall_score.desc(), Posting.id)).all()
    due: list[tuple[int, PostingDraft]] = []
    for p in rows:
        checked = parse_dt((p.raw or {}).get("open_checked_at"))
        if checked and checked > now - timedelta(days=o["every_days"]):
            continue
        due.append((p.id, _draft_from_posting(p)))
        if len(due) >= o["max_per_run"]:
            break
    return due


def close_posting(p: Posting, now) -> None:
    p.status, p.closed_at = "closed", now


def retire_source(s: Session, src: Source, reason: str, *, health: str = "superseded") -> int:
    """Switch a source off for good (e.g. another source reads the same board). Its open postings are closed, since
    nothing would ever close them otherwise; their jobs stay open if they are listed elsewhere. Returns how many."""
    now = utcnow()
    src.enabled, src.health, src.health_reason = False, health, reason[:500]
    postings = s.scalars(select(Posting).where(Posting.source_id == src.id, Posting.status == "open")).all()
    for p in postings:
        close_posting(p, now)
    s.flush()
    for cid in {p.cluster_id for p in postings if p.cluster_id}:
        if (c := s.get(JobCluster, cid)) is not None:
            refresh_cluster_status(s, c)
    return len(postings)


ATS_IDS = ("tenant", "site", "token", "subdomain", "company", "name")
_TALENTLYFT_BOARD = re.compile(r"^https?://([a-z0-9-]+)\.talentlyft\.com(?:[/?#]|$)", re.I)
_TALENTLYFT_WIDGET = re.compile(r"api\.talentlyft\.com/public/convert/job_ads\?.*?companyId=([0-9a-f-]{36})", re.I)


def board_target(adapter: str, cfg: dict | None, recipe: dict | None) -> str | None:
    """What a source actually reads ("bamboohr:decode", "talentlyft:in2", a careers page URL...), to spot two sources
    on one board."""
    r = recipe or {}
    kind = r.get("type")
    url = r.get("list_url") if kind in ("html_css", "jsonld") else r.get("url") if kind in ("json_api", "llm_extract") else None
    if url:
        # A recipe on a TalentLyft board or its widget API reads the same board as the native adapter would.
        if (m := _TALENTLYFT_BOARD.match(url)) and m.group(1).lower() not in ("api", "widget", "www"):
            return f"talentlyft:{m.group(1).lower()}"
        if m := _TALENTLYFT_WIDGET.search(url):
            return f"talentlyft:{m.group(1).lower()}"
        # www.alfatec.ai/careers and alfatec.ai/careers are one page (two sources read Alfatec's jobs twice until
        # 2026-12-21). Only here: external ids are canonical URLs, and those must not change.
        return re.sub(r"^(https?://)www\.", r"\1", canonical_url(url))
    if kind == "ats":
        adapter, cfg = r.get("ats") or adapter, r.get("config") or {}
    elif adapter == "careers":
        return None
    cfg = cfg or {}
    if adapter == "talentlyft":  # custom domains are aliases of the subdomain's board; the widget names a company
        ident = str(cfg.get("subdomain") or cfg.get("company_id") or cfg.get("site") or "").lower().rstrip("/")
    else:
        ident = "/".join(str(cfg[k]).lower().rstrip("/") for k in ATS_IDS if cfg.get(k))
    return f"{adapter}:{ident}" if ident else None


# ------------------------------------------------------------------ scheduling helpers


def _wants_full_listing(src: Source) -> bool:
    every_h = (src.config or {}).get("full_listing_every_hours")
    if not src.baseline_done:
        return True
    if not every_h:
        return False
    return src.last_full_listing_at is None or utcnow() - src.last_full_listing_at >= timedelta(hours=every_h)


def _reschedule(src: Source, ok: bool) -> None:
    now = utcnow()
    if ok:
        delay = src.cadence_minutes
    else:
        # exponential backoff on failures, capped at a day
        delay = min(24 * 60, max(30, src.cadence_minutes) * (2 ** min(src.consecutive_failures, 4)) // 2)
    jitter = random.uniform(-0.05, 0.05) * delay
    src.next_run_at = now + timedelta(minutes=delay + jitter)


# ------------------------------------------------------------------ the run (phased)


def _record_failure(source_id: int, started: datetime, stats: RunStats, ctx: RunContext, e: Exception) -> RunStats:
    from jobradar.agent.runner import ClaudeDeferred

    budget = isinstance(e, (BudgetExceeded, ClaudeDeferred))  # resource limits: skip quietly, don't degrade health
    stats.status = "skipped" if budget else "error"
    stats.error = f"{type(e).__name__}: {e}"
    stats.requests = ctx.requests
    with session_scope() as s:
        src = s.get(Source, source_id)
        s.add(SourceRun(source_id=source_id, started_at=started, finished_at=utcnow(), status=stats.status,
                        error=stats.error[:2000], requests=ctx.requests))
        if not budget:
            src.consecutive_failures += 1
            src.health = "broken" if src.consecutive_failures >= 3 else "degraded"
            src.health_reason = stats.error[:500]
        src.last_run_at = utcnow()
        _reschedule(src, ok=budget)
        if isinstance(e, ClaudeDeferred):  # try again soon after the plan window resets, not a whole cadence later
            retry = max(e.retry_at, utcnow()) + timedelta(minutes=random.uniform(10, 40))
            src.next_run_at = min(src.next_run_at, retry)
    log.warning("source %s %s: %s", stats.source_key, stats.status, stats.error)
    return stats


def run_source(source_id: int, *, router=None, max_details: int | None = None, dry_run: bool = False) -> RunStats:
    from jobradar.fetch.router import default_router

    router = router or default_router()
    cfg = config()
    profile = load_profile()
    started = utcnow()

    # ---- phase A: read state (short read-only transaction)
    with session_scope() as s:
        src = s.get(Source, source_id)
        if src is None:
            raise KeyError(f"source {source_id} not found")
        stats = RunStats(source_key=src.key)
        known = set(s.scalars(select(Posting.external_id).where(Posting.source_id == src.id)).all())
        open_titles = dict(s.execute(select(Posting.external_id, Posting.title).where(
            Posting.source_id == src.id, Posting.status == "open")).all())
        # Postings without their text yet: one that gets it from the listing is judged again (phase E).
        thin = set(s.scalars(select(Posting.external_id).where(
            Posting.source_id == src.id, func.length(func.coalesce(Posting.description, "")) <= FULL_TEXT_CHARS)))
        adapter = get_adapter(src.adapter)
        baseline = not src.baseline_done
        run_cfg = dict(src.config or {})
        if src.recipe:
            run_cfg["recipe"] = dict(src.recipe)
        run_cfg.setdefault("company_name", src.company.name if src.company else None)
        # An unchanged page (llm_extract) counts as read again only while it lists every open posting: one already
        # missed by the last read needs a fresh read to be missed twice (or found: the model may have skipped it).
        missed = s.scalar(select(func.count()).where(
            Posting.source_id == src.id, Posting.status == "open", Posting.missing_runs > 0))
        run_cfg["content_hash"] = None if missed else src.content_hash
        ctx = RunContext(router=router, source_key=src.key, source_id=src.id, config=run_cfg,
                         known_ids=known, open_titles=open_titles, priority=src.priority, baseline=baseline,
                         full_listing=_wants_full_listing(src))
        detail_cap = max_details if max_details is not None else int((src.config or {}).get("max_details_per_run", 80))
        stale_days = int((src.config or {}).get("stale_days", 0) or 0)
        # A board that keeps years-old ads listed (itjobscroatia): an ad posted longer ago than this is no open job.
        # Its date often comes only from the job's page, so the stored date counts too.
        max_age_days = int((src.config or {}).get("max_age_days", 0) or 0)
        too_old = utcnow() - timedelta(days=max_age_days) if max_age_days else None
        old_ids = set(s.scalars(select(Posting.external_id).where(
            Posting.source_id == src.id, Posting.posted_at < too_old)).all()) if too_old else set()

    # ---- phase B: listing (network, no transaction)
    log.info("%s: listing%s…", stats.source_key, " (baseline)" if baseline else "")
    try:
        listing: Listing = adapter.listing(ctx)
    except Exception as e:  # noqa: BLE001 - any failure degrades the source; it never crashes the caller
        return _record_failure(source_id, started, stats, ctx, e)

    if dry_run:
        stats.seen = len(listing.drafts)
        stats.new = sum(1 for d in listing.drafts if d.external_id not in known)
        stats.requests = ctx.requests
        return stats

    # ---- phase C: upsert the listing (one short write transaction)
    seen_ids: set[str] = set()
    touched_ids: list[int] = []
    described_ids: list[int] = []  # known postings whose text arrived with this listing (no page of their own)
    detail_queue: list[tuple[int, PostingDraft]] = []
    recheck_queue: list[tuple[int, PostingDraft]] = []
    with session_scope() as s:
        src = s.get(Source, source_id)
        for d in listing.drafts:
            if not d.external_id or not d.title:
                continue
            if d.external_id in old_ids or (too_old and d.posted_at and d.posted_at < too_old):
                stats.seen += 1  # listed, so the page isn't broken; but never (re)opened, and closed below
                continue
            seen_ids.add(d.external_id)
            p, outcome = upsert_posting(s, src, d, baseline=baseline)
            stats.seen += 1
            if outcome in ("new", "reopened"):
                stats.new += outcome == "new"
                stats.reopened += outcome == "reopened"
                touched_ids.append(p.id)
            if outcome != "new" and d.external_id in thin and len(p.description or "") > FULL_TEXT_CHARS:
                described_ids.append(p.id)
        if adapter.rechecks_open and not baseline:
            recheck_queue = _recheck_candidates(s, src, cfg)
        if adapter.has_details:
            # new/reopened IT-looking postings first, then earlier ones whose detail fetch never succeeded (a few
            # times at most: a page with no readable description would otherwise be paid for on every run).
            # Postings the scope prefilter will reject anyway (a known country outside the profile's) are skipped:
            # their pages were ~11% of BrightData requests. No country yet (an empty location) still passes.
            missing = s.scalars(select(Posting).where(
                Posting.source_id == source_id, Posting.status == "open", Posting.details_fetched.is_(False))).all()
            missing.sort(key=lambda p: (p.id not in touched_ids, p.id))
            for p in missing:
                if p.id not in touched_ids and int((p.raw or {}).get("detail_tries") or 0) >= MAX_DETAIL_TRIES:
                    continue
                if title_prefilter(p.title, p.tags)[0] and scope_prefilter(
                        country=p.country, remote_type=p.remote_type, mode=p.mode, profile_mode=profile.mode)[0]:
                    detail_queue.append((p.id, _draft_from_posting(p)))
            detail_queue = detail_queue[:detail_cap]

    # ---- phase D: details (network, no transaction)
    enriched: list[tuple[int, PostingDraft]] = []
    failed_details: list[int] = []
    if detail_queue:
        log.info("%s: %d new/updated postings, fetching %d detail pages…", stats.source_key, len(touched_ids), len(detail_queue))
    for pid, draft in detail_queue:
        try:
            enriched.append((pid, adapter.detail(ctx, draft)))
        except BudgetExceeded as e:
            stats.notes.append(f"details stopped: {e}")
            break
        except Exception as e:  # noqa: BLE001 - one bad detail page shouldn't kill the run
            stats.notes.append(f"detail {draft.external_id}: {type(e).__name__}: {e}")
            failed_details.append(pid)
    still_open: dict[int, bool | None] = {}
    for pid, draft in recheck_queue:
        try:
            still_open[pid] = adapter.still_open(ctx, draft)
        except BudgetExceeded as e:
            stats.notes.append(f"open checks stopped: {e}")
            break
        except Exception as e:  # noqa: BLE001 - checked again in a few days
            stats.notes.append(f"open check {draft.external_id}: {type(e).__name__}: {e}")
            still_open[pid] = None

    # ---- phase E: details, closing, clustering, prefilter, queue, bookkeeping (short write transaction)
    with session_scope() as s:
        src = s.get(Source, source_id)
        now = utcnow()
        for pid, d in enriched:
            p = s.get(Posting, pid)
            if p is not None:
                had_full_text = len(p.description or "") > FULL_TEXT_CHARS
                old_title = p.title
                _apply_draft(p, d)
                stats.details += 1
                _follow_rename(s, p, old_title)  # e.g. a job named after this posting's URL slug gets the real title
                # Judged earlier on a title/preview only (e.g. a detail fetch failed or was capped)? Re-judge it.
                if not had_full_text and p.details_fetched:
                    _rejudge(s, p, stats)
        for pid in described_ids:  # the same for a job whose text is on the list itself (a careers page Claude reads)
            if (p := s.get(Posting, pid)) is not None:
                _rejudge(s, p, stats)
        for pid in [pid for pid, d in enriched if not d.details_complete] + failed_details:
            p = s.get(Posting, pid)
            if p is not None and not p.details_fetched:
                p.raw = {**(p.raw or {}), "detail_tries": int((p.raw or {}).get("detail_tries") or 0) + 1}

        # A complete listing that suddenly comes back empty is more likely a broken page (a bot wall, a redesign) than
        # a company that stopped hiring: close nothing and let the recipe agent look, unless the recipe says an empty
        # page is normal for this company ("allow_empty", set by the agent after checking).
        suspicious = (listing.complete and not listing.unchanged and stats.seen == 0 and (src.avg_items or 0) > 3
                      and not (src.recipe or {}).get("allow_empty"))
        complete = listing.complete and not suspicious
        if suspicious:
            stats.notes.append("complete listing returned 0 postings: nothing closed this run")

        touched: list[Posting] = [p for p in (s.get(Posting, i) for i in touched_ids) if p is not None]
        for pid, still in still_open.items():
            p = s.get(Posting, pid)
            if p is None or p.status != "open":
                continue
            p.raw = {**(p.raw or {}), "open_checked_at": now.isoformat()}
            if still is False:
                close_posting(p, now)
                stats.closed += 1
                touched.append(p)
                stats.notes.append(f"closed {p.external_id}: its page no longer takes applications")
        th = cfg.thresholds
        for p in s.scalars(select(Posting).where(Posting.source_id == source_id, Posting.status == "open")).all():
            if p.external_id in seen_ids:
                continue
            closed = False
            if listing.unchanged:
                # The page reads as last time: what that read listed is still listed, and a posting it missed is
                # missed again. Until 2026-12-21 every open posting counted as listed here, so a job taken off a page
                # that then stayed the same never closed. (Phase A asks for a fresh read while one is missed, so this
                # second miss is rare.)
                if not p.missing_runs:
                    p.last_seen_at = now
                    continue
                p.missing_runs += 1
                closed = p.missing_runs >= th.close_after_missing_runs
            elif complete:
                p.missing_runs = (p.missing_runs or 0) + 1
                closed = p.missing_runs >= th.close_after_missing_runs
            if not closed and p.expires_at and p.expires_at < now - timedelta(days=1):
                closed = True
            if not closed and stale_days and p.last_seen_at < now - timedelta(days=stale_days):
                closed = True
            if not closed and too_old and p.posted_at and p.posted_at < too_old:
                closed = True
            if closed:
                close_posting(p, now)
                stats.closed += 1
                touched.append(p)

        # Postings stored by a run that died before this phase (Ctrl+C, the task's time limit, a reboot, an error
        # here): they come back as "seen", so nothing else would ever make them a job, triage or email them.
        listed = {p.id for p in touched}
        touched += [p for p in s.scalars(select(Posting).where(
            Posting.source_id == source_id, Posting.status == "open", Posting.cluster_id.is_(None)))
            if p.id not in listed]

        for p in touched:
            cluster = assign_cluster(s, p) if (p.status == "open" and p.cluster_id is None) else (
                s.get(JobCluster, p.cluster_id) if p.cluster_id else None)
            if cluster is None:
                continue
            if p.reopen_count and p.status == "open":
                cluster.reposted = True
            refresh_cluster_status(s, cluster)
            if cluster.prefilter_pass is None and cluster.best_posting_id == p.id:
                ok_t, why_t = title_prefilter(p.title, p.tags)
                ok_s, why_s = scope_prefilter(country=p.country, remote_type=p.remote_type, mode=p.mode,
                                              profile_mode=profile.mode)
                cluster.prefilter_pass = ok_t and ok_s
                cluster.prefilter_reason = why_t if not ok_t else why_s
                if cluster.prefilter_pass and is_evergreen_title(p.title):
                    cluster.is_evergreen = True
                if cluster.prefilter_pass and cluster.triage_score is None:
                    if enqueue(s, "triage", cluster.id, priority=40 if cluster.is_baseline else 60):
                        stats.queued_triage += 1
            elif (cluster.prefilter_pass is False and p.status == "open" and is_scope_rejection(cluster.prefilter_reason)
                  and title_prefilter(p.title, p.tags)[0]):
                # The job was first seen abroad (e.g. its Cape Town copy) and now a copy in scope joins: judge that one.
                ok_s, why_s = scope_prefilter(country=p.country, remote_type=p.remote_type, mode=p.mode,
                                              profile_mode=profile.mode)
                if ok_s:
                    cluster.prefilter_pass, cluster.prefilter_reason, cluster.best_posting_id = True, why_s, p.id
                    if cluster.triage_score is None and enqueue(s, "triage", cluster.id,
                                                                priority=40 if cluster.is_baseline else 60):
                        stats.queued_triage += 1

        # A job's last sighting follows its postings': dedup only looks at jobs seen within dedup_window_days, so a
        # job listed for months must not drop out of it (a repost or a new source would make it a second job).
        s.execute(
            update(JobCluster)
            .where(JobCluster.id.in_(select(Posting.cluster_id).where(
                Posting.source_id == source_id, Posting.last_seen_at >= started, Posting.cluster_id.is_not(None))),
                JobCluster.last_seen_at < now)
            .values(last_seen_at=now)
            .execution_options(synchronize_session=False)
        )

        # A suspicious run (see above) is no normal read. Until 2026-12-25 it was booked as one: its 0 pulled avg_items
        # down until, a few empty runs later, one passed for normal and closed every job; consecutive_failures went
        # back to 0, so an ATS source never reached the agent (it needs 3); and an llm_extract page kept the empty
        # read's hash, so every later run read as "unchanged" and kept the old jobs open.
        if not suspicious:
            n = len(listing.drafts) if not listing.unchanged else int(src.avg_items or 0)
            prev_avg = src.avg_items
            src.avg_items = n if prev_avg is None else round(0.7 * prev_avg + 0.3 * n, 2)
        src.health = "degraded" if suspicious else "ok"
        src.health_reason = "complete listing returned 0 postings" if suspicious else None
        src.consecutive_failures = src.consecutive_failures + 1 if suspicious else 0
        src.last_run_at = src.last_ok_at = now
        if complete:
            src.last_full_listing_at = now
        if listing.content_hash and not suspicious:
            src.content_hash = listing.content_hash
        if listing.recipe_patch and src.recipe:
            src.recipe = {**src.recipe, **listing.recipe_patch}
        if listing.config_patch:
            src.config = {**(src.config or {}), **listing.config_patch}
        src.baseline_done = True
        if src.kind in ("careers", "ats") and not baseline:
            # Adaptive cadence: quiet companies drift towards a check every 2 weeks, active ones come back to 2 days.
            if stats.new or stats.reopened:
                src.cadence_minutes = max(2 * 24 * 60, src.cadence_minutes // 2)
            else:
                src.cadence_minutes = min(14 * 24 * 60, int(src.cadence_minutes * 1.4))
        _reschedule(src, ok=True)

        stats.requests = ctx.requests
        stats.notes.extend(ctx.log + listing.notes)
        s.add(SourceRun(
            source_id=source_id, started_at=started, finished_at=utcnow(), status="ok",
            complete_listing=complete, items_seen=stats.seen, items_new=stats.new, items_closed=stats.closed,
            items_reopened=stats.reopened, details_fetched=stats.details, requests=ctx.requests,
            log="\n".join(stats.notes)[:5000] or None,
        ))
    log.info("%s: done — %d seen, %d new, %d closed, %d details, %d requests", stats.source_key, stats.seen,
             stats.new, stats.closed, stats.details, stats.requests)
    return stats


def enqueue(s: Session, kind: str, ref_id: int, *, priority: int = 50) -> bool:
    exists = s.scalar(select(LLMTask.id).where(LLMTask.kind == kind, LLMTask.ref_id == ref_id,
                                               LLMTask.status.in_(("pending", "running"))))
    if exists:
        return False
    s.add(LLMTask(kind=kind, ref_id=ref_id, priority=priority, status="pending"))
    return True


def due_sources(limit: int = 50) -> list[int]:
    now = utcnow()
    with session_scope() as s:
        rows = s.scalars(
            select(Source.id)
            .where(Source.enabled.is_(True), Source.health.notin_(("needs_learning", "learning", "no_jobs_page")),
                   (Source.next_run_at.is_(None)) | (Source.next_run_at <= now))
            .order_by(Source.priority.desc(), Source.next_run_at)
            .limit(limit)
        ).all()
    return list(rows)


def recheck_prefilter() -> int:
    """Run the title prefilter again on the open jobs it rejected, after its rules improved, and queue the ones it
    now admits for triage. Returns how many were queued."""
    profile = load_profile()
    n = 0
    with session_scope() as s:
        for c in s.scalars(select(JobCluster).where(
                JobCluster.status == "open", JobCluster.prefilter_pass.is_(False),
                JobCluster.prefilter_reason.in_(("non-software title", "no IT keyword in title")))).all():
            p = s.get(Posting, c.best_posting_id) if c.best_posting_id else None
            if p is None or not title_prefilter(p.title, p.tags)[0]:
                continue
            ok_s, why_s = scope_prefilter(country=p.country, remote_type=p.remote_type, mode=p.mode,
                                          profile_mode=profile.mode)
            if not ok_s:
                continue
            c.prefilter_pass, c.prefilter_reason = True, why_s
            if is_evergreen_title(p.title):
                c.is_evergreen = True
            if c.triage_score is None and enqueue(s, "triage", c.id, priority=40 if c.is_baseline else 60):
                n += 1
    return n
