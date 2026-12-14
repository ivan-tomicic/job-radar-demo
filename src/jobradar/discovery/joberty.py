"""Joberty's directory of IT companies, searched for "croatia" (~1,150 companies; without the search it lists ~11,000
from the whole region).

The directory's API returns, per company: industry, size range, offices, website, a short description, open jobs and
review counts. That is enough for Claude to triage most companies without visiting their sites (`triage.py`).
The API only accepts pages of 15, so the whole list is ~77 requests (cached for a week).
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

from jobradar.discovery.lists import Candidate
from jobradar.util import clean_text

log = logging.getLogger(__name__)

API = "https://backend.joberty.com/api/v1/companies/all"
PAGE_SIZE = 15  # INVALID_PAGE_SIZE for anything else
SHORTENERS = re.compile(r"^(?:https?://)?(?:www\.)?(?:bit\.ly|tinyurl\.com|t\.co|lnkd\.in|goo\.gl|linktr\.ee)/", re.I)


def employees_floor(size: str | None) -> int | None:
    """'251-500' -> 251, '1000+' -> 1000, '1-10' -> 1."""
    m = re.match(r"\s*(\d+)", size or "")
    return int(m.group(1)) if m else None


def _website(raw: str | None) -> str | None:
    site = (raw or "").strip().split()[0] if (raw or "").strip() else ""
    if not site or SHORTENERS.match(site) or "joberty" in site:
        return None
    return site if site.startswith("http") else f"https://{site.lstrip('/')}"


def parse_page(data: dict) -> list[Candidate]:
    out = []
    for it in data.get("items") or []:
        name = clean_text(it.get("name"))
        if not name:
            continue
        offices = [clean_text(o) for o in it.get("offices") or [] if o]
        croatian = [o.split(" (")[0] for o in offices if "(Croatia)" in o]
        city = croatian[0] if croatian else None
        jobs = int(it.get("jobCount") or 0)
        out.append(Candidate(
            name=name, origin="joberty", city=city, website=_website(it.get("website")),
            employees=employees_floor(it.get("employeeNumber")), open_ads=jobs,
            profile_url=f"https://www.joberty.com/hr/IT-companies/{it['companyUrlName']}" if it.get("companyUrlName") else None,
            notes={"industry": clean_text(it.get("industry")) or None, "size": it.get("employeeNumber") or None,
                   "offices": offices, "about": clean_text(it.get("aboutCompany"))[:400] or None,
                   "jobs": jobs, "reviews": int(it.get("reviewCount") or 0), "joberty_id": it.get("id")},
        ))
    return out


def joberty_relevance(c: Candidate) -> float:
    """Open jobs or 50+ people: likely to hire again soon (checked every 3 days); others weekly."""
    return 0.6 if c.open_ads or (c.employees or 0) >= 51 else 0.45


def collect_joberty(router, *, search: str = "croatia", max_pages: int = 200, workers: int = 4) -> list[Candidate]:
    def page(n: int) -> dict:
        q = urlencode({"page": n, "pageSize": PAGE_SIZE, "search": search, "sort": "featured"})
        res = router.get(f"{API}?{q}", purpose="discovery:list", priority=40, cache_ttl_minutes=7 * 24 * 60)
        if res.status >= 400:
            raise RuntimeError(f"joberty companies page {n}: HTTP {res.status} {res.text[:120]}")
        return res.json()

    first = page(0)
    total = min(int(first.get("totalPage") or 1), max_pages)
    log.info("joberty directory (%r): %s companies, %d pages", search, first.get("totalElements"), total)
    pages = [first]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pages += list(pool.map(page, range(1, total)))
    seen: dict[str, Candidate] = {}
    for p in pages:
        for c in parse_page(p):
            if c.norm and c.norm not in seen:
                seen[c.norm] = c
    return list(seen.values())
