"""Remote-job boards for the `hr_plus_remote_eu` mode. All public JSON/RSS feeds (fetched through the router).

Every posting here is remote; whether it's open to someone living in Croatia is decided by the scope prefilter
(country restrictions) and then by Haiku triage (`eligible_from_croatia`).
"""

from __future__ import annotations

import html as htmllib
import json
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from jobradar.geo import detect_country
from jobradar.sources.base import Listing, PostingDraft, RunContext, SourceAdapter, register
from jobradar.sources.boards import ParseError
from jobradar.util import clean_text, html_to_text, parse_dt

DEV_WORDS = re.compile(r"develop|engineer|programm|software|backend|back-end|frontend|full[ -]?stack|devops|python|java|"
                       r"typescript|react|node|data", re.I)


def loads_lenient(text: str):
    """JSON, also when a renderer wrapped it in <html><body><pre>…</pre>."""
    t = text.strip()
    if t.startswith("<"):
        m = re.search(r"<pre[^>]*>(.*?)</pre>", t, re.S)
        t = htmllib.unescape(m.group(1)) if m else re.sub(r"<[^>]+>", "", t)
    return json.loads(t)


def _get_json(ctx: RunContext, url: str):
    res = ctx.fetch(url, cache_ttl_minutes=60)
    if res.status >= 400:
        raise ParseError(f"{url} returned {res.status}")
    try:
        return loads_lenient(res.text)
    except json.JSONDecodeError as e:
        raise ParseError(f"{url} is not JSON") from e


def _remote_draft(*, ext, url, title, company, location, description=None, posted=None, tags=None, **kw) -> PostingDraft:
    loc = clean_text(location or "") or "Remote"
    return PostingDraft(
        external_id=str(ext), url=url, title=clean_text(title), company_name=company, location=loc,
        country=detect_country(loc), remote_type="remote", description=description or None, posted_at=posted,
        tags=[t for t in (tags or []) if t][:15], details_complete=bool(description), raw={"query_mode": "remote_eu"}, **kw,
    )


def _rss_items(text: str) -> list[dict]:
    out = []
    for item in re.findall(r"<item>(.*?)</item>", text, re.S):
        def tag(name: str, _i: str = item) -> str:
            m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", _i, re.S)
            return htmllib.unescape(re.sub(r"^<!\[CDATA\[|\]\]>$", "", m.group(1).strip())) if m else ""
        out.append({k: tag(k) for k in ("title", "link", "guid", "pubDate", "description", "region", "category")})
    return out


def _rss_date(v: str):
    try:
        return parsedate_to_datetime(v).astimezone(UTC).replace(tzinfo=None) if v else None
    except (TypeError, ValueError):
        return None


@register
class RemotiveAdapter(SourceAdapter):
    name = "remotive"

    def listing(self, ctx: RunContext) -> Listing:
        data = _get_json(ctx, f"https://remotive.com/api/remote-jobs?category={ctx.config.get('category', 'software-dev')}")
        return Listing([_remote_draft(
            ext=j["id"], url=j["url"], title=j["title"], company=j.get("company_name"),
            location=j.get("candidate_required_location"), description=html_to_text(j.get("description")),
            posted=parse_dt(j.get("publication_date")), tags=j.get("tags"), salary_text=j.get("salary") or None,
            employment_type=j.get("job_type"),
        ) for j in data.get("jobs", [])], complete=True)


@register
class RemoteOKAdapter(SourceAdapter):
    name = "remoteok"

    def listing(self, ctx: RunContext) -> Listing:
        data = _get_json(ctx, "https://remoteok.com/api")
        drafts = []
        for j in data if isinstance(data, list) else []:
            if not isinstance(j, dict) or "id" not in j or not j.get("position"):
                continue  # the first element is a legal notice
            if not DEV_WORDS.search(j.get("position", "") + " " + " ".join(j.get("tags") or [])):
                continue
            drafts.append(_remote_draft(
                ext=j["id"], url=j.get("url") or f"https://remoteok.com/remote-jobs/{j['id']}", title=j["position"],
                company=j.get("company"), location=j.get("location"), description=html_to_text(j.get("description")),
                posted=parse_dt(j.get("date")), tags=j.get("tags"), apply_url=j.get("apply_url"),
                salary_min=float(j["salary_min"]) if j.get("salary_min") else None,
                salary_max=float(j["salary_max"]) if j.get("salary_max") else None,
                salary_currency="USD" if j.get("salary_min") else None, salary_period="year" if j.get("salary_min") else None,
            ))
        return Listing(drafts, complete=False)


@register
class WeWorkRemotelyAdapter(SourceAdapter):
    name = "weworkremotely"

    def listing(self, ctx: RunContext) -> Listing:
        drafts = []
        for cat in ctx.config.get("categories", ["remote-back-end-programming-jobs", "remote-full-stack-programming-jobs"]):
            res = ctx.fetch(f"https://weworkremotely.com/categories/{cat}.rss", cache_ttl_minutes=60)
            if res.status >= 400:
                raise ParseError(f"wwr {cat} returned {res.status}")
            for it in _rss_items(res.text):
                company, _, title = it["title"].partition(":")
                drafts.append(_remote_draft(
                    ext=it["guid"] or it["link"], url=it["link"], title=title or it["title"], company=company.strip() or None,
                    location=it["region"], description=html_to_text(it["description"]), posted=_rss_date(it["pubDate"]),
                    tags=[it["category"]],
                ))
        return Listing(drafts, complete=False)


@register
class HimalayasAdapter(SourceAdapter):
    name = "himalayas"

    def listing(self, ctx: RunContext) -> Listing:
        drafts = []
        for page in range(int(ctx.config.get("max_pages", 2))):
            data = _get_json(ctx, f"https://himalayas.app/jobs/api?limit=100&offset={page * 100}")
            jobs = data.get("jobs", [])
            for j in jobs:
                if not DEV_WORDS.search(j.get("title", "") + " " + " ".join(j.get("categories") or [])):
                    continue
                restr = j.get("locationRestrictions") or []
                pub = j.get("pubDate")
                drafts.append(_remote_draft(
                    ext=j.get("guid") or j.get("applicationLink"), url=j.get("applicationLink") or "", title=j.get("title", ""),
                    company=j.get("companyName"), location=", ".join(restr) if restr else "Worldwide",
                    description=html_to_text(j.get("description")), tags=j.get("categories"),
                    posted=datetime.fromtimestamp(pub, UTC).replace(tzinfo=None) if isinstance(pub, (int, float)) else None,
                    seniority=", ".join(j.get("seniority") or []) or None,
                    salary_min=j.get("minSalary"), salary_max=j.get("maxSalary"),
                    salary_currency=j.get("currency"), salary_period="year" if j.get("minSalary") else None,
                ))
            if len(jobs) < 100:
                break
        return Listing(drafts, complete=False)


@register
class JobicyAdapter(SourceAdapter):
    name = "jobicy"

    def listing(self, ctx: RunContext) -> Listing:
        data = _get_json(ctx, f"https://jobicy.com/api/v2/remote-jobs?count=100&geo={ctx.config.get('geo', 'europe')}"
                              f"&industry={ctx.config.get('industry', 'engineering')}")
        return Listing([_remote_draft(
            ext=j["id"], url=j.get("url", ""), title=j.get("jobTitle", ""), company=j.get("companyName"),
            location=j.get("jobGeo"), description=html_to_text(j.get("jobDescription")), posted=parse_dt(j.get("pubDate")),
            seniority=j.get("jobLevel"), employment_type=", ".join(j["jobType"]) if isinstance(j.get("jobType"), list) else j.get("jobType"),
            salary_min=j.get("annualSalaryMin"), salary_max=j.get("annualSalaryMax"), salary_currency=j.get("salaryCurrency"),
            salary_period="year" if j.get("annualSalaryMin") else None,
        ) for j in data.get("jobs", [])], complete=True)


@register
class HNWhoIsHiringAdapter(SourceAdapter):
    """The monthly HN thread: only top-level comments mentioning remote + Europe/EU/worldwide/CET."""

    name = "hn_whoishiring"
    WANT = re.compile(r"remote", re.I)
    WHERE = re.compile(r"\b(eu|europe|emea|worldwide|anywhere|cet|cest|global)\b", re.I)

    def listing(self, ctx: RunContext) -> Listing:
        stories = _get_json(ctx, "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=5")
        story = next((h for h in stories.get("hits", []) if "who is hiring" in (h.get("title") or "").lower()), None)
        if not story:
            return Listing([], complete=False)
        item = _get_json(ctx, f"https://hn.algolia.com/api/v1/items/{story['objectID']}")
        drafts = []
        for c in item.get("children") or []:
            text = html_to_text(c.get("text"))
            if not text or not self.WANT.search(text) or not self.WHERE.search(text) or not DEV_WORDS.search(text):
                continue
            first = text.split("\n", 1)[0]
            parts = [p.strip() for p in first.split("|")]
            drafts.append(_remote_draft(
                ext=c["id"], url=f"https://news.ycombinator.com/item?id={c['id']}",
                title=(parts[1] if len(parts) > 1 else first)[:150], company=parts[0][:100] if parts else None,
                location=next((p for p in parts if self.WHERE.search(p) or "remote" in p.lower()), "Remote"),
                description=text, posted=parse_dt(c.get("created_at")),
            ))
        return Listing(drafts, complete=False)


def _spec(key: str, name: str, adapter: str, cadence_h: int, config: dict | None = None, priority: int = 55) -> dict:
    return {"key": key, "name": name, "kind": "remote", "adapter": adapter, "mode": "remote_eu", "priority": priority,
            "cadence_minutes": cadence_h * 60, "config": {"stale_days": 30, **(config or {})}}


REMOTE_SOURCES: list[dict] = [
    _spec("remotive:dev", "Remotive — software dev", "remotive", 12),
    _spec("remoteok:dev", "Remote OK — dev", "remoteok", 12),
    _spec("wwr:dev", "We Work Remotely — back-end & full-stack", "weworkremotely", 12),
    _spec("himalayas:dev", "Himalayas — dev", "himalayas", 24),
    _spec("jobicy:eu", "Jobicy — Europe engineering", "jobicy", 24),
    _spec("hn:whoishiring", "HN Who is hiring (remote EU)", "hn_whoishiring", 7 * 24, priority=40),
]
