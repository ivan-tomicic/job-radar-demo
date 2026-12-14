"""Execute a learned careers-page recipe (declarative JSON written by the recipe agent).

Recipe types, in order of preference:
  ats       {"type":"ats","ats":"greenhouse","config":{"token":"acme"}}         — delegate to an ATS adapter
  json_api  {"type":"json_api","url":…,"method":"GET","body":…,"headers":…,"items_path":"data.jobs",
             "fields":{"id":"id","title":"title","url":"https://x.hr/jobs/{slug}","location":"city.name",
                       "description":"body","posted_at":"createdAt"},
             "pagination":{"param":"page","start":1,"max_pages":5,"total_pages_path":"meta.pages"}}
  jsonld    {"type":"jsonld","list_url":…,"link_pattern":"/karijere/[a-z0-9-]+","render":false,"max_links":60}
  html_css  {"type":"html_css","list_url":…,"render":false,"item_selector":".job-card",
             "fields":{"title":{"sel":"h3"},"url":{"sel":"a","attr":"href"},"location":{"sel":".loc"}},
             "pagination":{"param":"page","start":1,"max_pages":3} | {"next_selector":"a.next","max_pages":3},
             "detail":{"description_selector":".job-body","render":false}}
             — optional card fields: id, description, posted_at, employment_type, department
  llm_extract {"type":"llm_extract","url":…,"render":false,"main_selector":"main"}
             — Claude (Haiku) reads the page, but only when its text changed since the last run.

No LLM-generated code is ever executed: recipes are data, interpreted here.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit, parse_qsl

from selectolax.lexbor import LexborHTMLParser

from jobradar.careers.jsonld import draft_from_jobposting, job_postings
from jobradar.geo import detect_city, detect_country, detect_remote
from jobradar.sources.base import Listing, PostingDraft, RunContext, SourceAdapter, get_adapter, register
from jobradar.sources.boards import ParseError
from jobradar.util import canonical_url, clean_text, html_to_text, parse_dt, sha, slug_like


class RecipeError(ParseError):
    pass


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


def _template(spec: str, item: dict) -> str:
    """'https://x.hr/jobs/{slug}' with item fields (dotted paths allowed in braces)."""
    return re.sub(r"\{([a-zA-Z0-9_.]+)\}", lambda m: str(dig(item, m.group(1)) or ""), spec)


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
    return None


def _with_param(url: str, key: str, value: Any) -> str:
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != key] + [(key, str(value))]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


def _fetch(ctx: RunContext, url: str, *, render: bool, **kw) -> str:
    res = ctx.fetch(url, render=render, cache_ttl_minutes=kw.pop("cache_ttl_minutes", 30),
                    wait_for_ms=2500 if render else None, **kw)
    if res.status >= 400:
        raise RecipeError(f"{url} returned {res.status}")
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
            val = urljoin(base_url, val)
    else:
        val = clean_text(target.text(separator=" "))
    if val and spec.get("regex"):
        m = re.search(spec["regex"], val)
        val = (m.group(1) if m and m.groups() else (m.group(0) if m else None))
    return val or None


def _mk_draft(ctx: RunContext, *, ext: str | None, url: str, title: str, location: str | None = None,
              **kw: Any) -> PostingDraft:
    loc = (location or "").strip()
    return PostingDraft(
        external_id=str(ext) if ext else (canonical_url(url) if url else sha(title.lower(), 20)),
        url=url,
        title=clean_text(title),
        company_name=ctx.config.get("company_name"),
        location=loc or None,
        city=detect_city(loc),
        country=detect_country(loc) or ("Croatia" if ctx.config.get("assume_croatia", True) and not loc else None),
        remote_type=detect_remote(title, loc),
        **kw,
    )


# ------------------------------------------------------------------ recipe types


def run_json_api(ctx: RunContext, r: dict) -> Listing:
    fields = r.get("fields") or {}
    pag = r.get("pagination") or {}
    max_pages = int(pag.get("max_pages", 1)) if pag else 1
    page = int(pag.get("start", 1)) if pag else None
    drafts: list[PostingDraft] = []
    seen: set[str] = set()
    complete = True
    for i in range(max_pages):
        url = r["url"] if page is None else _with_param(r["url"], pag.get("param", "page"), page + i)
        res = ctx.fetch(url, method=r.get("method", "GET"), body=r.get("body"), headers=r.get("headers"),
                        cache_ttl_minutes=30)
        if res.status >= 400:
            raise RecipeError(f"json_api {url} returned {res.status}")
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
            url_v = urljoin(r.get("base_url") or r["url"], str(url_v)) if url_v else ""
            desc = _field(it, fields.get("description"))
            dept = _field(it, fields.get("department"))
            d = _mk_draft(
                ctx, ext=_field(it, fields.get("id")), url=url_v, title=str(title),
                location=str(_field(it, fields.get("location")) or ""),
                description=html_to_text(str(desc)) if desc else None, details_complete=bool(desc),
                posted_at=parse_dt(str(_field(it, fields.get("posted_at")) or "")),
                expires_at=parse_dt(str(_field(it, fields.get("valid_through") or fields.get("expires_at")) or "")),
                employment_type=str(_field(it, fields.get("employment_type")) or "") or None,
                tags=[str(dept)] if dept and not isinstance(dept, (dict, list)) else [],
            )
            if d.external_id not in seen:
                seen.add(d.external_id)
                drafts.append(d)
        total_pages = dig(data, pag["total_pages_path"]) if pag and pag.get("total_pages_path") else None
        if not pag or not items or (total_pages is not None and i + 1 >= int(total_pages)):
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
        href = urljoin(r["list_url"], a.attributes.get("href") or "")
        if pattern and not pattern.search(href):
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


def run_html_css(ctx: RunContext, r: dict) -> Listing:
    render = bool(r.get("render"))
    pag = r.get("pagination") or {}
    max_pages = int(pag.get("max_pages", 1)) if pag else 1
    url: str | None = r["list_url"]
    drafts: dict[str, PostingDraft] = {}
    complete = True
    for i in range(max_pages):
        if url is None:
            break
        html = _fetch(ctx, url, render=render)
        tree = LexborHTMLParser(html)
        items = tree.css(r["item_selector"])
        if not items and i == 0:
            raise RecipeError(f"item_selector {r['item_selector']!r} matched nothing on {url}")
        fields = r.get("fields") or {}
        before = len(drafts)
        for node in items:
            title = _select(node, fields.get("title") or {"sel": "."}, url)
            link = _select(node, fields.get("url") or {"sel": "a", "attr": "href"}, url) or ""
            if not title or title.lower() in ("read more", "saznaj više", "apply", "prijavi se", "više"):
                continue
            ext = _select(node, fields.get("id"), url) if fields.get("id") else None
            extra = {k: _select(node, fields.get(k), url) if fields.get(k) else None
                     for k in ("description", "posted_at", "employment_type", "department")}
            desc = extra["description"]
            d = _mk_draft(ctx, ext=ext or (canonical_url(link) if link else None), url=link or url, title=title,
                          location=_select(node, fields.get("location"), url), description=desc,
                          details_complete=len(desc or "") >= CARD_DESCRIPTION_CHARS,
                          posted_at=parse_dt(extra["posted_at"]), employment_type=extra["employment_type"],
                          tags=[extra["department"]] if extra["department"] else [])
            drafts.setdefault(d.external_id, d)
        if not pag or not items:
            break
        if i > 0 and len(drafts) == before:
            # Only jobs already read: past their last page sites serve it again (Asseco's peopleforce board, Euris), so
            # the listing is complete. Paging on to max_pages used to leave it "incomplete" and its jobs never closed.
            break
        if pag.get("next_selector"):
            nxt = tree.css_first(pag["next_selector"])
            url = urljoin(url, nxt.attributes.get("href")) if nxt is not None and nxt.attributes.get("href") else None
        else:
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
    found = None
    d = draft_from_jobposting(objs[0], draft.url, draft.company_name) if objs else None
    if d is not None:  # detail pages often carry JSON-LD even when the list doesn't
        found = d.description
        draft.posted_at, draft.expires_at = d.posted_at or draft.posted_at, d.expires_at or draft.expires_at
        draft.location = draft.location or d.location
    if slug_like(draft.title):  # the list only gave a URL slug ("java-developer-mz"): use the page's own title
        h1 = LexborHTMLParser(html).css_first("h1")
        heading = clean_text(h1.text(separator=" ")) if h1 is not None else ""
        draft.title = (d.title if d is not None and d.title else None) or (heading if 3 < len(heading) < 140 else draft.title)
    found = found or detail_text(html, det.get("description_selector"))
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
        }, "required": ["title", "url", "location"], "additionalProperties": False}},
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
    link_lines = "\n".join(f"- {t} → {u}" for t, u in links if t and u and not u.startswith(("mailto:", "tel:", "#")))[:6000]
    cfg = config().claude
    res = run_claude(
        f"Careers page: {r['url']}\n\nPage text:\n{text[:12000]}\n\nLinks on the page:\n{link_lines}",
        kind="extract", model=cfg.triage_model, effort="low", max_turns=3, schema=EXTRACT_SCHEMA,
        system="List the currently open job positions on this careers page. Use the page's own job links as url "
               "(absolute). Ignore generic links (blog, about, 'open application' only if it isn't a real role). "
               "If the page clearly says there are no openings, return an empty list and no_openings_statement=true.",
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
    drafts = [_mk_draft(ctx, ext=None, url=urljoin(r["url"], j["url"]) if j.get("url") else r["url"], title=j["title"],
                        location=j.get("location")) for j in jobs if j.get("title")]
    for d in drafts:  # without a URL, the title identifies the posting on this page
        if d.url == r["url"]:
            d.external_id = sha(d.title.lower(), 20)
    return Listing(drafts, complete=True, content_hash=h)


def execute_recipe(ctx: RunContext, recipe: dict) -> Listing:
    kind = recipe.get("type")
    if kind == "ats":
        sub = RunContext(router=ctx.router, source_key=ctx.source_key, source_id=ctx.source_id,
                         config={**recipe.get("config", {}), "company_name": ctx.config.get("company_name")},
                         known_ids=ctx.known_ids, priority=ctx.priority)
        out = get_adapter(recipe["ats"]).listing(sub)
        ctx.requests += sub.requests
        return out
    if kind == "json_api":
        return run_json_api(ctx, recipe)
    if kind == "jsonld":
        return run_jsonld(ctx, recipe)
    if kind == "html_css":
        return run_html_css(ctx, recipe)
    if kind == "llm_extract":
        return run_llm_extract(ctx, recipe)
    raise RecipeError(f"unknown recipe type {kind!r}")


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
        return html_css_detail(ctx, {"detail": recipe.get("detail") or {}}, draft)
