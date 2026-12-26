"""Croatian job boards: LinkedIn (guest API), MojPosao, Posao.hr, Joberty, itjobscroatia.com, Workable's
job search (every company hiring through Workable), and cybersecurityjobsite.com's Croatia page.

The first four were verified on 2026-11-12, Workable's search on 2026-11-29, cybersecurityjobsite on 2026-12-20;
fixtures live in tests/fixtures/<board>/.
"""

from __future__ import annotations

import html as htmllib
import json
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urljoin

from selectolax.lexbor import LexborHTMLParser as HTMLParser
from selectolax.lexbor import LexborNode as Node

from jobradar.careers.jsonld import job_postings
from jobradar.fetch.types import FetchError
from jobradar.geo import detect_city, detect_country, detect_remote, parse_location
from jobradar.sources.base import Listing, PostingDraft, RunContext, SourceAdapter, register
from jobradar.sources.nuxt import find_dicts, payload_from_html
from jobradar.util import clean_text, html_to_text, parse_dt, utcnow


class ParseError(RuntimeError):
    """The page no longer looks like what the adapter expects (site changed → source health degrades)."""


def _txt(node: Node | None) -> str:
    return clean_text(node.text(separator=" ")) if node is not None else ""


def _days_from_now(text: str | None):
    """'Expires in 14 days' / 'Ističe za 3 dana' → datetime; None if unparseable."""
    if not text:
        return None
    m = re.search(r"(\d+)\s*(?:day|dan)", text, re.I)
    if m:
        return (utcnow() + timedelta(days=int(m.group(1)))).replace(hour=22, minute=59, second=0, microsecond=0)
    if re.search(r"today|danas", text, re.I):
        return utcnow().replace(hour=22, minute=59, second=0, microsecond=0)
    return None


# ====================================================================== LinkedIn

LI_SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
LI_DETAIL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"


def parse_linkedin_search(text: str) -> list[PostingDraft]:
    tree = HTMLParser(text)
    drafts: list[PostingDraft] = []
    for card in tree.css("[data-entity-urn]"):
        urn = card.attributes.get("data-entity-urn") or ""
        m = re.search(r"jobPosting:(\d+)", urn)
        if not m:
            continue
        job_id = m.group(1)
        title = _txt(card.css_first(".base-search-card__title"))
        company_a = card.css_first(".base-search-card__subtitle a")
        company = _txt(company_a) or _txt(card.css_first(".base-search-card__subtitle"))
        location = _txt(card.css_first(".job-search-card__location"))
        time_el = card.css_first("time")
        salary = _txt(card.css_first(".job-search-card__salary-info"))
        benefits = _txt(card.css_first(".job-posting-benefits__text"))
        city, country, remote = parse_location(location)
        drafts.append(
            PostingDraft(
                external_id=job_id,
                url=f"https://www.linkedin.com/jobs/view/{job_id}/",
                title=title,
                company_name=company or None,
                company_url=(company_a.attributes.get("href") or "").split("?")[0] or None if company_a else None,
                location=location or None,
                city=city,
                country=country,
                remote_type=detect_remote(title, location) if remote == "unknown" else remote,
                salary_text=salary or None,
                posted_at=parse_dt(time_el.attributes.get("datetime")) if time_el else None,
                tags=[benefits] if benefits else [],
                raw={"urn": urn},
            )
        )
    return drafts


def parse_linkedin_detail(text: str) -> dict:
    tree = HTMLParser(text)
    desc_el = tree.css_first(".show-more-less-html__markup") or tree.css_first(".description__text")
    criteria: dict[str, str] = {}
    for item in tree.css(".description__job-criteria-item"):
        k = _txt(item.css_first(".description__job-criteria-subheader"))
        v = _txt(item.css_first(".description__job-criteria-text"))
        if k:
            criteria[k] = v
    applicants = _txt(tree.css_first(".num-applicants__caption"))
    apply_code = tree.css_first("code#applyUrl")
    apply_url = None
    if apply_code is not None:
        m = re.search(r'"(https?://[^"]+)"', apply_code.html or "")
        apply_url = htmllib.unescape(m.group(1)) if m else None
    return {
        "description": html_to_text(desc_el.html) if desc_el is not None else "",
        "criteria": criteria,
        "applicants": applicants,
        "posted_ago": _txt(tree.css_first(".posted-time-ago__text")),
        "apply_url": apply_url,
        "title": _txt(tree.css_first(".top-card-layout__title")),
        "location": _txt(tree.css_first(".topcard__flavor--bullet")),
    }


@register
class LinkedInAdapter(SourceAdapter):
    """LinkedIn public guest endpoints. Incremental (recent postings only), so never a complete listing."""

    name = "linkedin"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        """Every page of each query's time window, up to max_pages. Results come by relevance, not date (sortBy=DD
        is ignored, checked 2026-12-05), so a job posted hours ago can sit on page 3 under ones already known: a run
        that stopped at the first page with nothing new missed it."""
        cfg = ctx.config
        tpr = cfg.get("baseline_time_range", "r604800") if ctx.baseline else cfg.get("time_range", "r86400")
        max_pages = int(cfg.get("baseline_max_pages", 8) if ctx.baseline else cfg.get("max_pages", 4))
        found: dict[str, PostingDraft] = {}
        fetched, failures = 0, []
        for q in cfg.get("queries", []):
            start = 0
            for _ in range(max_pages):
                params: dict[str, str | int] = {
                    "keywords": q["keywords"],
                    "location": q.get("location", "Croatia"),
                    "f_TPR": q.get("time_range", tpr),
                    "start": start,
                }
                if q.get("geo_id"):
                    params["geoId"] = q["geo_id"]
                if q.get("remote"):
                    params["f_WT"] = "2"
                try:
                    res = ctx.fetch(f"{LI_SEARCH}?{urlencode(params)}", cache_ttl_minutes=30)
                except FetchError as e:
                    # One failed request no longer costs the other queries' results (the listing is never complete,
                    # so nothing gets closed for it); the next run reads this query again.
                    failures.append(e)
                    ctx.note(f"linkedin {q.get('name') or q['keywords']!r} start={start} failed: {e}")
                    break
                fetched += 1
                if res.status >= 400:
                    ctx.note(f"linkedin {res.status} for {q['keywords']!r} start={start}")
                    break
                cards = parse_linkedin_search(res.text)
                if not cards:
                    break
                for c in cards:
                    c.raw["query"] = q.get("name") or q["keywords"]
                    c.raw["query_mode"] = q.get("mode")
                    found.setdefault(c.external_id, c)
                start += len(cards)
        if failures and not fetched:
            raise failures[-1]  # nothing came back at all: a failed run, as before (health, earlier retry)
        return Listing(list(found.values()), complete=False)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        res = ctx.fetch(LI_DETAIL.format(id=draft.external_id), cache_ttl_minutes=24 * 60)
        if res.status >= 400 or not res.text:
            ctx.note(f"linkedin detail {draft.external_id}: status {res.status}")
            return draft
        d = parse_linkedin_detail(res.text)
        draft.description = d["description"] or draft.description
        crit = d["criteria"]
        draft.seniority = crit.get("Seniority level") or draft.seniority
        draft.employment_type = crit.get("Employment type") or draft.employment_type
        draft.apply_url = d["apply_url"] or draft.apply_url
        if draft.remote_type == "unknown":
            draft.remote_type = detect_remote(d["title"], d["location"])
        draft.raw.update({"criteria": crit, "applicants": d["applicants"], "posted_ago": d["posted_ago"]})
        draft.details_complete = bool(d["description"])
        return draft

    # The searches only see jobs posted in the last day, so the pipeline asks the job's own page instead.
    rechecks_open = True

    def still_open(self, ctx: RunContext, draft: PostingDraft) -> bool | None:
        """A filled job's guest page says "No longer accepting applications"; a removed one is gone (404/410)."""
        try:
            res = ctx.fetch(LI_DETAIL.format(id=draft.external_id), cache_ttl_minutes=60)
        except FetchError as e:
            if e.status in (404, 410):
                return False
            raise
        if res.status in (404, 410):
            return False
        if res.status >= 400 or not res.text:
            return None
        return linkedin_job_open(res.text)


def linkedin_job_open(text: str) -> bool | None:
    """Whether a LinkedIn guest job page takes applications; None when it isn't a job page (a login wall)."""
    tree = HTMLParser(text)
    if tree.css_first(".closed-job__flavor--closed, .closed-job") is not None or \
            "No longer accepting applications" in text:
        return False
    return True if tree.css_first(".top-card-layout__title") is not None else None


# ====================================================================== MojPosao

MP_BASE = "https://mojposao.hr"
_MP_WORKTYPE = {"on-site": "onsite", "remote": "remote", "hybrid": "hybrid"}


def _mp_store(payload) -> dict | None:
    stores = find_dicts(payload, lambda d: "lastQueryString" in d and "items" in d and "totalPages" in d)
    with_items = [s for s in stores if s.get("items")]
    return with_items[0] if with_items else (stores[0] if stores else None)


def _mp_salary(sal: dict | None) -> tuple[float | None, float | None, str | None]:
    if not isinstance(sal, dict):
        return None, None, None
    lo, hi = sal.get("from") or 0, sal.get("to") or 0
    if not lo and not hi:
        return None, None, None
    return (float(lo) or None, float(hi) or None, (sal.get("currency") or "eur").upper())


def mojposao_drafts_from_search(text: str) -> tuple[list[PostingDraft], int]:
    payload = payload_from_html(text)
    if payload is None:
        raise ParseError("mojposao: no __NUXT_DATA__ payload")
    store = _mp_store(payload)
    if store is None:
        raise ParseError("mojposao: search store not found in payload")
    drafts: list[PostingDraft] = []
    for group in store.get("items") or []:
        for job in group.get("jobs") or []:
            if not isinstance(job, dict) or not job.get("id"):
                continue
            org = job.get("organization") or {}
            location = job.get("location") or ""
            lo, hi, cur = _mp_salary(job.get("salary"))
            drafts.append(
                PostingDraft(
                    external_id=str(job["id"]),
                    url=f"{MP_BASE}/posao/{job['id']}/{job.get('slug') or ''}".rstrip("/"),
                    title=clean_text(job.get("title")),
                    company_name=org.get("name"),
                    company_url=f"{MP_BASE}/poslodavac/{org['id']}" if org.get("id") else None,
                    location=location or None,
                    city=detect_city(location),
                    country="Croatia" if location else None,
                    remote_type=detect_remote(job.get("title"), location),
                    salary_min=lo,
                    salary_max=hi,
                    salary_currency=cur,
                    salary_period="month" if (lo or hi) else None,
                    description=clean_text(job.get("description")) or None,
                    posted_at=parse_dt(job.get("publishedAt")),
                    expires_at=parse_dt(job.get("endsAt")),
                    apply_url=job.get("externalDetailsUrl") or None,
                    lang="hr",
                    raw={"org_id": org.get("id"), "format": (job.get("format") or {}).get("name")},
                )
            )
    return drafts, int(store.get("totalPages") or 1)


def mojposao_detail(text: str, job_id: str) -> dict | None:
    payload = payload_from_html(text)
    if payload is None:
        return None
    jobs = find_dicts(payload, lambda d: str(d.get("id")) == job_id and "title" in d and ("html" in d or "requirements" in d))
    return jobs[0] if jobs else None


@register
class MojPosaoAdapter(SourceAdapter):
    """MojPosao category search (SSR). The IT category (rootPosition 11) fits on one page → complete listing."""

    name = "mojposao"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        positions = ctx.config.get("positions", [11])
        max_pages = int(ctx.config.get("max_pages", 10))
        drafts: dict[str, PostingDraft] = {}
        page, total_pages = 1, 1
        while True:
            params: list[tuple[str, str | int]] = [("positions", p) for p in positions]
            if page > 1:
                params.append(("page", page))
            res = ctx.fetch(f"{MP_BASE}/pretraga-poslova?{urlencode(params)}", cache_ttl_minutes=30)
            if res.status >= 400:
                raise ParseError(f"mojposao search returned {res.status}")
            page_drafts, total_pages = mojposao_drafts_from_search(res.text)
            for d in page_drafts:
                drafts.setdefault(d.external_id, d)
            if page >= total_pages or page >= max_pages:
                break
            page += 1
        return Listing(list(drafts.values()), complete=page >= total_pages)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        res = ctx.fetch(draft.url, cache_ttl_minutes=24 * 60)
        job = mojposao_detail(res.text, draft.external_id) if res.ok else None
        if not job:
            ctx.note(f"mojposao detail {draft.external_id}: not parsed (status {res.status})")
            return draft
        parts = [job.get("html") and html_to_text(job["html"])]
        if not parts[0]:
            parts = [clean_text(job.get(k)) for k in ("description", "requirements", "benefits")]
        draft.description = "\n\n".join(p for p in parts if p) or draft.description
        wt = [_MP_WORKTYPE.get(w, w) for w in job.get("workTypes") or []]
        if wt:
            draft.remote_type = "remote" if "remote" in wt else ("hybrid" if "hybrid" in wt else wt[0])
        if job.get("employmentTypes"):
            draft.employment_type = ", ".join(job["employmentTypes"])
        for app in job.get("applicationTypes") or []:
            link = (app.get("data") or {}).get("applicationLink")
            if app.get("type") == "external" and link:
                draft.apply_url = link
        lo, hi, cur = _mp_salary(job.get("salary"))
        if lo or hi:
            draft.salary_min, draft.salary_max, draft.salary_currency, draft.salary_period = lo, hi, cur, "month"
        draft.raw.update(
            {
                "position": (job.get("position") or {}).get("name"),
                "root_position": (job.get("rootPosition") or {}).get("name"),
                "required_experience_years": job.get("requiredWorkExperience"),
                "languages": job.get("languages"),
                "education": (job.get("educationLevel") or {}).get("items"),
                "digital_skills": job.get("digitalSkills"),
            }
        )
        draft.details_complete = bool(draft.description)
        return draft


# ====================================================================== Posao.hr

PH_BASE = "https://www.posao.hr"
_PH_JOB = re.compile(r"https://www\.posao\.hr/oglasi/[a-z0-9-]+/(\d+)/?")


def parse_posaohr_rss(text: str) -> list[PostingDraft]:
    drafts: list[PostingDraft] = []
    for item in re.findall(r"<item>(.*?)</item>", text, re.S):
        link = re.search(r"<link>(.*?)</link>", item, re.S)
        title = re.search(r"<title>(.*?)</title>", item, re.S)
        desc = re.search(r"<description>(.*?)</description>", item, re.S)
        pub = re.search(r"<pubDate>(.*?)</pubDate>", item, re.S)
        if not link or not title:
            continue
        url = link.group(1).strip()
        m = _PH_JOB.match(url)
        if not m:
            continue
        d = re.sub(r"^<!\[CDATA\[|\]\]>$", "", desc.group(1).strip()) if desc else ""
        d_text = html_to_text(d)
        company = re.search(r"Poslodavac:\s*(.+)", d_text)
        location = re.search(r"Mjesto rada:\s*(.+)", d_text)
        deadline = re.search(r"Rok za prijavu:\s*([\d.]+)", d_text)
        posted = None
        if pub:
            try:
                posted = parsedate_to_datetime(pub.group(1).strip()).astimezone(UTC).replace(tzinfo=None)
            except (TypeError, ValueError):
                posted = None
        loc = location.group(1).strip() if location else None
        drafts.append(
            PostingDraft(
                external_id=m.group(1),
                url=url,
                title=clean_text(htmllib.unescape(re.sub(r"^<!\[CDATA\[|\]\]>$", "", title.group(1).strip()))),
                company_name=company.group(1).strip() if company else None,
                location=loc,
                city=detect_city(loc),
                country="Croatia",
                remote_type=detect_remote(title.group(1), loc),
                posted_at=posted,
                expires_at=parse_dt(deadline.group(1).rstrip(".")) if deadline else None,
                lang="hr",
            )
        )
    return drafts


def parse_posaohr_listing(text: str) -> tuple[list[PostingDraft], int]:
    tree = HTMLParser(text)
    drafts: dict[str, PostingDraft] = {}
    for a in tree.css("a[href]"):
        href = a.attributes.get("href") or ""
        m = _PH_JOB.match(href)
        # "?source=featured-ads" links are the site-wide sidebar (bartenders, CNC operators...), not this category.
        if not m or m.group(1) in drafts or "source=" in href:
            continue
        title = _txt(a.css_first(".title")) or _txt(a.css_first("strong"))
        if not title:
            continue
        loc_el = a.css_first(".location") or a.css_first("span.location_system:not(.date_system)")
        deadline_el = a.css_first(".deadline") or a.css_first(".date_system")
        employer = _txt(a.css_first(".employer"))
        if not employer:
            group = a.parent
            while group is not None and "group" not in (group.attributes.get("class") or "").split():
                group = group.parent
            img = group.css_first(".logo img") if group is not None else None
            employer = (img.attributes.get("alt") or "") if img is not None else ""
        location = _txt(loc_el)
        drafts[m.group(1)] = PostingDraft(
            external_id=m.group(1),
            url=href,
            title=title,
            company_name=employer or None,
            location=location or None,
            city=detect_city(location),
            country="Croatia",
            remote_type=detect_remote(title, location),
            expires_at=_days_from_now(_txt(deadline_el)),
            lang="hr",
        )
    total = re.search(r"from total <strong>(\d+)</strong>|od ukupno <strong>(\d+)</strong>", text)
    pages = int(next(g for g in total.groups() if g)) if total else 1
    return list(drafts.values()), pages


def parse_posaohr_detail(text: str) -> dict:
    tree = HTMLParser(text)
    meta: dict[str, str] = {}
    labels = tree.css(".single_job_ad_left")
    values = tree.css(".single_job_ad_right")
    for k, v in zip(labels, values, strict=False):
        meta[_txt(k).rstrip(":")] = _txt(v)
    body = tree.css_first("div.custom") or tree.css_first(".job_description_segmets") or tree.css_first("main")
    if body is not None:
        for bad in body.css("style, script, link"):
            bad.decompose()
    og = tree.css_first('meta[property="og:description"]')
    return {
        "meta": meta,
        "description": html_to_text(body.html) if body is not None else "",
        "og": og.attributes.get("content") if og is not None else "",
    }


@register
class PosaoHrAdapter(SourceAdapter):
    """Posao.hr category. RSS (newest ~25) every run; full HTML crawl when a complete listing is wanted."""

    name = "posaohr"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        cat = ctx.config.get("category", "informatika-i-telekomunikacije")
        if not (ctx.full_listing or ctx.baseline):
            res = ctx.fetch(f"{PH_BASE}/rss/djelatnost/{cat}/", cache_ttl_minutes=30)
            if res.status >= 400:
                raise ParseError(f"posao.hr rss returned {res.status}")
            return Listing(parse_posaohr_rss(res.text), complete=False)
        drafts: dict[str, PostingDraft] = {}
        page, pages = 1, 1
        max_pages = int(ctx.config.get("max_pages", 12))
        while page <= min(pages, max_pages):
            url = f"{PH_BASE}/djelatnosti/{cat}/" if page == 1 else f"{PH_BASE}/djelatnosti/{cat}/stranica/{page}"
            res = ctx.fetch(url, cache_ttl_minutes=30)
            if res.status >= 400:
                raise ParseError(f"posao.hr listing page {page} returned {res.status}")
            page_drafts, pages = parse_posaohr_listing(res.text)
            for d in page_drafts:
                drafts.setdefault(d.external_id, d)
            page += 1
        return Listing(list(drafts.values()), complete=page > pages)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        res = ctx.fetch(draft.url, cache_ttl_minutes=24 * 60)
        if not res.ok:
            ctx.note(f"posao.hr detail {draft.external_id}: status {res.status}")
            return draft
        d = parse_posaohr_detail(res.text)
        meta = d["meta"]
        draft.description = d["description"] or draft.description
        draft.company_name = meta.get("Poslodavac") or draft.company_name
        if meta.get("Mjesto rada"):
            draft.location = meta["Mjesto rada"]
            draft.city = detect_city(draft.location) or draft.city
        if meta.get("Rok prijave"):
            draft.expires_at = parse_dt(meta["Rok prijave"].rstrip(".")) or draft.expires_at
        jt = re.search(r"Vrsta posla:\s*([^.]+)", d["og"] or "")
        if jt:
            draft.employment_type = jt.group(1).strip()
        if draft.remote_type == "unknown":
            draft.remote_type = detect_remote(d["og"], draft.location)
        draft.raw.update({"category": meta.get("Kategorija")})
        draft.details_complete = bool(d["description"])
        return draft


# ====================================================================== Joberty

JB_API = "https://backend.joberty.com/api/v1/jobs"


def _jb_slug(title: str) -> str:
    s = title.lower().strip()
    s = re.sub(r"[\s/]+", "-", s)
    return re.sub(r"[^a-z0-9()\-&.+#]", "", s)


def joberty_draft(item: dict) -> PostingDraft:
    cities = [c.strip() for c in item.get("cities") or [] if c]
    loc = ", ".join(cities)
    website = (item.get("website") or "").strip()
    if website and not website.startswith("http"):
        website = "https://" + website
    exp = item.get("expirationDate")
    title = clean_text(item.get("jobTitle"))
    return PostingDraft(
        external_id=str(item["id"]),
        url=f"https://www.joberty.com/job/{item.get('companyUrlName') or 'company'}/{_jb_slug(title)}/{item['id']}",
        title=title,
        company_name=item.get("companyName"),
        company_url=website or None,
        location=loc or None,
        city=detect_city(loc),
        country=detect_country(loc),
        remote_type=detect_remote(loc, title),
        expires_at=datetime.fromtimestamp(exp / 1000, UTC).replace(tzinfo=None) if isinstance(exp, (int, float)) else None,
        tags=[t.strip() for t in (item.get("technologies") or []) + (item.get("domains") or []) if t and t.strip()],
        raw={"company_rate": item.get("companyRate"), "company_id": item.get("companyId"), "type": item.get("type")},
    )


@register
class JobertyAdapter(SourceAdapter):
    name = "joberty"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        location = ctx.config.get("location", "Croatia")
        max_pages = int(ctx.config.get("max_pages", 15))
        drafts: dict[str, PostingDraft] = {}
        page, total = 0, 1
        while page < min(total, max_pages):
            res = ctx.fetch(f"{JB_API}?{urlencode({'location': location, 'page': page})}", cache_ttl_minutes=30)
            if res.status >= 400:
                raise ParseError(f"joberty api returned {res.status}")
            data = res.json()
            total = int(data.get("totalPage") or 0)
            for item in data.get("items") or []:
                d = joberty_draft(item)
                drafts.setdefault(d.external_id, d)
            page += 1
        return Listing(list(drafts.values()), complete=page >= total)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        res = ctx.fetch(f"{JB_API}/{draft.external_id}", cache_ttl_minutes=24 * 60)
        if not res.ok:
            ctx.note(f"joberty detail {draft.external_id}: status {res.status}")
            return draft
        d = res.json()
        draft.description = html_to_text(d.get("text")) or draft.description
        draft.seniority = d.get("seniority") or draft.seniority
        if d.get("industry"):
            draft.raw["industry"] = d["industry"]
        extra = [t.strip() for t in (d.get("technologies") or []) if t and t.strip()]
        draft.tags = list(dict.fromkeys(draft.tags + extra))
        if "sourced from LinkedIn" in (d.get("text") or ""):
            draft.raw["aggregated_from"] = "linkedin"
        draft.details_complete = bool(draft.description)
        return draft


def absolute(base: str, href: str) -> str:
    return urljoin(base, href)


# ====================================================================== jobs.workable.com (every Workable employer)

WJ_SEARCH = "https://jobs.workable.com/api/v1/jobs"
_WJ_WORKPLACE = {"remote": "remote", "hybrid": "hybrid", "on_site": "onsite"}


def workable_search_draft(j: dict) -> PostingDraft:
    company = j.get("company") or {}
    loc = j.get("location") or {}
    places = [p for p in j.get("locations") or [] if p and p != "TELECOMMUTE"]
    location = "; ".join(places) or ", ".join(x for x in (loc.get("city"), loc.get("countryName")) if x)
    desc = "\n\n".join(html_to_text(j[k]) for k in ("description", "requirementsSection", "benefitsSection") if j.get(k))
    return PostingDraft(
        external_id=str(j["id"]),
        url=j.get("url") or "",
        title=clean_text(j.get("title")),
        company_name=company.get("title"),
        company_url=company.get("website") or None,
        location=location or None,
        city=detect_city(location),
        country=detect_country(location) or loc.get("countryName"),
        remote_type=_WJ_WORKPLACE.get(j.get("workplace") or "", "unknown"),
        employment_type=j.get("employmentType") or None,
        description=desc or None,
        details_complete=bool(desc),
        posted_at=parse_dt(j.get("created")),
        lang=j.get("language"),
        tags=[j["department"]] if j.get("department") else [],
    )


@register
class WorkableSearchAdapter(SourceAdapter):
    """jobs.workable.com, Workable's own job search: every company hiring through Workable in one country, with full
    descriptions (no detail pages). Newest first, 20 a page: incremental runs stop at the first page with nothing new;
    a full crawl (daily, and on the first run) walks every page so disappeared postings can be closed."""

    name = "workable_search"

    def listing(self, ctx: RunContext) -> Listing:
        full = ctx.full_listing or ctx.baseline
        max_pages = int(ctx.config.get("max_pages", 15))
        params = {"location": ctx.config.get("location", "Croatia")}
        found: dict[str, PostingDraft] = {}
        token, complete = None, False
        for _ in range(max_pages):
            res = ctx.fetch(f"{WJ_SEARCH}?{urlencode({**params, **({'pageToken': token} if token else {})})}",
                            cache_ttl_minutes=30)
            if res.status >= 400:
                raise ParseError(f"workable job search returned {res.status}")
            data = res.json()
            if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
                raise ParseError("workable job search: no jobs list in the response")
            fresh = []
            for j in data["jobs"]:
                if isinstance(j, dict) and j.get("id") and j.get("state", "published") == "published":
                    d = workable_search_draft(j)
                    if d.external_id not in found:
                        found[d.external_id] = d
                        fresh.append(d)
            token = data.get("nextPageToken")
            if not token or not data["jobs"]:
                complete = True
                break
            if not full and all(d.external_id in ctx.known_ids for d in fresh):
                break  # incremental: everything on this page is already known
        return Listing(list(found.values()), complete=complete and full)


# ====================================================================== itjobscroatia.com

ITJ_BASE = "https://itjobscroatia.com"
_ITJ_ID = re.compile(r"/jobs/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
_ITJ_ICON = {"business": "company", "suitcase": "contract", "computer": "seniority", "location": "location",
             "money": "salary", "calendar": "deadline"}


def _itj_salary(text: str | None) -> tuple[float | None, float | None]:
    m = re.search(r"(\d[\d.,]*)\s*[–-]\s*(\d[\d.,]*|∞)\s*(?:EUR|€)", text or "")
    if not m:
        return None, None
    num = lambda x: float(x.replace(".", "").replace(",", "."))  # noqa: E731
    return num(m.group(1)), (None if m.group(2) == "∞" else num(m.group(2)))


def parse_itjobscroatia_listing(text: str) -> list[PostingDraft]:
    drafts: list[PostingDraft] = []
    for a in HTMLParser(text).css("a.job-listing"):
        m = _ITJ_ID.search(a.attributes.get("href") or "")
        title = _txt(a.css_first(".job-listing-title")) or (a.attributes.get("title") or "")
        if not m or not title:
            continue
        info: dict[str, str] = {}
        extra: list[str] = []
        for li in a.css(".job-listing-footer li"):
            icon = (li.css_first("i").attributes.get("class") or "") if li.css_first("i") else ""
            key = next((v for k, v in _ITJ_ICON.items() if k in icon), None)
            val = _txt(li)
            if key and val:
                info[key] = val
            elif val:
                extra.append(val)
        loc = info.get("location") or ""
        lo, hi = _itj_salary(info.get("salary"))
        deadline = info.get("deadline") or ""
        tags = extra + (["permanently open"] if "trajno otvoren" in deadline.lower() else [])
        expires = None
        dm = re.match(r"(\d{1,2})\.(\d{1,2})\.(\d{4})?", deadline)
        if dm:
            now = utcnow()
            try:
                expires = datetime(int(dm.group(3) or now.year), int(dm.group(2)), int(dm.group(1)), 22, 59)
                if not dm.group(3) and expires < now - timedelta(days=1):
                    expires = expires.replace(year=now.year + 1)
            except ValueError:
                expires = None
        drafts.append(PostingDraft(
            external_id=m.group(1), url=f"{ITJ_BASE}/jobs/{m.group(1)}", title=clean_text(title),
            company_name=info.get("company"), location=loc or None, city=detect_city(loc), country="Croatia",
            remote_type=detect_remote(title, loc, " ".join(extra)), employment_type=info.get("contract"),
            seniority=info.get("seniority"), tags=tags, lang="hr", salary_min=lo, salary_max=hi,
            salary_currency="EUR" if lo else None, salary_period="month" if lo else None,
            salary_text=info.get("salary"), expires_at=expires,
        ))
    return drafts


def parse_itjobscroatia_detail(text: str) -> dict:
    tree = HTMLParser(text)
    body = tree.css_first(".content-right-offset")
    overview = _txt(tree.css_first(".job-overview"))  # this job's own sidebar (not the "similar jobs" cards)
    lo, hi = _itj_salary(overview)
    posted = None
    for li in tree.css(".job-overview li"):  # <span>Objavljeno</span><h5>09.11.2026.</h5>
        if _txt(li.css_first("span")).startswith("Objavljeno"):
            posted = parse_dt(_txt(li.css_first("h5")))
            break
    return {"description": html_to_text(body.html) if body is not None else "", "salary_min": lo, "salary_max": hi,
            "overview": overview, "posted_at": posted}


@register
class ItJobsCroatiaAdapter(SourceAdapter):
    """itjobscroatia.com — IT-only Croatian board (15 jobs/page; detail pages often state a salary range)."""

    name = "itjobscroatia"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        """Newest first. Incremental runs stop at the first page with nothing new; a full crawl (daily, and on the
        first run) walks every page so disappeared postings can be closed."""
        full = ctx.full_listing or ctx.baseline
        max_pages = int(ctx.config.get("max_pages", 25))
        found: dict[str, PostingDraft] = {}
        complete = False
        for page in range(1, max_pages + 1):
            res = ctx.fetch(f"{ITJ_BASE}/jobs?page={page}&order=0", cache_ttl_minutes=30)
            if res.status >= 400:
                raise ParseError(f"itjobscroatia page {page} returned {res.status}")
            cards = parse_itjobscroatia_listing(res.text)
            fresh = [c for c in cards if c.external_id not in found]
            for c in fresh:
                found[c.external_id] = c
            if not fresh:  # past the last page (or the site repeats the last page)
                complete = True
                break
            if not full and all(c.external_id in ctx.known_ids for c in fresh):
                break  # incremental: everything on this page is already known
        return Listing(list(found.values()), complete=complete and full)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        res = ctx.fetch(draft.url, cache_ttl_minutes=24 * 60)
        if not res.ok:
            return draft
        d = parse_itjobscroatia_detail(res.text)
        draft.description = d["description"] or draft.description
        if d["salary_min"]:
            draft.salary_min, draft.salary_max, draft.salary_currency, draft.salary_period = d["salary_min"], d["salary_max"], "EUR", "month"
        if d["posted_at"]:
            draft.posted_at = d["posted_at"]  # old ones (some are from 2021) become evergreen: never emailed
        draft.details_complete = bool(d["description"])
        return draft


# ====================================================================== cybersecurityjobsite.com (a Madgex board)

CSJ_BASE = "https://www.cybersecurityjobsite.com"
_CSJ_ID = re.compile(r"/job/(\d+)/")
_CSJ_FOUND = re.compile(r"Found\s+[\d,]+\s+jobs?", re.I)  # the results header, there even when nothing matches
_CSJ_AGE = re.compile(r"(\d+)\s+(minute|hour|day|week|month|year)s?\s+ago", re.I)
_CSJ_DAYS = {"minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}
_CSJ_MONEY = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(k\b)?", re.I)
_CSJ_CURRENCIES = (("EUR", "EUR"), ("€", "EUR"), ("GBP", "GBP"), ("£", "GBP"), ("USD", "USD"), ("$", "USD"))
_CSJ_PERIODS = (("month", "month"), ("annum", "year"), ("year", "year"), ("annual", "year"), ("week", "week"),
                ("day", "day"), ("hour", "hour"))
# The page's analytics data: JSON naming the job (JobId) and, for an ad copied from elsewhere, its original page
_CSJ_LAYER = re.compile(r"var\s+ClientGoogleTagManagerDataLayer\s*=\s*(\[.*?\])\s*;?\s*</script>", re.S)


def _csj_posted(age: str | None) -> datetime | None:
    """'39 days ago' / 'Today' → the day it was posted (give or take one: the list only shows how old a job is)."""
    t = (age or "").strip().lower()
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    if t == "today":
        return today
    if t == "yesterday":
        return today - timedelta(days=1)
    m = _CSJ_AGE.search(t)
    return today - timedelta(days=int(m.group(1)) * _CSJ_DAYS[m.group(2).lower()]) if m else None


def _csj_salary(text: str | None) -> tuple[float | None, float | None, str | None, str | None]:
    """'EUR 2,123.00 per month' → (2123.0, None, 'EUR', 'month'); 'Competitive' → nothing."""
    t = text or ""
    nums = [float(n.replace(",", "")) * (1000 if k else 1) for n, k in _CSJ_MONEY.findall(t)]
    if not nums:
        return None, None, None, None
    currency = next((code for mark, code in _CSJ_CURRENCIES if mark in t), None)
    period = next((p for word, p in _CSJ_PERIODS if word in t.lower()), None)
    return nums[0], (nums[1] if len(nums) > 1 else None), currency, period


def parse_cybersecurityjobsite_listing(text: str) -> tuple[list[PostingDraft], str | None]:
    """One page of a Madgex job search: its jobs, and the next page's URL (None on the last page)."""
    tree = HTMLParser(text)
    drafts: list[PostingDraft] = []
    for li in tree.css("li.lister__item"):
        a = li.css_first(".lister__header a")
        href = (a.attributes.get("href") or "").strip() if a is not None else ""
        m = _CSJ_ID.search(href)
        title = _txt(a)
        if not m or not title:
            continue  # the ad slot between the jobs
        loc = _txt(li.css_first(".lister__meta-item--location"))
        salary = _txt(li.css_first(".lister__meta-item--salary"))
        lo, hi, currency, period = _csj_salary(salary)
        drafts.append(PostingDraft(
            external_id=m.group(1), url=urljoin(CSJ_BASE, href), title=title,
            company_name=_txt(li.css_first(".lister__meta-item--recruiter")) or None,
            location=loc or None, city=detect_city(loc), country=detect_country(loc),
            remote_type=detect_remote(title, loc), salary_min=lo, salary_max=hi,
            salary_currency=currency if lo else None, salary_period=period if lo else None,
            salary_text=salary if lo else None,  # "Competitive" says nothing
            description=_txt(li.css_first(".lister__description")) or None,  # the first ~150 characters
            posted_at=_csj_posted(_txt(li.css_first(".job-actions__action.pipe"))),
            # "backfill": copied from another site (the employer's own, usually), not posted here by the employer
            raw={"backfill": True} if "lister__item--is-backfill" in (li.attributes.get("class") or "") else {},
        ))
    nxt = tree.css_first(".paginator a[rel=next]")
    nxt_href = (nxt.attributes.get("href") or "").strip() if nxt is not None else ""
    return drafts, (urljoin(CSJ_BASE, nxt_href) if nxt_href else None)


def parse_cybersecurityjobsite_detail(text: str) -> dict:
    """A job's page: its schema.org JobPosting (full text, dates), the facts list beside it, and the analytics data,
    whose ApplicationURL is where "Apply" leads: for a copied ad, the original on the employer's site or ATS."""
    jp = next(iter(job_postings(text)), {})
    facts: dict[str, str] = {}
    for dl in HTMLParser(text).css("dl"):
        for dt, dd in zip(dl.css("dt"), dl.css("dd")):
            if _txt(dt):
                facts[_txt(dt)] = _txt(dd)
    layer: dict = {}
    m = _CSJ_LAYER.search(text)
    if m:
        try:
            data = json.loads(m.group(1), strict=False)
            layer = data[0] if isinstance(data, list) and data and isinstance(data[0], dict) else {}
        except json.JSONDecodeError:
            layer = {}
    org = jp.get("hiringOrganization")
    return {
        "description": html_to_text(htmllib.unescape(jp.get("description") or "")),
        "posted_at": parse_dt(str(jp.get("datePosted") or "")),
        "expires_at": parse_dt(str(jp.get("validThrough") or "")),
        "company": org.get("name") if isinstance(org, dict) else None,
        "remote": str(jp.get("jobLocationType") or "").upper() == "TELECOMMUTE",
        "job_id": str(layer.get("JobId") or "") or None,
        "apply_url": (layer.get("ApplicationURL") or "").strip() or None,
        "employment_type": facts.get("Job Type") or layer.get("Job Type") or None,
        "role": facts.get("Job Role") or None,
    }


@register
class CyberSecurityJobsiteAdapter(SourceAdapter):
    """cybersecurityjobsite.com, a UK board for security jobs (Madgex): its country page (config `path`), 20 jobs a
    page. Nearly every Croatian job there is a copy of an ad posted elsewhere, so most join jobs already known."""

    name = "cybersecurityjobsite"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        """Every page, each run: the Croatia list is two pages, so each run is a complete listing."""
        url = urljoin(CSJ_BASE, ctx.config.get("path", "/jobs/croatia/"))
        max_pages = int(ctx.config.get("max_pages", 5))
        found: dict[str, PostingDraft] = {}
        for _ in range(max_pages):
            res = ctx.fetch(url, cache_ttl_minutes=30)
            if res.status >= 400:
                raise ParseError(f"cybersecurityjobsite {url} returned {res.status}")
            drafts, nxt = parse_cybersecurityjobsite_listing(res.text)
            if not drafts and not _CSJ_FOUND.search(res.text):
                raise ParseError(f"cybersecurityjobsite {url}: no jobs and no 'Found N jobs' header")
            fresh = [d for d in drafts if d.external_id not in found]
            found.update((d.external_id, d) for d in fresh)
            if nxt is None or not fresh:
                return Listing(list(found.values()), complete=True)
            url = nxt
        return Listing(list(found.values()), complete=False)  # more pages than max_pages

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        res = ctx.fetch(draft.url, cache_ttl_minutes=24 * 60)
        if not res.ok:
            return draft
        d = parse_cybersecurityjobsite_detail(res.text)
        draft.description = d["description"] or draft.description
        draft.posted_at = d["posted_at"] or draft.posted_at
        draft.expires_at = d["expires_at"] or draft.expires_at
        draft.employment_type = d["employment_type"] or draft.employment_type
        if d["remote"]:
            draft.remote_type = "remote"
        if d["apply_url"] and d["job_id"] == draft.external_id:  # dedup joins it to the original ad by this link
            draft.apply_url = d["apply_url"]
        if d["role"]:
            draft.tags = list(dict.fromkeys([*draft.tags, d["role"]]))
        draft.details_complete = bool(d["description"])
        return draft
