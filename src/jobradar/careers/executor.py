"""Execute a learned careers-page recipe (declarative JSON written by the recipe agent).

Recipe types, in order of preference:
  ats       {"type":"ats","ats":"greenhouse","config":{"token":"acme"}}         — delegate to an ATS adapter
  json_api  {"type":"json_api","url":…,"method":"GET","body":…,"headers":…,"items_path":"data.jobs",
             "fields":{"id":"id","title":"title","url":"https://x.hr/jobs/{slug}","location":"city.name",
                       "description":"body","posted_at":"createdAt"},
             "pagination":{"param":"page","start":1,"max_pages":5,"total_pages_path":"meta.pages"}}
             — an offset API steps by its page size and stops at its total:
             "pagination":{"param":"from","start":0,"step":50,"max_pages":5,"total_items_path":"data.total"}
             — a field built from several parts leaves out the empty ones (a list of strings is one bullet a line):
             "description":{"join":["intro","Requirements:\\n{reqs}"]}, "location":{"join":["city","{type}"],"sep":", "}
  jsonld    {"type":"jsonld","list_url":…,"link_pattern":"/karijere/[a-z0-9-]+","render":false,"max_links":60}
  html_css  {"type":"html_css","list_url":…,"render":false,"item_selector":".job-card",
             "fields":{"title":{"sel":"h3"},"url":{"sel":"a","attr":"href"},"location":{"sel":".loc"}},
             "pagination":{"param":"page","start":1,"max_pages":3} | {"next_selector":"a.next","max_pages":3},
             "detail":{"description_selector":".job-body","render":false}}
             — optional card fields: id, description, posted_at, employment_type, department
             — a "load more" endpoint is POSTed a form with the page number in it; "html_path" takes the HTML out of
             a JSON answer: "list_url":".../wp-admin/admin-ajax.php","method":"POST","body":"action=load_jobs",
             "html_path":"posts","base_url":"https://x.hr/","pagination":{"param":"page","in":"body","start":1}
  llm_extract {"type":"llm_extract","url":…,"render":false,"main_selector":"main"}
             — Claude (Haiku) reads the page, but only when its text changed since the last run.
Any type but ats: "country":"Croatia" when the list is the site's own filter for one country (?location=croatia),
so a multi-country card ("Bulgaria, Colombia, Croatia, P...") still counts as Croatian.
Any type: "keep_country":"Croatia" keeps only that country's jobs from a worldwide list that can't be filtered (an
ATS board, an API without a country parameter); the rest are left out, as if not listed.
Any type: "assume_croatia":false on a foreign company's page (a Serbian or Polish site of a company registered here):
a job that names no place is not taken for a Croatian one. With "keep_country":"Croatia" and "allow_empty":true, only
jobs the page places in Croatia are kept.

No LLM-generated code is ever executed: recipes are data, interpreted here.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

from rapidfuzz import fuzz
from selectolax.lexbor import LexborHTMLParser

from jobradar.careers.jsonld import draft_from_jobposting, job_postings
from jobradar.geo import detect_city, detect_country, detect_remote
from jobradar.pipeline.dedup import canon_title
from jobradar.sources.base import Listing, PostingDraft, RunContext, SourceAdapter, get_adapter, register
from jobradar.sources.boards import ParseError
from jobradar.util import (canonical_url, clean_text, html_to_text, join_url, norm_title, parse_dt, sha, slug_like,
                           strip_accents)


class RecipeError(ParseError):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status  # the HTTP status, when a page answered with an error


GONE = (404, 410)  # a list page past the last one that answers this ends the list: it isn't a failure


# ------------------------------------------------------------------ helpers


def dig(obj: Any, path: str | None) -> Any:
    """'data.jobs.0.title' → value (None if missing). Empty path → obj."""
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


_PLACEHOLDER = re.compile(r"\{([a-zA-Z0-9_.]+)\}")


def _as_text(v: Any) -> str:
    """A field's value as text: a list of strings becomes one bullet a line."""
    if isinstance(v, list):
        return "\n".join(f"• {x}" for x in v if isinstance(x, (str, int, float)) and str(x).strip())
    return str(v) if v else ""


def _template(spec: str, item: dict) -> str:
    """'https://x.hr/jobs/{slug}' with item fields (dotted paths allowed in braces)."""
    return _PLACEHOLDER.sub(lambda m: _as_text(dig(item, m.group(1))), spec)


def _field(item: dict, spec: Any) -> Any:
    if spec is None:
        return None
    if isinstance(spec, str) and "{" in spec:
        return _template(spec, item)
    if isinstance(spec, str):
        return dig(item, spec)
    if isinstance(spec, list):  # first non-empty of several paths
        for s in spec:
            v = _field(item, s)
            if v not in (None, "", []):
                return v
    if isinstance(spec, dict) and isinstance(spec.get("join"), list):  # the non-empty parts, joined
        parts = []
        for p in spec["join"]:
            if isinstance(p, str) and "{" in p and not any(dig(item, k) for k in _PLACEHOLDER.findall(p)):
                continue  # a labelled part whose fields are all empty: no label without its text
            if v := _as_text(_field(item, p)).strip():
                parts.append(v)
        return str(spec.get("sep", "\n\n")).join(parts) or None
    return None


def _location(v: Any) -> str:
    """A location field as text: a list of places (Eightfold's ["Zagreb, HR", "Warsaw, PL"]) one after another."""
    if isinstance(v, list):
        return "; ".join(str(x).strip() for x in v if isinstance(x, (str, int, float)) and str(x).strip())
    return str(v or "")


def _when(v: Any) -> datetime | None:
    """A date field: ISO or a written date, or a Unix timestamp in seconds or milliseconds (Eightfold's postedTs)."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        try:
            return datetime.fromtimestamp(v / 1000 if v > 1e11 else v, timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    return parse_dt(str(v or ""))


def _with_param(url: str, key: str, value: Any) -> str:
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != key] + [(key, str(value))]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


def _fetch(ctx: RunContext, url: str, *, render: bool, **kw) -> str:
    res = ctx.fetch(url, render=render, cache_ttl_minutes=kw.pop("cache_ttl_minutes", 30),
                    wait_for_ms=2500 if render else None, **kw)
    if res.status >= 400:
        raise RecipeError(f"{url} returned {res.status}", status=res.status)
    return res.text


def _select(node, spec: dict | str | None, base_url: str) -> str | None:
    if spec is None:
        return None
    if isinstance(spec, str):
        spec = {"sel": spec}
    sel, attr = spec.get("sel"), spec.get("attr")
    target = node if sel in (None, "", ".", ":scope") else node.css_first(sel)
    if target is None:
        return None
    if attr:
        val = target.attributes.get(attr)
        if val and attr in ("href", "src", "data-href", "data-url"):
            val = join_url(base_url, val)  # None for a typo like "http://x.hr]": that card has no link
    else:
        val = clean_text(target.text(separator=" "))
    if val and spec.get("regex"):
        m = re.search(spec["regex"], val)
        val = (m.group(1) if m and m.groups() else (m.group(0) if m else None))
    return val or None


def _mk_draft(ctx: RunContext, *, ext: str | None, url: str, title: str, location: str | None = None,
              **kw: Any) -> PostingDraft:
    loc = (location or "").strip()
    assumed = not loc and ctx.config.get("assume_croatia", True)
    return PostingDraft(
        external_id=str(ext) if ext else (canonical_url(url) if url else sha(title.lower(), 20)),
        url=url,
        title=clean_text(title),
        company_name=ctx.config.get("company_name"),
        location=loc or None,
        city=detect_city(loc),
        country=detect_country(loc) or ("Croatia" if assumed else None),
        country_assumed=bool(assumed),
        remote_type=detect_remote(title, loc),
        **kw,
    )


# ------------------------------------------------------------------ recipe types


def run_json_api(ctx: RunContext, r: dict) -> Listing:
    fields = r.get("fields") or {}
    pag = r.get("pagination") or {}
    max_pages = int(pag.get("max_pages", 1)) if pag else 1
    page = int(pag.get("start", 1)) if pag else None
    step = int(pag.get("step", 1)) if pag else 1  # an offset parameter moves by the page size
    drafts: list[PostingDraft] = []
    seen: set[tuple[str, str]] = set()
    complete = True
    for i in range(max_pages):
        url = r["url"] if page is None else _with_param(r["url"], pag.get("param", "page"), page + i * step)
        res = ctx.fetch(url, method=r.get("method", "GET"), body=r.get("body"), headers=r.get("headers"),
                        cache_ttl_minutes=30)
        if res.status in GONE and i > 0:
            break  # past its last page the API answers "not found": the list ended on the page before
        if res.status >= 400:
            raise RecipeError(f"json_api {url} returned {res.status}", status=res.status)
        try:
            data = json.loads(res.text)
        except json.JSONDecodeError as e:
            raise RecipeError(f"json_api {url} did not return JSON") from e
        items = dig(data, r.get("items_path")) or []
        if not isinstance(items, list):
            raise RecipeError(f"items_path {r.get('items_path')!r} is not a list")
        before = len(drafts)
        for it in items:
            if not isinstance(it, dict):
                continue
            title = _field(it, fields.get("title"))
            if not title:
                continue
            url_v = _field(it, fields.get("url")) or ""
            url_v = (join_url(r.get("base_url") or r["url"], str(url_v)) or "") if url_v else ""
            desc = _field(it, fields.get("description"))
            dept = _field(it, fields.get("department"))
            d = _mk_draft(
                ctx, ext=_field(it, fields.get("id")), url=url_v, title=str(title),
                location=_location(_field(it, fields.get("location"))),
                description=html_to_text(str(desc)) if desc else None, details_complete=bool(desc),
                posted_at=_when(_field(it, fields.get("posted_at"))),
                expires_at=_when(_field(it, fields.get("valid_through") or fields.get("expires_at"))),
                employment_type=str(_field(it, fields.get("employment_type")) or "") or None,
                tags=[str(dept)] if dept and not isinstance(dept, (dict, list)) else [],
            )
            if (key := (d.external_id, norm_title(d.title))) not in seen:  # one id, two titles: settle_ids
                seen.add(key)
                drafts.append(d)
        total_pages = dig(data, pag["total_pages_path"]) if pag and pag.get("total_pages_path") else None
        total_items = dig(data, pag["total_items_path"]) if pag and pag.get("total_items_path") else None
        if (not pag or not items or (total_pages is not None and i + 1 >= int(total_pages))
                or (total_items is not None and page is not None and page + (i + 1) * step >= int(total_items))):
            break
        if i > 0 and len(drafts) == before:
            break  # only jobs already read: past its last page the API repeats one (the listing is complete)
        if i == max_pages - 1:
            complete = False
    return Listing(drafts, complete=complete)


def run_jsonld(ctx: RunContext, r: dict) -> Listing:
    render = bool(r.get("render"))
    html = _fetch(ctx, r["list_url"], render=render)
    on_page = job_postings(html)
    if on_page:  # the list page itself carries JobPosting objects
        return Listing([draft_from_jobposting(o, r["list_url"], ctx.config.get("company_name")) for o in on_page], complete=True)
    pattern = re.compile(r["link_pattern"]) if r.get("link_pattern") else None
    tree = LexborHTMLParser(html)
    links: dict[str, str] = {}
    for a in tree.css("a[href]"):
        href = join_url(r["list_url"], a.attributes.get("href") or "")
        if href is None or (pattern and not pattern.search(href)):
            continue
        links.setdefault(canonical_url(href), clean_text(a.text(separator=" ")))
    drafts: list[PostingDraft] = []
    max_links = int(r.get("max_links", 60))
    for url, text in list(links.items())[:max_links]:
        if url in ctx.known_ids:  # already stored: keep it "seen" without paying for the page again
            stub = _mk_draft(ctx, ext=url, url=url, title=text or url)
            stub.stub = True  # the link text ("Saznaj više") must not replace the title read from the page
            drafts.append(stub)
            continue
        page = _fetch(ctx, url, render=bool(r.get("detail_render", render)), cache_ttl_minutes=24 * 60)
        objs = job_postings(page)
        if objs:
            d = draft_from_jobposting(objs[0], url, ctx.config.get("company_name"))
            d.external_id = url
            drafts.append(d)
        elif text:
            drafts.append(_mk_draft(ctx, ext=url, url=url, title=text))
    return Listing(drafts, complete=len(links) <= max_links)


def _list_html(ctx: RunContext, r: dict, url: str, page: int | None) -> str:
    """One list page's HTML. A "load more" endpoint (e.g. WordPress admin-ajax) is POSTed a form, its page number in
    the form, and with html_path its JSON answer holds the HTML: one string or a list of cards."""
    if str(r.get("method") or "GET").upper() == "POST":
        body = str(r.get("body") or "")
        if page is not None:
            key = (r.get("pagination") or {}).get("param", "page")
            body = urlencode([(k, v) for k, v in parse_qsl(body, keep_blank_values=True) if k != key] + [(key, page)])
        headers = {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8", **(r.get("headers") or {})}
        res = ctx.fetch(url, method="POST", body=body, headers=headers, cache_ttl_minutes=30)
        if res.status >= 400:
            raise RecipeError(f"{url} returned {res.status}", status=res.status)
        text = res.text
    else:
        text = _fetch(ctx, url, render=bool(r.get("render")))
    if not r.get("html_path"):
        return text
    try:
        v = dig(json.loads(text), r["html_path"])
    except json.JSONDecodeError as e:
        raise RecipeError(f"{url} did not return JSON") from e
    return "\n".join(x for x in v if isinstance(x, str)) if isinstance(v, list) else str(v or "")


def run_html_css(ctx: RunContext, r: dict) -> Listing:
    pag = r.get("pagination") or {}
    max_pages = int(pag.get("max_pages", 1)) if pag else 1
    in_body = bool(pag) and pag.get("in") == "body"  # a POSTed "load more": same URL, the page number in the form
    url: str | None = r["list_url"]
    drafts: dict[tuple[str, str], PostingDraft] = {}  # by id and title: one link for several jobs (settle_ids)
    complete = True
    for i in range(max_pages):
        if url is None:
            break
        try:
            html = _list_html(ctx, r, url, int(pag.get("start", 1)) + i if in_body else None)
        except RecipeError as e:
            if e.status in GONE and i > 0:
                break  # past its last page the site answers "not found": the list ended on the page before
            raise
        base = r.get("base_url") or url  # relative job links: against the site, not a POST endpoint
        tree = LexborHTMLParser(html)
        items = tree.css(r["item_selector"])
        if not items and i == 0:
            if r.get("allow_empty"):
                # The agent checked that this company's page can list no job: an empty page closes its old ads.
                # Until 2026-12-25 this raised even so, and the agent's documented fix failed its own test.
                return Listing([], complete=True, notes=[f"item_selector {r['item_selector']!r} matched nothing"])
            raise RecipeError(f"item_selector {r['item_selector']!r} matched nothing on {url}")
        fields = r.get("fields") or {}
        before = len(drafts)
        for node in items:
            title = _select(node, fields.get("title") or {"sel": "."}, base)
            link = _select(node, fields.get("url") or {"sel": "a", "attr": "href"}, base) or ""
            if not title or title.lower() in ("read more", "saznaj više", "apply", "prijavi se", "više"):
                continue
            ext = _select(node, fields.get("id"), base) if fields.get("id") else None
            extra = {k: _select(node, fields.get(k), base) if fields.get(k) else None
                     for k in ("description", "posted_at", "employment_type", "department")}
            desc = extra["description"]
            d = _mk_draft(ctx, ext=ext or (canonical_url(link) if link else None), url=link or url, title=title,
                          location=_select(node, fields.get("location"), base), description=desc,
                          details_complete=len(desc or "") >= CARD_DESCRIPTION_CHARS,
                          posted_at=parse_dt(extra["posted_at"]), employment_type=extra["employment_type"],
                          tags=[extra["department"]] if extra["department"] else [])
            drafts.setdefault((d.external_id, norm_title(d.title)), d)
        if not pag or not items:
            break
        if i > 0 and len(drafts) == before:
            # Only jobs already read: past their last page sites serve it again (Asseco's peopleforce board, Euris), so
            # the listing is complete. Paging on to max_pages used to leave it "incomplete" and its jobs never closed.
            break
        if pag.get("next_selector"):
            nxt = tree.css_first(pag["next_selector"])
            href = nxt.attributes.get("href") if nxt is not None else None
            url = join_url(url, href) if href else None
            if href and url is None:
                complete = False  # a next page we can't read: what it lists isn't missing
                break
        elif not in_body:
            url = _with_param(r["list_url"], pag.get("param", "page"), int(pag.get("start", 1)) + i + 1)
        if i == max_pages - 1 and url:
            complete = False
    return Listing(list(drafts.values()), complete=complete)


def html_css_detail(ctx: RunContext, r: dict, draft: PostingDraft) -> PostingDraft:
    det = r.get("detail") or {}
    if not draft.url:
        return draft
    html = _fetch(ctx, draft.url, render=bool(det.get("render")), cache_ttl_minutes=24 * 60)
    objs = job_postings(html)
    found = stub = None
    d = draft_from_jobposting(objs[0], draft.url, draft.company_name) if objs else None
    if d is not None:  # detail pages often carry JSON-LD even when the list doesn't
        # ...but its description can be a stub ("What it's like to work at Intellias"): then the page's text is better
        found = d.description if len(d.description or "") >= DETAIL_MIN_CHARS else None
        stub = d.description
        draft.posted_at, draft.expires_at = d.posted_at or draft.posted_at, d.expires_at or draft.expires_at
        if d.location and not draft.location:
            # The list gave no place, so the job was taken to be Croatian: the page says where it is. Until 2026-12-22
            # only the location was copied, and EPAM's "Remote in Ukraine" and "USA" jobs stayed in Croatia.
            draft.location, draft.city = d.location, d.city or draft.city
            if not r.get("country"):  # the site's own one-country list names the country (see execute_recipe)
                draft.country = d.country or draft.country
            if draft.remote_type in (None, "unknown"):
                draft.remote_type = d.remote_type
    if slug_like(draft.title):  # the list only gave a URL slug ("java-developer-mz"): use the page's own title
        h1 = LexborHTMLParser(html).css_first("h1")
        heading = clean_text(h1.text(separator=" ")) if h1 is not None else ""
        draft.title = (d.title if d is not None and d.title else None) or (heading if 3 < len(heading) < 140 else draft.title)
    found = found or detail_text(html, det.get("description_selector")) or stub
    draft.description = found or draft.description
    draft.details_complete = bool(found)
    return draft


CARD_DESCRIPTION_CHARS = 300  # a description on the list card at least this long saves the detail-page fetch
DETAIL_MIN_CHARS = 200  # less than this from a job page is a heading or a stub, not its description
_DETAIL_FALLBACKS = ("main", "article", "[role=main]", "#content", ".content", "body")


def detail_text(html: str, selector: str | None = None) -> str | None:
    """A job page's description: the recipe's selector, else the page's main content without navigation, header,
    footer and forms. Pages that are empty without JavaScript give None."""
    tree = LexborHTMLParser(html)
    chosen = ""
    if selector:  # the recipe's own choice, when it holds a real amount of text
        node = tree.css_first(selector)
        chosen = html_to_text(node.html) if node is not None else ""
        if len(chosen) >= DETAIL_MIN_CHARS:
            return chosen[:20000]
        # A selector that now catches only a heading ("What it's like to work at Intellias", Vertiv's ".") is no
        # description: read the page's main content instead, and keep the selector's text only if that finds nothing.
    for bad in tree.css("script, style, noscript, svg, nav, header, footer, form, iframe"):
        bad.decompose()
    for sel in _DETAIL_FALLBACKS:  # a guess: only a real amount of text counts
        node = tree.css_first(sel)
        text = html_to_text(node.html) if node is not None else ""
        if len(text) >= DETAIL_MIN_CHARS:
            return text[:20000]
    return chosen[:20000] or None


EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "jobs": {"type": "array", "items": {"type": "object", "properties": {
            "title": {"type": "string"}, "url": {"type": ["string", "null"]}, "location": {"type": ["string", "null"]},
            "description": {"type": ["string", "null"]},
        }, "required": ["title", "url", "location", "description"], "additionalProperties": False}},
        "no_openings_statement": {"type": "boolean"},
    },
    "required": ["jobs", "no_openings_statement"],
    "additionalProperties": False,
}


def page_text(html: str, main_selector: str | None = None) -> tuple[str, list[tuple[str, str]]]:
    tree = LexborHTMLParser(html)
    for bad in tree.css("script, style, noscript, svg, header nav, footer"):
        bad.decompose()
    root = tree.css_first(main_selector) if main_selector else None
    root = root or tree.body or tree.root
    links = [(clean_text(a.text(separator=" ")), a.attributes.get("href") or "") for a in root.css("a[href]")]
    return html_to_text(root.html), links


# How much of a careers page Haiku reads. Until 2026-12-25 it was 12,000 characters, yet the listing counted as
# complete: 12 of the 303 pages read this way were longer (up to 54,000), so a job past the cut could go unseen, or
# be closed while still listed. A page longer than this is read as far as this and closes nothing.
PAGE_TEXT_CHARS = 60_000
PAGE_LINK_CHARS = 15_000


def run_llm_extract(ctx: RunContext, r: dict) -> Listing:
    from jobradar.agent.runner import run_claude
    from jobradar.settings import config

    html = _fetch(ctx, r["url"], render=bool(r.get("render")))
    text, links = page_text(html, r.get("main_selector"))
    # Hash only the text: rotating banners/scripts must not trigger a paid re-read.
    norm = re.sub(r"\d{1,2}[./]\d{1,2}[./]\d{2,4}|\s+", " ", text).strip()
    h = sha(norm, 32)
    if h == ctx.config.get("content_hash"):
        return Listing([], complete=False, unchanged=True, content_hash=h)
    link_lines = "\n".join(f"- {t} → {u}" for t, u in links
                           if t and u and not u.startswith(("mailto:", "tel:", "#")))[:PAGE_LINK_CHARS]
    cut = len(text) > PAGE_TEXT_CHARS
    cfg = config().claude
    res = run_claude(
        f"Careers page: {r['url']}\n\nPage text:\n{text[:PAGE_TEXT_CHARS]}\n\nLinks on the page:\n{link_lines}",
        kind="extract", model=cfg.triage_model, effort="low", max_turns=3, schema=EXTRACT_SCHEMA,
        system="List the currently open job positions on this careers page. Copy each title exactly as the page "
               "writes it: don't add the company, location or department, don't translate or shorten it. url: the "
               "link to the job's own page (absolute), or null when it has none (a contact or apply link shared by "
               "several jobs is not the job's page). description: for a job with no page of its own, its whole text "
               "as written here (duties, requirements, offer); null for a job with its own page. location: where the "
               "job is, as the page gives it: next to the job, in its text (\"Location: Amersfoort\"), or as the "
               "heading of the section or form it's listed under (a page with \"United States\", \"Croatia\" "
               "and \"India\" sections, each listing its own positions); null only when the page names none for "
               "it. Ignore generic "
               "links (blog, about, 'open application' only if it isn't a real role). If the page clearly says "
               "there are no openings, return an empty list and no_openings_statement=true.",
    )
    jobs = (res.data or {}).get("jobs", [])
    if not jobs and not (res.data or {}).get("no_openings_statement"):
        # Nothing found and the page doesn't say "no openings": likely JS-rendered. Try a real browser once, then hand
        # the page to the recipe agent (the failure degrades the source, which queues a learning session).
        if r.get("escalate", True) and not r.get("render"):
            out = run_llm_extract(ctx, {**r, "render": True, "escalate": False})
            out.recipe_patch = {"render": True}  # remember: this page needs a real browser
            return out
        raise RecipeError("llm_extract found no jobs and no 'no openings' statement — needs a learned recipe")
    found = [(j, (join_url(r["url"], j["url"]) if j.get("url") else None) or r["url"]) for j in jobs if j.get("title")]
    page = canonical_url(r["url"])
    titles_at: dict[str, set[str]] = {}
    for j, u in found:
        titles_at.setdefault(canonical_url(u), set()).add(norm_title(j["title"]))
    drafts = []
    for j, url in found:
        # A job has a page of its own when its link isn't this page (".../careers/" for ".../careers" counts as this
        # page: until 2026-12-21 the raw strings were compared and Neos's 8 jobs were one) and no other job shares it.
        own = canonical_url(url) != page and len(titles_at[canonical_url(url)]) == 1
        desc = None if own else (str(j.get("description") or "").strip()[:20000] or None)
        d = _mk_draft(ctx, ext=None, url=url if own else r["url"], title=j["title"], location=j.get("location"),
                      description=desc, details_complete=len(desc or "") >= CARD_DESCRIPTION_CHARS)
        if not own:  # the title identifies the posting on this page
            d.external_id = sha(d.title.lower(), 20)
        drafts.append(d)
    notes = [f"page text cut at {PAGE_TEXT_CHARS:,} of {len(text):,} characters: nothing closed"] if cut else []
    return Listing(drafts, complete=not cut, content_hash=h, notes=notes)


def _title_kinship(a: str, b: str) -> int:
    """How surely two wordings of a title read from one careers page name one job: 3 the same title, 2 spelled almost
    alike, 1 one is the other with something appended after a separator ("Lakirer" / "Lakirer - KONČAR - Helb"),
    0 not one job."""
    x, y = canon_title(a), canon_title(b)
    if not x or not y:
        return 0
    if x == y:
        return 3
    if fuzz.token_sort_ratio(x, y) >= 92:
        return 2
    short, long_ = sorted((re.sub(r"\s+", " ", strip_accents(t).lower()).strip() for t in (a, b)), key=len)
    rest = long_[len(short):].lstrip() if len(short) >= 3 and long_.startswith(short) else ""
    return 1 if rest and rest[0] in "-–—|(,/:" else 0


def settle_ids(drafts: list[PostingDraft], ctx: RunContext, *, adopt: bool) -> list[PostingDraft]:
    """One external id per job, kept from run to run.

    Jobs sharing an id under different titles are different jobs: Acronis's JSON-LD gave all 45 the identifier "~",
    Unikie's cards all link to one jobs page, and each was stored as one posting (the rest never tracked). The posting
    already stored under the id keeps it; the others get one from their title.

    With adopt (a page read by a model, whose wording can change between reads: Končar's titles gained
    " - KONČAR - Helb" on 2026-12-18, and 18 jobs looked new while 15 looked closed), a job under an id never seen
    takes the id of an open posting of the same title, when one and only one such posting isn't listed this run."""
    titles: dict[str, set[str]] = {}
    for d in drafts:
        titles.setdefault(d.external_id, set()).add(norm_title(d.title))
    out: list[PostingDraft] = []
    ids: set[str] = set()
    for d in drafts:
        ext = d.external_id
        if len(titles[ext]) > 1 and norm_title(ctx.open_titles.get(ext)) != norm_title(d.title):
            d.external_id = sha(f"{ext}|{norm_title(d.title)}", 20)
        if d.external_id not in ids:  # the same job twice (a list repeating a card)
            ids.add(d.external_id)
            out.append(d)
    if adopt and ctx.open_titles:
        free = {i: t for i, t in ctx.open_titles.items() if i not in ids}
        # (A wording that once named a posting since closed still takes the open one: the job never closed.)
        waiting = [d for d in out if d.external_id not in ctx.open_titles]
        for level in (3, 2, 1):  # the surest matches claim their posting first
            for d in list(waiting):
                hits = [i for i, t in free.items() if _title_kinship(d.title, t) == level]
                if len(hits) == 1:
                    d.external_id = hits[0]
                    del free[hits[0]]
                    waiting.remove(d)
    return out


def execute_recipe(ctx: RunContext, recipe: dict) -> Listing:
    kind = recipe.get("type")
    if kind == "ats":
        sub = RunContext(router=ctx.router, source_key=ctx.source_key, source_id=ctx.source_id,
                         config={**recipe.get("config", {}), "company_name": ctx.config.get("company_name")},
                         known_ids=ctx.known_ids, priority=ctx.priority)
        out = get_adapter(recipe["ats"]).listing(sub)
        ctx.requests += sub.requests
    else:
        runners = {"json_api": run_json_api, "jsonld": run_jsonld, "html_css": run_html_css,
                   "llm_extract": run_llm_extract}
        if kind not in runners:
            raise RecipeError(f"unknown recipe type {kind!r}")
        out = runners[kind](ctx, recipe)
        if recipe.get("country"):  # the site's own one-country filter: a multi-country card may not name that country
            for d in out.drafts:
                d.country, d.country_assumed = str(recipe["country"]), False
    if recipe.get("assume_croatia") is False:  # a foreign company's page: a job that names no place isn't Croatian
        for d in out.drafts:
            if d.country_assumed:
                d.country, d.country_assumed = None, False
    if keep := str(recipe.get("keep_country") or ""):  # a worldwide list with no country filter of its own
        # A job with no location stays (a remote job may name none), unless its title names another country:
        # Shiji's "Business Development Representative (Indonesia)" was kept as a Croatian job until 2026-12-26.
        out.drafts = [d for d in out.drafts if (d.country == keep or keep.lower() in (d.location or "").lower())
                      and detect_country(d.title) in (None, keep, "EU", "Worldwide")]
        for d in out.drafts:  # "Bulgaria, Croatia, Poland" may have been read as Bulgaria
            d.country = keep
    if kind != "ats":  # an ATS gives each job its own id
        out.drafts = settle_ids(out.drafts, ctx, adopt=kind == "llm_extract")
    return out


@register
class CareersAdapter(SourceAdapter):
    """A company's own careers page, scraped with the recipe stored on the source (learned by the agent)."""

    name = "careers"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        recipe = ctx.config.get("recipe")
        if not recipe:
            raise RecipeError("no recipe learned yet")
        return execute_recipe(ctx, recipe)

    def needs_detail(self, draft: PostingDraft) -> bool:
        return not draft.details_complete

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        recipe = ctx.config.get("recipe") or {}
        if recipe.get("type") == "ats":
            sub = RunContext(router=ctx.router, source_key=ctx.source_key, source_id=ctx.source_id,
                             config=recipe.get("config", {}), priority=ctx.priority)
            adapter = get_adapter(recipe["ats"])
            try:
                return adapter.detail(sub, draft) if adapter.has_details else draft
            finally:
                ctx.requests += sub.requests
        if not draft.url or draft.url in (recipe.get("url"), recipe.get("list_url")):
            return draft  # listed only on the careers page itself: no page of its own to read
        return html_css_detail(ctx, {"detail": recipe.get("detail") or {}, "country": recipe.get("country")}, draft)
