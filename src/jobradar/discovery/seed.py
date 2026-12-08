"""Seed companies (data/seed_companies.yaml) and the discovery commands built on the careers finder."""

from __future__ import annotations

import logging
from pathlib import Path

import yaml
from sqlalchemy import select

from jobradar.ats.detect import AtsRef
from jobradar.db.models import Company, Playbook, Source
from jobradar.db.session import session_scope
from jobradar.discovery.finder import FinderResult, apply_finder_result, find_careers
from jobradar.util import domain_of, norm_company, utcnow

log = logging.getLogger(__name__)

SEED_FILE = Path(__file__).resolve().parents[3] / "data" / "seed_companies.yaml"

INITIAL_PLAYBOOK = [
    ("ats:talentlyft", "TalentLyft (a Croatian ATS) has a native adapter: save {\"type\":\"ats\",\"ats\":\"talentlyft\","
     "\"config\":{\"subdomain\":\"<sub>\"}} for a <sub>.talentlyft.com board, also when a custom domain shows it (its pages "
     "name appPath 'https://<sub>.talentlyft.com'), or {\"company_id\":\"<uuid>\"} for the JS widget (window.tlOptions "
     "companyId). It reads the board's sitemap.xml (or the widget's public API) and each job's JSON-LD: no rendering."),
    ("ats:workday", "Workday boards are global; the workday adapter narrows to Croatia through the location facet. "
     "Config needs tenant, wd (e.g. wd3) and site from https://<tenant>.<wd>.myworkdayjobs.com/<locale>/<site>."),
    ("general", "Croatian careers pages are usually at /karijere or /careers (often /en/careers). Many link to an ATS "
     "(BambooHR, Workable, Greenhouse, Teamtailor, TalentLyft) — always check fetch_page's ats_detected first."),
    ("general", "WordPress careers pages often expose job posts at /wp-json/wp/v2/<post-type>; check api_urls and "
     "the page's <link rel=\"alternate\"> JSON hints before falling back to html_css."),
]


def load_seed_companies(path: Path | None = None) -> int:
    path = path or SEED_FILE
    added = 0
    with session_scope() as s:
        if not s.scalar(select(Playbook.id).limit(1)):
            for topic, content in INITIAL_PLAYBOOK:
                s.add(Playbook(topic=topic, content=content, author="seed"))
    if not path.exists():
        return 0
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for row in data.get("companies", []):
        name = row["name"]
        with session_scope() as s:
            norm = norm_company(name)
            c = s.scalar(select(Company).where(Company.norm_name == norm))
            if c is None:
                c = Company(name=name, norm_name=norm, discovered_via="seed")
                s.add(c)
                added += 1
            c.status = "active"
            c.website = row.get("website") or c.website
            c.domain = domain_of(c.website) or c.domain
            c.city = row.get("city") or c.city
            c.careers_url = row.get("careers") or c.careers_url
            c.industry = row.get("industry") or c.industry
            s.flush()
            cid = c.id
        if row.get("ats"):  # verified ATS → create the source right away, no discovery requests needed
            a = row["ats"]
            apply_finder_result(cid, FinderResult(ats=AtsRef(a["type"], {k: v for k, v in a.items() if k != "type"}),
                                                  careers_url=row.get("careers")))
    return added


def discover_companies(*, limit: int = 30, router=None, recheck_days: int = 30, only_seed: bool = False,
                       company_ids: list[int] | None = None, workers: int = 6) -> list[tuple[str, str]]:
    """Run the careers finder for active companies without a source (or not checked recently), in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta

    from jobradar.fetch.router import default_router

    router = router or default_router()
    cutoff = utcnow() - timedelta(days=recheck_days)
    with session_scope() as s:
        tracked = set(s.scalars(select(Source.company_id).where(Source.company_id.is_not(None), Source.enabled.is_(True))))
        q = select(Company).where(Company.status == "active", Company.website.is_not(None),
                                  (Company.careers_checked_at.is_(None)) | (Company.careers_checked_at < cutoff))
        if only_seed:
            q = q.where(Company.discovered_via == "seed")
        if company_ids is not None:
            q = q.where(Company.id.in_(company_ids))
        todo = [(c.id, c.name, c.website, "website_guessed" in (c.notes or ""))
                for c in s.scalars(q.order_by(Company.relevance.desc().nulls_last(), Company.id)) if c.id not in tracked][:limit]

    def one(item: tuple[int, str, str, bool]) -> tuple[str, str]:
        cid, name, website, guessed = item
        res: FinderResult | None = None
        try:
            res = find_careers(website, router, expect_name=name if guessed else None)
            what = apply_finder_result(cid, res)
        except Exception as e:  # noqa: BLE001
            log.warning("discovery %s failed: %s", name, e)
            what = f"error: {type(e).__name__}"
        log.info("discovery %-28s → %s %s", name, what, (res.careers_url or "") if res else "")
        return name, what

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return list(pool.map(one, todo))
