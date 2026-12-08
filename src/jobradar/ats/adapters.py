"""Adapters for applicant-tracking systems with public job feeds. No LLM involved.

Verified against live responses (2026-11-12): Greenhouse, Workable, BambooHR; TalentLyft (2026-12-01). The others
follow each vendor's documented public endpoints and parse defensively; when one fails on a real company, the source
degrades and the recipe agent / `jobradar dev fetch` capture a fixture so it can be fixed.

Source config always carries the ATS identifiers (token / subdomain / site...) plus optional `company_name`.
Every listing is complete (an ATS board lists all open jobs), so closing detection works.
"""

from __future__ import annotations

import html as htmllib
import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from jobradar.careers.jsonld import draft_from_jobposting, job_postings
from jobradar.fetch.types import BudgetExceeded, FetchError
from jobradar.geo import detect_city, detect_country, detect_remote
from jobradar.sources.base import Listing, PostingDraft, RunContext, SourceAdapter, register
from jobradar.sources.boards import ParseError
from jobradar.util import clean_text, html_to_text, parse_dt


def _loc(*parts: Any) -> str:
    return ", ".join(str(p).strip() for p in parts if p and str(p).strip())


def _ms(v: Any) -> datetime | None:
    if isinstance(v, (int, float)) and v > 10**11:
        return datetime.fromtimestamp(v / 1000, UTC).replace(tzinfo=None)
    return None


def _json(ctx: RunContext, url: str, **kw) -> Any:
    res = ctx.fetch(url, cache_ttl_minutes=kw.pop("cache_ttl_minutes", 20), **kw)
    if res.status == 404:
        raise ParseError(f"ATS board not found (404): {url}")
    if res.status >= 400:
        raise ParseError(f"ATS returned {res.status}: {url}")
    try:
        from jobradar.sources.remote import loads_lenient

        return loads_lenient(res.text)
    except json.JSONDecodeError as e:
        raise ParseError(f"ATS returned non-JSON from {url}") from e


class AtsAdapter(SourceAdapter):
    def company(self, ctx: RunContext, fallback: str | None = None) -> str | None:
        return ctx.config.get("company_name") or fallback

    def draft(self, ctx: RunContext, *, ext: Any, url: str, title: str, location: str = "", remote_hint: str = "",
              **kw: Any) -> PostingDraft:
        loc = (location or "").strip(" ,/")
        remote = kw.pop("remote_type", None) or detect_remote(title, loc, remote_hint)
        return PostingDraft(
            external_id=str(ext), url=url, title=clean_text(title), location=loc or None, city=detect_city(loc),
            country=detect_country(loc), remote_type=remote, company_name=kw.pop("company_name", None) or self.company(ctx),
            **kw,
        )


# ---------------------------------------------------------------- Greenhouse (verified)


@register
class GreenhouseAdapter(AtsAdapter):
    name = "greenhouse"

    def listing(self, ctx: RunContext) -> Listing:
        token = ctx.config["token"]
        data = _json(ctx, f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true")
        drafts = []
        for j in data.get("jobs", []):
            content = htmllib.unescape(j.get("content") or "")
            drafts.append(self.draft(
                ctx, ext=j["id"], url=j.get("absolute_url") or "", title=j.get("title", ""),
                location=(j.get("location") or {}).get("name", ""), description=html_to_text(content) or None,
                posted_at=parse_dt(j.get("first_published") or j.get("updated_at")), details_complete=bool(content),
                company_name=self.company(ctx, j.get("company_name")),
                tags=[d.get("name") for d in j.get("departments") or [] if d.get("name")],
            ))
        return Listing(drafts, complete=True)


# ---------------------------------------------------------------- Lever


@register
class LeverAdapter(AtsAdapter):
    name = "lever"

    def listing(self, ctx: RunContext) -> Listing:
        site = ctx.config["site"]
        host = "api.eu.lever.co" if ctx.config.get("region") == "eu" else "api.lever.co"
        data = _json(ctx, f"https://{host}/v0/postings/{site}?mode=json")
        drafts = []
        for j in data if isinstance(data, list) else []:
            cat = j.get("categories") or {}
            locs = cat.get("allLocations") or ([cat.get("location")] if cat.get("location") else [])
            body = "\n\n".join(filter(None, [
                j.get("descriptionPlain"),
                *[f"{lst.get('text')}\n{html_to_text(lst.get('content'))}" for lst in j.get("lists") or []],
                j.get("additionalPlain"),
            ]))
            wt = (j.get("workplaceType") or "").lower()
            drafts.append(self.draft(
                ctx, ext=j["id"], url=j.get("hostedUrl") or "", title=j.get("text", ""), location=" / ".join(x for x in locs if x),
                remote_type={"remote": "remote", "hybrid": "hybrid", "onsite": "onsite", "on-site": "onsite"}.get(wt),
                employment_type=cat.get("commitment"), description=clean_text(body) or None,
                posted_at=_ms(j.get("createdAt")), apply_url=j.get("applyUrl"), details_complete=bool(body),
                tags=[t for t in (cat.get("team"), cat.get("department")) if t],
            ))
        return Listing(drafts, complete=True)


# ---------------------------------------------------------------- Workable (verified)


@register
class WorkableAdapter(AtsAdapter):
    name = "workable"

    def listing(self, ctx: RunContext) -> Listing:
        sub = ctx.config["subdomain"]
        data = _json(ctx, f"https://apply.workable.com/api/v1/widget/accounts/{sub}?details=true")
        drafts = []
        for j in data.get("jobs", []):
            locs = j.get("locations") or []
            loc = " / ".join(_loc(x.get("city"), x.get("region"), x.get("country")) for x in locs if isinstance(x, dict)) \
                or _loc(j.get("city"), j.get("state"), j.get("country"))
            desc = html_to_text(j.get("description"))
            drafts.append(self.draft(
                ctx, ext=j.get("shortcode") or j.get("code"), url=j.get("url") or j.get("shortlink") or "",
                title=j.get("title", ""), location=loc, remote_type="remote" if j.get("telecommuting") else None,
                employment_type=j.get("employment_type"), seniority=j.get("experience"),
                description=desc or None, posted_at=parse_dt(j.get("published_on") or j.get("created_at")),
                apply_url=j.get("application_url"), details_complete=bool(desc),
                company_name=self.company(ctx, data.get("name")),
                tags=[t for t in (j.get("department"), j.get("function")) if t],
            ))
        return Listing(drafts, complete=True)


# ---------------------------------------------------------------- BambooHR (verified)

_BAMBOO_LOCTYPE = {"0": "onsite", "1": "remote", "2": "hybrid"}


@register
class BambooHRAdapter(AtsAdapter):
    name = "bamboohr"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        sub = ctx.config["subdomain"]
        try:
            data = _json(ctx, f"https://{sub}.bamboohr.com/careers/list")
        except ParseError:
            return self._embed_listing(ctx, sub)  # embed-only setups have no public JSON list
        drafts = []
        for j in data.get("result", []):
            loc = j.get("location") or {}
            ats = j.get("atsLocation") or {}
            location = _loc(loc.get("city") or ats.get("city"), loc.get("state") or ats.get("state"), ats.get("country"))
            drafts.append(self.draft(
                ctx, ext=j["id"], url=f"https://{sub}.bamboohr.com/careers/{j['id']}", title=j.get("jobOpeningName", ""),
                location=location, remote_type="remote" if j.get("isRemote") else _BAMBOO_LOCTYPE.get(str(j.get("locationType"))),
                employment_type=j.get("employmentStatusLabel"),
                tags=[j["departmentLabel"]] if j.get("departmentLabel") else [],
            ))
        return Listing(drafts, complete=True)

    def _embed_listing(self, ctx: RunContext, sub: str) -> Listing:
        """The JS widget's HTML fragment: an empty body means no open positions (a valid, complete listing)."""
        res = ctx.fetch(f"https://{sub}.bamboohr.com/jobs/embed2.php?version=1.0.0", cache_ttl_minutes=20)
        if res.status >= 400:
            raise ParseError(f"bamboohr embed {res.status}")
        drafts = []
        for m in re.finditer(r'href="[^"]*?(?:view\.php\?id=|/careers/)(\d+)[^"]*"[^>]*>(.*?)</a>', res.text, re.S):
            title = html_to_text(m.group(2))
            if title:
                drafts.append(self.draft(ctx, ext=m.group(1), url=f"https://{sub}.bamboohr.com/careers/{m.group(1)}", title=title))
        return Listing(drafts, complete=True, notes=["bamboohr embed listing"])

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        sub = ctx.config["subdomain"]
        data = _json(ctx, f"https://{sub}.bamboohr.com/careers/{draft.external_id}/detail", cache_ttl_minutes=24 * 60)
        jo = (data.get("result") or {}).get("jobOpening") or {}
        draft.description = html_to_text(jo.get("description")) or draft.description
        draft.posted_at = parse_dt(jo.get("datePosted")) or draft.posted_at
        if jo.get("minimumExperience"):
            draft.raw["minimum_experience"] = jo["minimumExperience"]
        if jo.get("compensation"):
            draft.salary_text = str(jo["compensation"])[:200]
        draft.details_complete = bool(draft.description)
        return draft


# ---------------------------------------------------------------- Teamtailor (RSS)


@register
class TeamtailorAdapter(AtsAdapter):
    name = "teamtailor"

    def listing(self, ctx: RunContext) -> Listing:
        site = ctx.config["site"].rstrip("/")
        res = ctx.fetch(f"{site}/jobs.rss", cache_ttl_minutes=20)
        if res.status >= 400:
            raise ParseError(f"teamtailor rss {res.status}")
        drafts = []
        for item in re.findall(r"<item>(.*?)</item>", res.text, re.S):
            def tag(name: str, _item: str = item) -> str:
                m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", _item, re.S)
                return re.sub(r"^<!\[CDATA\[|\]\]>$", "", m.group(1).strip()) if m else ""

            link = tag("link")
            locs = re.findall(r"<tt:city>(.*?)</tt:city>", item) + re.findall(r"<tt:country>(.*?)</tt:country>", item)
            remote = tag("remoteStatus") or tag("tt:remoteStatus")
            drafts.append(self.draft(
                ctx, ext=tag("guid") or link, url=link, title=htmllib.unescape(tag("title")), location=", ".join(locs),
                remote_hint=remote, description=html_to_text(htmllib.unescape(tag("description"))) or None,
                posted_at=parse_dt(tag("pubDate")) if "T" in tag("pubDate") else _rss_date(tag("pubDate")),
                details_complete=True,
            ))
        return Listing(drafts, complete=True)


def _rss_date(v: str) -> datetime | None:
    from email.utils import parsedate_to_datetime

    try:
        return parsedate_to_datetime(v).astimezone(UTC).replace(tzinfo=None) if v else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- Recruitee


@register
class RecruiteeAdapter(AtsAdapter):
    name = "recruitee"

    def listing(self, ctx: RunContext) -> Listing:
        sub = ctx.config["subdomain"]
        data = _json(ctx, f"https://{sub}.recruitee.com/api/offers/")
        drafts = []
        for j in data.get("offers", []):
            desc = "\n\n".join(filter(None, [html_to_text(j.get("description")), html_to_text(j.get("requirements"))]))
            remote = "remote" if j.get("remote") else ("hybrid" if j.get("hybrid") else None)
            drafts.append(self.draft(
                ctx, ext=j["id"], url=j.get("careers_url") or f"https://{sub}.recruitee.com/o/{j.get('slug')}",
                title=j.get("title", ""), location=j.get("location") or _loc(j.get("city"), j.get("country")),
                remote_type=remote, employment_type=j.get("employment_type_code"), description=desc or None,
                posted_at=parse_dt(j.get("published_at") or j.get("created_at")), details_complete=bool(desc),
                company_name=self.company(ctx, j.get("company_name")),
            ))
        return Listing(drafts, complete=True)


# ---------------------------------------------------------------- SmartRecruiters


@register
class SmartRecruitersAdapter(AtsAdapter):
    name = "smartrecruiters"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        company = ctx.config["company"]
        drafts, offset, total = [], 0, 1
        while offset < total and offset < 500:
            data = _json(ctx, f"https://api.smartrecruiters.com/v1/companies/{company}/postings?limit=100&offset={offset}")
            total = int(data.get("totalFound") or 0)
            content = data.get("content") or []
            for j in content:
                loc = j.get("location") or {}
                remote = "remote" if loc.get("remote") else ("hybrid" if loc.get("hybrid") else None)
                drafts.append(self.draft(
                    ctx, ext=j["id"], url=f"https://jobs.smartrecruiters.com/{company}/{j['id']}", title=j.get("name", ""),
                    location=loc.get("fullLocation") or _loc(loc.get("city"), loc.get("country")), remote_type=remote,
                    employment_type=(j.get("typeOfEmployment") or {}).get("label"),
                    seniority=(j.get("experienceLevel") or {}).get("label"), posted_at=parse_dt(j.get("releasedDate")),
                    company_name=self.company(ctx, (j.get("company") or {}).get("name")), raw={"ref": j.get("ref")},
                ))
            if not content:
                break
            offset += len(content)
        return Listing(drafts, complete=True)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        ref = draft.raw.get("ref") or f"https://api.smartrecruiters.com/v1/companies/{ctx.config['company']}/postings/{draft.external_id}"
        data = _json(ctx, ref, cache_ttl_minutes=24 * 60)
        sections = ((data.get("jobAd") or {}).get("sections")) or {}
        parts = [html_to_text((sections.get(k) or {}).get("text")) for k in
                 ("companyDescription", "jobDescription", "qualifications", "additionalInformation")]
        draft.description = "\n\n".join(p for p in parts if p) or draft.description
        draft.apply_url = data.get("applyUrl") or draft.apply_url
        draft.details_complete = bool(draft.description)
        return draft


# ---------------------------------------------------------------- Personio (XML feed)


@register
class PersonioAdapter(AtsAdapter):
    name = "personio"

    def listing(self, ctx: RunContext) -> Listing:
        sub, tld = ctx.config["subdomain"], ctx.config.get("tld", "de")
        res = ctx.fetch(f"https://{sub}.jobs.personio.{tld}/xml?language=en", cache_ttl_minutes=20)
        if res.status >= 400:
            raise ParseError(f"personio xml {res.status}")
        drafts = []
        for pos in re.findall(r"<position>(.*?)</position>", res.text, re.S):
            def tag(name: str, _p: str = pos) -> str:
                m = re.search(rf"<{name}>(.*?)</{name}>", _p, re.S)
                return htmllib.unescape(re.sub(r"^<!\[CDATA\[|\]\]>$", "", m.group(1).strip())) if m else ""

            descs = re.findall(r"<jobDescription>\s*<name>(.*?)</name>\s*<value>(.*?)</value>", pos, re.S)
            body = "\n\n".join(f"{htmllib.unescape(n)}\n{html_to_text(htmllib.unescape(re.sub(r'^<!\[CDATA\[|\]\]>$', '', v.strip())))}"
                               for n, v in descs)
            pid = tag("id")
            drafts.append(self.draft(
                ctx, ext=pid, url=f"https://{sub}.jobs.personio.{tld}/job/{pid}", title=tag("name"),
                location=tag("office"), employment_type=tag("employmentType"), seniority=tag("seniority") or None,
                description=clean_text(body) or None, posted_at=parse_dt(tag("createdAt")), details_complete=bool(body),
                tags=[t for t in (tag("department"), tag("recruitingCategory")) if t],
            ))
        return Listing(drafts, complete=True)


# ---------------------------------------------------------------- Ashby


@register
class AshbyAdapter(AtsAdapter):
    name = "ashby"

    def listing(self, ctx: RunContext) -> Listing:
        name = ctx.config["name"]
        data = _json(ctx, f"https://api.ashbyhq.com/posting-api/job-board/{name}?includeCompensation=true")
        drafts = []
        for j in data.get("jobs", []):
            if j.get("isListed") is False:
                continue
            locs = [j.get("location")] + [x.get("location") for x in j.get("secondaryLocations") or [] if isinstance(x, dict)]
            wt = (j.get("workplaceType") or "").lower()
            comp = (j.get("compensation") or {}).get("compensationTierSummary")
            desc = j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml"))
            drafts.append(self.draft(
                ctx, ext=j["id"], url=j.get("jobUrl") or "", title=j.get("title", ""), location=" / ".join(filter(None, locs)),
                remote_type="remote" if j.get("isRemote") or wt == "remote" else ({"hybrid": "hybrid", "onsite": "onsite"}.get(wt)),
                employment_type=j.get("employmentType"), description=clean_text(desc) or None, salary_text=comp,
                posted_at=parse_dt(j.get("publishedAt")), apply_url=j.get("applyUrl"), details_complete=bool(desc),
                tags=[t for t in (j.get("department"), j.get("team")) if t],
            ))
        return Listing(drafts, complete=True)


# ---------------------------------------------------------------- Workday (CXS JSON API)


def _croatia_facets(facets: list[dict], words: list[str]) -> dict[str, list[str]]:
    """Workday nests location facets (locationMainGroup → locationCountry / primaryLocation); the parameter to send
    is the innermost group's `facetParameter`. Prefer the country facet on its own."""
    found: dict[str, list[str]] = {}

    def scan(param: str | None, values: list[dict]) -> None:
        for v in values or []:
            if isinstance(v.get("values"), list) and v.get("facetParameter"):
                scan(v["facetParameter"], v["values"])
            elif param and v.get("id") and any(w in str(v.get("descriptor", "")).lower() for w in words):
                found.setdefault(param, []).append(v["id"])

    for f in facets:
        scan(f.get("facetParameter"), f.get("values") or [])
    for key in ("locationCountry", "Location_Country", "country"):
        if key in found:
            return {key: found[key]}
    return found


@register
class WorkdayAdapter(AtsAdapter):
    """Big companies' Workday boards list jobs worldwide; we narrow to Croatia via the location facet when possible."""

    name = "workday"
    has_details = True

    def _base(self, ctx: RunContext) -> tuple[str, str]:
        c = ctx.config
        host = f"https://{c['tenant']}.{c['wd']}.myworkdayjobs.com"
        return host, f"{host}/wday/cxs/{c['tenant']}/{c['site']}"

    def _post(self, ctx: RunContext, api: str, payload: dict) -> dict:
        res = ctx.fetch(f"{api}/jobs", method="POST", body=payload, cache_ttl_minutes=20,
                        headers={"Content-Type": "application/json", "Accept": "application/json"})
        if res.status >= 400:
            raise ParseError(f"workday {res.status}")
        try:
            return json.loads(res.text)
        except json.JSONDecodeError as e:
            raise ParseError("workday returned non-JSON") from e

    def listing(self, ctx: RunContext) -> Listing:
        try:
            return self._api_listing(ctx)
        except (FetchError, ParseError) as e:
            fallback = self._sitemap_listing(ctx, e)
            if fallback is None:
                raise
            return fallback

    def _sitemap_listing(self, ctx: RunContext, err: Exception) -> Listing | None:
        """The jobs API is a POST, and BrightData's POSTs to Workday fail on about half the runs ("Failed to fetch",
        Infobip 2026-11/12), while a plain GET of the board's siteMap.xml works. The sitemap lists only the newest jobs
        (Infobip's: the latest 100 worldwide) with the place and title in each URL, so this is a partial listing: it
        finds new jobs in Croatia and keeps known ones seen, and closes nothing. None if the sitemap fails too."""
        host, _ = self._base(ctx)
        cfg = ctx.config
        try:
            res = ctx.fetch(f"{host}/{cfg['site']}/siteMap.xml", cache_ttl_minutes=20)
        except FetchError:
            return None
        if res.status >= 400 or "<urlset" not in res.text:
            return None
        country_words = [w.lower() for w in cfg.get("country_words", ["croatia", "hrvatska", "zagreb"])]
        lang = cfg.get("lang", "en-US")
        drafts: dict[str, PostingDraft] = {}
        for loc in re.findall(r"<loc>\s*(.*?)\s*</loc>", res.text, re.S):
            m = re.search(r"/job/[^?#]+", htmllib.unescape(loc))
            if not m:
                continue
            path = m.group(0).rstrip("/")  # /job/<Place>/<Title>_<id>, as the API's externalPath
            parts = path.split("/")[2:]
            if not parts or parts[-1].rsplit("_", 1)[0] == parts[-1]:
                continue
            ext, url = path.rsplit("_", 1)[-1], f"{host}/{lang}/{cfg['site']}{path}"
            title = re.sub(r"\s+", " ", parts[-1].rsplit("_", 1)[0].replace("-", " ")).strip()
            place = re.sub(r"\s+", " ", parts[0].replace("-", " ")).strip() if len(parts) > 1 else ""
            if ext in drafts:
                continue
            if ext in ctx.known_ids:  # stored with its real title and place: the sitemap only says it is still up
                drafts[ext] = PostingDraft(external_id=ext, url=url, title=title or ext, stub=True)
            elif place and any(w in place.lower() for w in country_words):
                # The title is a stand-in spelled from the URL until the job's page (IT titles, this run) or the next
                # API listing gives the real one.
                drafts[ext] = self.draft(ctx, ext=ext, url=url, title=title or ext, location=place,
                                         raw={"path": path, "via": "sitemap"})
        note = f"workday jobs API failed ({str(err)[:160]}); read siteMap.xml instead: newest jobs only, nothing closed"
        return Listing(list(drafts.values()), complete=False, notes=[note])

    def _api_listing(self, ctx: RunContext) -> Listing:
        host, api = self._base(ctx)
        cfg = ctx.config
        # applied_facets: set by hand; learned_facets: the Croatia facet a previous run found (saves a request a run)
        facets = dict(cfg.get("applied_facets") or cfg.get("learned_facets") or {})
        country_words = [w.lower() for w in cfg.get("country_words", ["croatia", "hrvatska", "zagreb"])]
        page_size, max_pages = 20, int(cfg.get("max_pages", 10))
        search = cfg.get("search_text", "")

        def page(offset: int) -> dict:
            body = {"appliedFacets": facets, "limit": page_size, "offset": offset, "searchText": search}
            return self._post(ctx, api, body)

        first = page(0)
        learned: dict | None = None
        if facets and not cfg.get("applied_facets") and not first.get("total"):
            facets = {}  # the remembered facet may be stale (Workday renumbered it): look for it again
            first = page(0)
            learned = {}
        if not facets:
            # Find the location facet values naming Croatia and re-query with them (one extra request, saves many).
            facets = _croatia_facets(first.get("facets") or [], country_words)
            if facets:
                learned = facets
                first = page(0)
        total = int(first.get("total") or 0)
        postings = list(first.get("jobPostings") or [])
        offset, notes = page_size, []
        while offset < total and offset // page_size < max_pages:
            try:
                postings += page(offset).get("jobPostings") or []
            except (FetchError, ParseError) as e:
                # BrightData's POSTs to Workday fail now and then. Keep what the earlier pages found (the run would
                # otherwise lose them all) and close nothing: the listing is incomplete.
                notes.append(f"workday page at offset {offset} failed, listing incomplete: {e}")
                break
            offset += page_size
        lang = cfg.get("lang", "en-US")
        drafts = []
        for j in postings:
            path = j.get("externalPath") or ""
            if not facets and not any(w in (j.get("locationsText") or "").lower() for w in country_words):
                continue  # no facet available: filter client-side
            drafts.append(self.draft(
                ctx, ext=path.rsplit("_", 1)[-1] if "_" in path else path, url=f"{host}/{lang}/{cfg['site']}{path}",
                title=j.get("title", ""), location=j.get("locationsText") or "", remote_hint=j.get("remoteType") or "",
                raw={"path": path, "posted_on": j.get("postedOn")},
            ))
        patch = {"learned_facets": learned} if learned is not None and learned != cfg.get("learned_facets") else None
        return Listing(drafts, complete=offset >= total, notes=notes, config_patch=patch)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        _, api = self._base(ctx)
        data = _json(ctx, f"{api}{draft.raw.get('path', '')}", cache_ttl_minutes=24 * 60, headers={"Accept": "application/json"})
        info = data.get("jobPostingInfo") or {}
        draft.title = clean_text(info.get("title")) or draft.title  # a sitemap-listed job only knows its URL's words
        draft.description = html_to_text(info.get("jobDescription")) or draft.description
        draft.posted_at = parse_dt(info.get("startDate")) or draft.posted_at
        draft.employment_type = info.get("timeType") or draft.employment_type
        if info.get("remoteType"):
            draft.remote_type = detect_remote(info["remoteType"])
        draft.details_complete = bool(draft.description)
        return draft


# ---------------------------------------------------------------- Breezy


@register
class BreezyAdapter(AtsAdapter):
    name = "breezy"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        sub = ctx.config["subdomain"]
        data = _json(ctx, f"https://{sub}.breezy.hr/json")
        drafts = []
        for j in data if isinstance(data, list) else []:
            loc = j.get("location") or {}
            country = (loc.get("country") or {}).get("name") if isinstance(loc.get("country"), dict) else loc.get("country")
            drafts.append(self.draft(
                ctx, ext=j.get("id") or j.get("friendly_id"), url=j.get("url") or "", title=j.get("name", ""),
                location=loc.get("name") or _loc(loc.get("city"), country), remote_type="remote" if loc.get("is_remote") else None,
                employment_type=(j.get("type") or {}).get("name") if isinstance(j.get("type"), dict) else j.get("type"),
                posted_at=parse_dt(j.get("published_date")),
            ))
        return Listing(drafts, complete=True)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        from selectolax.lexbor import LexborHTMLParser

        res = ctx.fetch(draft.url, cache_ttl_minutes=24 * 60)
        node = LexborHTMLParser(res.text).css_first(".description") if res.ok else None
        if node is not None:
            draft.description = html_to_text(node.html)
            draft.details_complete = bool(draft.description)
        return draft


# ---------------------------------------------------------------- Pinpoint


@register
class PinpointAdapter(AtsAdapter):
    name = "pinpoint"

    def listing(self, ctx: RunContext) -> Listing:
        sub = ctx.config["subdomain"]
        data = _json(ctx, f"https://{sub}.pinpointhq.com/postings.json")
        drafts = []
        for j in data.get("data", []):
            loc = j.get("location") or {}
            desc = html_to_text(j.get("description"))
            drafts.append(self.draft(
                ctx, ext=j["id"], url=j.get("url") or "", title=j.get("title", ""),
                location=loc.get("name") or _loc(loc.get("city"), loc.get("province")),
                remote_hint=j.get("workplace_type") or "", employment_type=j.get("employment_type"),
                description=desc or None, details_complete=bool(desc),
            ))
        return Listing(drafts, complete=True)


# ---------------------------------------------------------------- TalentLyft (verified: sitemap, widget API, job pages)

TL_API = "https://api.talentlyft.com/public/convert/job_ads"
_TL_JOB_PATH = re.compile(r"/jobs/([^/?#]+?)/?(?:[?#].*)?$")
_TL_GENDER = {"mz": "(m/ž)", "zm": "(ž/m)", "mf": "(m/f)", "fm": "(f/m)", "mw": "(m/w)", "mfd": "(m/f/d)",
              "mwd": "(m/w/d)", "mzd": "(m/ž/d)"}
_TL_WORKPLACE = {"hybrid": "hybrid", "remote": "remote", "onsite": "onsite", "on-site": "onsite"}
# Job text by theme, for a page without JSON-LD: theme 2 (e.g. King ICT), then theme 1.
_TL_DESCRIPTION = "div.JA-description__text, div.job-content div.description, div.job-content"


def tl_job_code(url: str | None) -> str | None:
    """'…/jobs/net-developer-mf-cgXp_4825183' → 'cgXp'. A TalentLyft job's code ends its URL, on custom domains and
    sub-sites (/cwn-efg/jobs/…) too, and the per-location copies of a job (…_<locationId>) share it."""
    m = _TL_JOB_PATH.search(url or "")
    if not m:
        return None
    code = re.sub(r"_\d+$", "", m.group(1)).rsplit("-", 1)[-1]
    return code if re.fullmatch(r"[A-Za-z0-9]{2,12}", code) else None


def _tl_slug_title(url: str) -> str:
    """What a job's URL says its title is ('network-engineer-mz-ckvD' → 'Network engineer (m/ž)'): the stand-in until the
    job's page is read (IT-looking titles get their page fetched in the same run)."""
    m = _TL_JOB_PATH.search(url)
    words = [w for w in re.sub(r"_\d+$", "", m.group(1)).split("-")[:-1] if w] if m else []
    gender = _TL_GENDER.get(words[-1].lower()) if words else None
    if gender:
        words = words[:-1]
    text = " ".join(words)
    return f"{text[:1].upper()}{text[1:]} {gender or ''}".strip()


def _tl_sitemap(text: str) -> list[tuple[str, str]]:
    out = []
    for block in re.findall(r"<url>(.*?)</url>", text, re.S):
        loc = re.search(r"<loc>\s*(.*?)\s*</loc>", block, re.S)
        mod = re.search(r"<lastmod>\s*(.*?)\s*</lastmod>", block, re.S)
        if loc:
            out.append((htmllib.unescape(loc.group(1)), mod.group(1) if mod else ""))
    return out


@register
class TalentLyftAdapter(AtsAdapter):
    """TalentLyft, a Croatian ATS. Its boards load the job list in the browser (an XHR that needs a header the proxy
    doesn't pass on), so this reads what is static: the board's sitemap.xml, which lists every published job (custom
    domains are aliases of <subdomain>.talentlyft.com), or, for the JS widget, the public job_ads API. Each job's page
    carries schema.org JSON-LD with the full description, read for new jobs only.

    Config: {"subdomain": "king-ict"} | {"site": "https://karijere.in2.eu"} | {"company_id": "<widget uuid>"}.
    """

    name = "talentlyft"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        c = ctx.config
        if c.get("company_id"):
            return self._api_listing(ctx, str(c["company_id"]))
        if c.get("site") or c.get("subdomain"):
            return self._sitemap_listing(ctx, str(c.get("site") or f"https://{c['subdomain']}.talentlyft.com").rstrip("/"))
        raise ParseError("talentlyft config needs subdomain, site or company_id")

    def _sitemap_listing(self, ctx: RunContext, base: str) -> Listing:
        res = ctx.fetch(f"{base}/sitemap.xml", cache_ttl_minutes=20)
        if res.status >= 400:
            raise ParseError(f"talentlyft sitemap {res.status}: {base}")
        if "<urlset" not in res.text:
            raise ParseError(f"talentlyft sitemap.xml is not a sitemap (board moved or blocked?): {base}")
        drafts: dict[str, PostingDraft] = {}
        for loc, lastmod in _tl_sitemap(res.text):
            code = tl_job_code(loc)
            if not code or code in drafts:  # the root, sub-site landing pages, blog posts; or a job listed twice
                continue
            title = _tl_slug_title(loc)
            if code in ctx.known_ids:
                # Stored with the title, place and text from its own page: the sitemap only says it is still listed.
                drafts[code] = PostingDraft(external_id=code, url=loc, title=title or code, stub=True)
                continue
            draft = self.draft(ctx, ext=code, url=loc, title=title or code, raw={"lastmod": lastmod} if lastmod else {})
            if not title:  # a title with no Latin letters leaves an empty slug: read the page for it now
                try:
                    draft = self.detail(ctx, draft)
                except (BudgetExceeded, FetchError, ParseError) as e:
                    ctx.note(f"talentlyft {code}: {e}")
            drafts[code] = draft
        return Listing(list(drafts.values()), complete=True)

    def _api_listing(self, ctx: RunContext, company_id: str) -> Listing:
        query: dict[str, Any] = {"companyId": company_id, "status": "Published", "perPage": 200}
        if ctx.config.get("language"):
            query["languageCode"] = ctx.config["language"]
        rows: list[dict] = []
        total = 0
        for page in range(1, 11):
            data = _json(ctx, f"{TL_API}?{urlencode({**query, 'page': page})}")
            if not isinstance(data, dict):
                raise ParseError("talentlyft job_ads returned no object")
            batch = [j for j in data.get("Results") or [] if isinstance(j, dict)]
            rows += batch
            total = int(data.get("Count") or 0)
            if not batch or len(rows) >= total:
                break
        # A job open in several cities comes once per city (same code, URL suffix _<locationId>): one posting.
        jobs: dict[str, list[dict]] = {}
        for j in rows:
            code = tl_job_code(j.get("AbsoluteUrl")) or str(j.get("Id") or "")
            if code:
                jobs.setdefault(code, []).append(j)
        drafts = []
        for code, copies in jobs.items():
            j, places = copies[0], [c.get("Location") or {} for c in copies]
            location = " / ".join(dict.fromkeys(_loc(p.get("City"), p.get("Country")) for p in places if p.get("City") or p.get("Country")))
            workplace = {_TL_WORKPLACE.get(str(p.get("WorkLocationType") or "").lower()) for p in places} - {None}
            dept = (j.get("Department") or {}).get("Name")
            drafts.append(self.draft(
                ctx, ext=code, url=re.sub(r"_\d+$", "", j.get("AbsoluteUrl") or ""), title=j.get("Title") or "",
                location=location, remote_type=workplace.pop() if len(workplace) == 1 else None,
                tags=[dept] if dept and dept.lower() not in ("other", "ostalo") else [],
                raw={"lastmod": j["LastModified"]} if j.get("LastModified") else {},
            ))
        return Listing(drafts, complete=len(rows) >= total)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        res = ctx.fetch(draft.url, cache_ttl_minutes=24 * 60)
        if res.status >= 400:
            raise ParseError(f"talentlyft job page {res.status}: {draft.url}")
        found = job_postings(res.text)  # TalentLyft writes "context" for "@context"; the @type is what counts
        if found:
            jp = draft_from_jobposting(found[0], draft.url, draft.company_name)
            draft.title = jp.title or draft.title  # the real title, not the one spelled out by the URL
            draft.description = jp.description or draft.description
            draft.posted_at = jp.posted_at or draft.posted_at
            draft.expires_at = jp.expires_at or draft.expires_at
            draft.employment_type = jp.employment_type or draft.employment_type
            draft.company_name = draft.company_name or jp.company_name
            if jp.location and not draft.location:
                draft.location, draft.city, draft.country = jp.location, jp.city, jp.country
            if draft.remote_type in (None, "unknown"):
                draft.remote_type = jp.remote_type
        if not draft.description:
            from jobradar.careers.executor import detail_text

            draft.description = detail_text(res.text, _TL_DESCRIPTION)
        draft.posted_at = draft.posted_at or parse_dt(str(draft.raw.get("lastmod") or ""))
        draft.details_complete = bool(draft.description)
        return draft


ATS_ADAPTERS = ("greenhouse", "lever", "workable", "bamboohr", "teamtailor", "recruitee", "smartrecruiters", "personio",
                "ashby", "workday", "breezy", "pinpoint", "talentlyft")


def ats_feed_url(ats: str, cfg: dict) -> str:
    """Human-facing description of where a source reads from (for the UI / agent memory)."""
    if ats == "talentlyft" and cfg.get("company_id"):
        return f"{TL_API}?companyId={cfg['company_id']}"
    return {
        "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{token}/jobs",
        "lever": "https://api.lever.co/v0/postings/{site}",
        "workable": "https://apply.workable.com/api/v1/widget/accounts/{subdomain}",
        "bamboohr": "https://{subdomain}.bamboohr.com/careers/list",
        "teamtailor": "{site}/jobs.rss",
        "recruitee": "https://{subdomain}.recruitee.com/api/offers/",
        "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{company}/postings",
        "personio": "https://{subdomain}.jobs.personio.de/xml",
        "ashby": "https://api.ashbyhq.com/posting-api/job-board/{name}",
        "workday": "https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs",
        "breezy": "https://{subdomain}.breezy.hr/json",
        "pinpoint": "https://{subdomain}.pinpointhq.com/postings.json",
        "talentlyft": (cfg.get("site") or "https://{subdomain}.talentlyft.com").rstrip("/") + "/sitemap.xml",
    }.get(ats, "?").format_map({**{k: "?" for k in ("token", "site", "subdomain", "company", "name", "tenant", "wd")}, **cfg})


def query_string(d: dict) -> str:
    return urlencode(d)
