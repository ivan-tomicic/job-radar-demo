"""The recipe agent: Claude (Opus 5.5, via the Agent SDK) learns how to scrape a company's careers page.

"AI learns, code executes": the agent explores with a handful of tools (every fetch goes through our
FetchRouter — budgeted, cached, never from this machine), tests candidate recipes against the real
executor, and saves the winner plus memory notes. Day-to-day scraping then runs the recipe with zero LLM calls.
When a recipe breaks, the next session starts from that memory (recipe + notes + recent errors + playbook).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import aliased

from jobradar.agent.runner import ClaudeDeferred, run_claude, runs_today
from jobradar.ats.detect import detect_all
from jobradar.careers.cleaner import clean_html, links
from jobradar.careers.executor import RecipeError, execute_recipe, run_llm_extract
from jobradar.db.models import Company, JobCluster, LLMTask, Playbook, Posting, Source, SourceRun
from jobradar.db.session import session_scope
from jobradar.fetch.types import BudgetExceeded
from jobradar.pipeline.dedup import is_evergreen_title
from jobradar.pipeline.ingest import board_target, enqueue, retire_source
from jobradar.pipeline.prefilter import scope_prefilter, title_prefilter
from jobradar.settings import config, load_profile
from jobradar.sources.base import RunContext
from jobradar.util import parse_dt, utcnow

log = logging.getLogger(__name__)

PAGE_CHARS = 30000

SYSTEM = """You are a web-scraping engineer working for a job-search tool. Your job: make the tool able to list
every open position on ONE company's careers page, cheaply and reliably, without you in the loop next time.

You don't write code. You write a RECIPE (JSON) that the tool's executor interprets. Prefer, in this order:
1. {"type":"ats","ats":"<greenhouse|lever|workable|bamboohr|teamtailor|recruitee|smartrecruiters|personio|ashby|workday|breezy|pinpoint|talentlyft>","config":{...}}
   config keys: greenhouse {"token"}, lever {"site","region":"global|eu"}, workable {"subdomain"}, bamboohr {"subdomain"},
   teamtailor {"site":"https://x.teamtailor.com" or the custom careers domain}, recruitee {"subdomain"},
   smartrecruiters {"company"}, personio {"subdomain","tld":"de|com"}, ashby {"name"},
   workday {"tenant","wd":"wd3","site"}, breezy {"subdomain"}, pinpoint {"subdomain"},
   talentlyft {"subdomain"} for a <sub>.talentlyft.com board, also when a custom domain shows it (its pages name
   appPath 'https://<sub>.talentlyft.com'), or {"company_id"} for the JS widget (window.tlOptions companyId).
2. {"type":"json_api","url":...,"method":"GET|POST","body":{...},"headers":{...},"items_path":"data.jobs",
    "fields":{"id":"id","title":"title","url":"https://site/jobs/{slug}","location":"location.name","description":"body",
    "posted_at":"createdAt"},"pagination":{"param":"page","start":1,"max_pages":5,"total_pages_path":"meta.pages"}}
   Use when the page loads jobs from a JSON endpoint (look at api_urls, inline state, script bundles via grep_resource).
   Field specs are dotted paths into each item, or a URL template with {placeholders}. Optional fields:
   "department", "employment_type", "valid_through" (the application deadline).
   An offset API pages with {"param":"from","start":0,"step":<page size>,"total_items_path":"data.total"}.
   {"join":[spec, "Requirements:\\n{reqs}", ...],"sep":"\\n\\n"} builds a field from several parts and leaves the
   empty ones out (a list of strings is one bullet a line): a description kept in separate fields, a location.
3. {"type":"jsonld","list_url":...,"link_pattern":"<regex for job links>","render":false,"max_links":60}
   Use when each job page has schema.org JobPosting JSON-LD (fetch_page reports jsonld_jobpostings).
4. {"type":"html_css","list_url":...,"render":false,"item_selector":"<css for one job card>",
    "fields":{"title":{"sel":"h3"},"url":{"sel":"a","attr":"href"},"location":{"sel":".location"}},
    "pagination":{"param":"page","start":1,"max_pages":3} or {"next_selector":"a.next","max_pages":3},
    "detail":{"description_selector":".job-description","render":false}}
   Selector specs: {"sel": css or "." for the card itself, "attr": optional attribute, "regex": optional capture}.
   Optional card fields with the same specs: "id", "description", "posted_at" (a date: worth having, old postings stop
   alerting), "employment_type", "department". Without "detail", the tool reads each job's page main content itself.
   A "load more" button that POSTs a form (WordPress admin-ajax): "list_url" is the endpoint, "method":"POST",
   "body":"action=...&filter%5Blocation%5D%5B%5D=croatia", "base_url" the site, "pagination":{"param":"page",
   "in":"body","start":1,"max_pages":10}; add "html_path":"posts" when the answer is JSON holding the cards' HTML.
5. {"type":"llm_extract","url":...,"render":false,"main_selector":"main"} — last resort for irregular pages: the tool
   re-reads the page with a small model, but only when its text changes. It reads one page and only its first 60,000
   characters (a longer page never closes a job), so never use it for a paginated, "load more" or long list.
Set "render": true only when the content is missing from the raw HTML (JS-rendered); rendering is slower and pricier.
A multinational's list: use the site's own country filter (?location=croatia, a country facet in its API) and add
"country":"Croatia" to the recipe, so multi-country cards count as Croatian. Never read a worldwide list whole.
When the list can't be filtered (an ATS board, an API without a country parameter), read it all and add
"keep_country":"Croatia": only jobs in Croatia (by country or location text) are kept.

Rules:
- Every fetch costs money. Start from the memory below, think before fetching, avoid re-fetching.
- Always run test_recipe before save_recipe, and check that the sample is REAL job titles with working URLs
  (not navigation, blog posts or department names). If the page legitimately has zero openings, save a recipe that
  would list them and set "allow_empty": true, explaining why in the notes.
- Prefer a recipe that lists jobs for all locations; the tool filters by location itself.
- If the company has no careers page or never lists jobs (only "send CV to email"), call mark_no_jobs_page.
- Finish with save_recipe (or mark_no_jobs_page). Notes must be what a future you needs to repair this quickly:
  where jobs live, how they load, fragile selectors, language, typical number of postings, evergreen postings.
- If you learn something reusable across sites (e.g. how an ATS exposes JSON), call add_playbook_note."""


def _memory(s, src: Source) -> str:
    company = src.company
    lines = [f"Company: {company.name if company else src.name}"]
    if company and company.website:
        lines.append(f"Website: {company.website}")
    cands = (src.config or {}).get("careers_candidates") or []
    url = (src.config or {}).get("careers_url") or (company.careers_url if company else None)
    if url:
        lines.append(f"Careers page (best guess): {url}")
    if cands:
        lines.append("Other candidate URLs: " + ", ".join(cands[:8]))
    if src.recipe:
        lines.append(f"Current recipe (v{src.recipe_version}): {json.dumps(src.recipe, ensure_ascii=False)}")
    if src.memory_notes:
        lines.append(f"Your notes from last time:\n{src.memory_notes[-3000:]}")
    runs = s.scalars(select(SourceRun).where(SourceRun.source_id == src.id).order_by(SourceRun.id.desc()).limit(3)).all()
    for r in runs:
        lines.append(f"Run {r.started_at:%Y-%m-%d}: {r.status}, {r.items_seen} postings, error: {(r.error or '-')[:300]}")
    if src.health_reason:
        lines.append(f"Health: {src.health} — {src.health_reason}")
    pb = s.scalars(select(Playbook).order_by(Playbook.id.desc()).limit(25)).all()
    if pb:
        lines.append("Playbook (lessons from other sites):\n" + "\n".join(f"- [{p.topic}] {p.content}" for p in pb))
    return "\n".join(lines)


class _Session:
    """Tool state for one agent session (fetch budget, last test result, outcome)."""

    def __init__(self, source_id: int, router, max_fetches: int):
        self.source_id = source_id
        self.router = router
        self.max_fetches = max_fetches
        self.fetches = 0
        self.tested: dict[str, dict] = {}
        self.outcome: str | None = None
        with session_scope() as s:
            src = s.get(Source, source_id)
            self.key = src.key
            self.company_name = src.company.name if src.company else src.name

    def _fetch(self, url: str, render: bool = False):
        if self.fetches >= self.max_fetches:
            raise RuntimeError(f"fetch budget for this session exhausted ({self.max_fetches}); decide with what you have")
        res = self.router.get(url, purpose=f"agent:{self.key}", priority=40, render=render, cache_ttl_minutes=120,
                              wait_for_ms=2500 if render else None)
        if not res.from_cache:
            self.fetches += 1
        return res

    # ---- tool bodies (sync; wrapped below)
    def fetch_page(self, url: str, render: bool = False, offset: int = 0) -> dict:
        res = self._fetch(url, render)
        from jobradar.careers.jsonld import job_postings

        cleaned = clean_html(res.text, url)
        body = cleaned["html"]
        ats = [{"ats": a.ats, **a.config} for a in detect_all(res.text)]
        return {
            "status": res.status, "provider": res.provider, "raw_bytes": len(res.text), "clean_chars": len(body),
            "offset": offset, "truncated": len(body) > offset + PAGE_CHARS, "html": body[offset:offset + PAGE_CHARS],
            "jsonld_jobpostings": len(job_postings(res.text)), "ats_detected": ats[:5],
            "script_srcs": cleaned["script_srcs"], "api_urls": cleaned["api_urls"],
            "fetches_left": self.max_fetches - self.fetches,
        }

    def list_links(self, url: str, contains: str | None = None, render: bool = False) -> dict:
        res = self._fetch(url, render)
        return {"status": res.status, "links": links(res.text, url, contains), "fetches_left": self.max_fetches - self.fetches}

    def grep_resource(self, url: str, pattern: str) -> dict:
        import re

        res = self._fetch(url)
        try:
            rx = re.compile(pattern, re.I)
        except re.error as e:
            return {"error": f"bad regex: {e}"}
        hits = [res.text[max(0, m.start() - 150): m.end() + 150] for m in rx.finditer(res.text)][:40]
        return {"status": res.status, "bytes": len(res.text), "matches": hits, "fetches_left": self.max_fetches - self.fetches}

    def test_recipe(self, recipe: dict) -> dict:
        ctx = RunContext(router=_BudgetRouter(self), source_key=self.key, source_id=self.source_id,
                         config={"company_name": self.company_name}, priority=40)
        try:
            listing = execute_recipe(ctx, recipe)
        except Exception as e:  # noqa: BLE001 - errors are information for the agent
            out = {"ok": False, "error": f"{type(e).__name__}: {e}"[:800]}
            self.tested[json.dumps(recipe, sort_keys=True)] = out
            return out
        sample = [{"title": d.title, "url": d.url, "location": d.location} for d in listing.drafts[:12]]
        warnings = []
        titles = [d.title for d in listing.drafts]
        if len(set(titles)) < len(titles):
            warnings.append("duplicate titles")
        if any(not d.url or d.url == recipe.get("list_url") for d in listing.drafts):
            warnings.append("some postings have no own URL")
        if any(len(t) < 4 or len(t) > 140 for t in titles):
            warnings.append("suspicious title lengths (navigation text?)")
        out = {"ok": True, "count": len(listing.drafts), "complete": listing.complete, "sample": sample,
               "warnings": warnings, "fetches_left": self.max_fetches - self.fetches}
        self.tested[json.dumps(recipe, sort_keys=True)] = out
        return out

    def save_recipe(self, recipe: dict, notes: str, careers_url: str | None = None) -> dict:
        key = json.dumps(recipe, sort_keys=True)
        result = self.tested.get(key) or self.test_recipe(recipe)
        if not result.get("ok"):
            return {"saved": False, "reason": "recipe fails: " + result.get("error", "")}
        if result.get("count", 0) == 0 and not recipe.get("allow_empty"):
            return {"saved": False, "reason": "recipe returns 0 postings; fix it or set allow_empty=true with a reason"}
        with session_scope() as s:
            src = s.get(Source, self.source_id)
            # Another source already reads this board (a subsidiary on its group's board, or a company found twice):
            # keep the recipe, but scraping it twice would only duplicate every job under two company names.
            target = board_target(recipe.get("ats") or "careers", recipe.get("config"), recipe)
            dup = next((o.key for o in s.scalars(select(Source).where(
                Source.id != src.id, Source.enabled.is_(True), Source.kind.in_(("careers", "ats"))))
                if target and board_target(o.adapter, o.config, o.recipe) == target), None)
            stamp = f"[{utcnow():%Y-%m-%d}] "
            src.recipe = recipe
            src.recipe_version = (src.recipe_version or 0) + 1
            src.memory_notes = ((src.memory_notes or "") + f"\n\n{stamp}{notes}").strip()[-6000:]
            src.health, src.health_reason, src.consecutive_failures = "ok", None, 0
            src.next_run_at = utcnow()
            # promote to a native ATS source, unless only one country's jobs are kept: the recipe does that filtering
            if recipe.get("type") == "ats" and not recipe.get("keep_country"):
                src.adapter = recipe["ats"]
                src.kind = "ats"
                src.config = {**(src.config or {}), **recipe.get("config", {})}
            else:
                src.adapter, src.kind = "careers", "careers"
            if careers_url and src.company is not None:
                src.company.careers_url = careers_url
            src.enabled = True
            if dup:
                retire_source(s, src, f"same job board as {dup}")
        self.outcome = "saved"
        if dup:
            return {"saved": True, "postings": result.get("count"), "note": f"{dup} already reads this board, so this "
                    "source was switched off as a duplicate (its recipe and notes are kept)"}
        return {"saved": True, "postings": result.get("count")}

    def mark_no_jobs_page(self, reason: str, notes: str = "") -> dict:
        with session_scope() as s:
            src = s.get(Source, self.source_id)
            # Its open ads close too: no read of the page would ever close them (gauss.hr's 5 ads stayed open until
            # 2026-12-22).
            retire_source(s, src, reason, health="no_jobs_page")
            src.memory_notes = ((src.memory_notes or "") + f"\n\n[{utcnow():%Y-%m-%d}] no jobs page: {reason}. {notes}").strip()[-6000:]
        self.outcome = "no_jobs_page"
        return {"ok": True}

    def add_playbook_note(self, topic: str, note: str) -> dict:
        with session_scope() as s:
            s.add(Playbook(topic=topic[:120], content=note[:1500], author="agent"))
        return {"ok": True}


class _BudgetRouter:
    """Router proxy for test_recipe: counts fetches against the session budget."""

    def __init__(self, sess: _Session):
        self.sess = sess

    def get(self, url: str, **kw):
        if self.sess.fetches >= self.sess.max_fetches:
            raise RuntimeError("fetch budget exhausted")
        res = self.sess.router.get(url, **kw)
        if not res.from_cache:
            self.sess.fetches += 1
        return res


def _tools(sess: _Session):
    from claude_agent_sdk import create_sdk_mcp_server, tool

    def wrap(fn):
        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            try:
                out = await asyncio.to_thread(fn, **args)
            except Exception as e:  # noqa: BLE001
                out = {"error": f"{type(e).__name__}: {e}"[:800]}
            return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str)}]}
        return handler

    obj = {"type": "object"}
    specs = [
        ("fetch_page", "Fetch a URL (via the paid scraping proxy) and return cleaned HTML plus detected ATS, JSON-LD "
         "job count, script URLs and API-looking URLs. Use offset to read further in long pages.",
         {**obj, "properties": {"url": {"type": "string"}, "render": {"type": "boolean"}, "offset": {"type": "integer"}},
          "required": ["url"]}, sess.fetch_page),
        ("list_links", "Fetch a URL and list its links (href + text), optionally only those containing a substring.",
         {**obj, "properties": {"url": {"type": "string"}, "contains": {"type": "string"}, "render": {"type": "boolean"}},
          "required": ["url"]}, sess.list_links),
        ("grep_resource", "Fetch any resource (JS bundle, JSON, HTML) and return regex matches with context. "
         "Good for finding API endpoints inside script bundles.",
         {**obj, "properties": {"url": {"type": "string"}, "pattern": {"type": "string"}}, "required": ["url", "pattern"]},
         sess.grep_resource),
        ("test_recipe", "Run a recipe with the real executor and return the postings it finds (count + sample).",
         {**obj, "properties": {"recipe": {"type": "object"}}, "required": ["recipe"]}, sess.test_recipe),
        ("save_recipe", "Save a tested recipe and your memory notes for this company. Ends the task.",
         {**obj, "properties": {"recipe": {"type": "object"}, "notes": {"type": "string"}, "careers_url": {"type": "string"}},
          "required": ["recipe", "notes"]}, sess.save_recipe),
        ("mark_no_jobs_page", "Record that this company has no usable careers page/job list. Ends the task.",
         {**obj, "properties": {"reason": {"type": "string"}, "notes": {"type": "string"}}, "required": ["reason"]},
         sess.mark_no_jobs_page),
        ("add_playbook_note", "Store a reusable lesson for other sites (e.g. how an ATS exposes its job JSON).",
         {**obj, "properties": {"topic": {"type": "string"}, "note": {"type": "string"}}, "required": ["topic", "note"]},
         sess.add_playbook_note),
    ]
    tools = [tool(name, desc, schema)(wrap(fn)) for name, desc, schema, fn in specs]
    server = create_sdk_mcp_server("jobradar", "1.0.0", tools)
    return {"jobradar": server}, [f"mcp__jobradar__{name}" for name, *_ in specs]


def learn_source(source_id: int, *, router=None, max_fetches: int = 25, repair: bool = False) -> dict:
    from jobradar.fetch.router import default_router

    cfg = config().claude
    sess = _Session(source_id, router or default_router(), max_fetches)
    with session_scope() as s:
        src = s.get(Source, source_id)
        memory = _memory(s, src)
        quiet = bool(src.recipe) and (src.health_reason or "").startswith(QUIET_FLAG)
        before = src.health
        src.health = "learning"
    task = (QUIET_TASK if quiet else
            "This source's recipe stopped working. Repair it, starting from your notes." if repair
            else "Learn how to list this company's open positions.")
    servers, allowed = _tools(sess)
    try:
        res = run_claude(f"{task}\n\n# Memory\n{memory}", kind="learn", model=cfg.agent_model, system=SYSTEM,
                         effort=cfg.agent_effort, max_turns=cfg.agent_max_turns, max_budget_usd=cfg.agent_max_budget_usd,
                         mcp_servers=servers, allowed_tools=allowed, source_id=source_id)
        summary = res.text[-1500:]
    except ClaudeDeferred:
        # As it was: a source with a recipe keeps being read while the session waits (a usage window, or Claude
        # unavailable for days after its login expired); "needs_learning" would stop that.
        with session_scope() as s:
            s.get(Source, source_id).health = before if before not in (None, "learning") else "needs_learning"
        raise
    except Exception as e:  # noqa: BLE001
        summary = f"agent error: {e}"
    if sess.outcome is None:
        with session_scope() as s:
            src = s.get(Source, source_id)
            src.health = "broken" if src.recipe else "needs_learning"
            src.health_reason = f"agent finished without a recipe: {summary[:300]}"
    return {"outcome": sess.outcome or "unresolved", "fetches": sess.fetches, "summary": summary}


# ------------------------------------------------------------------ empty careers pages that may not be empty
# A recipe that finds nothing is trusted when it is allowed to ("allow_empty", set by the agent when the company had no
# openings) or when it never listed much: nothing would notice it going blind. Two checks do.

QUIET_FLAG = "lists no job, but "
QUIET_TASK = ("This source's recipe lists no job, but there are signs that the company is hiring (see Health in the "
              "memory). Check the careers page: if the recipe misses jobs the page lists, fix it. If the page really "
              "lists none (the job is only on job boards, or what was seen isn't an open job), save the recipe again "
              "unchanged, with allow_empty, and note what you checked.")
BOARD_JOB_DAYS = 30  # a board's job at the company first seen this recently says the company is hiring
QUIET_CHECK_DAYS = 30  # each empty careers page is read by Claude about once a month
QUIET_CHECKS_PER_DAY = 4


def _empty_careers_sources(s) -> list[Source]:
    """Enabled careers sources whose working recipe lists nothing right now."""
    listed = select(Posting.id).where(Posting.source_id == Source.id, Posting.status == "open").exists()
    return [src for src in s.scalars(select(Source).where(Source.kind == "careers", Source.enabled.is_(True),
                                                          Source.health == "ok", ~listed)) if src.recipe]


def _flag_quiet(src: Source, reason: str) -> None:
    """Send the source to the recipe agent. Its next regular run would set it back to "ok" first, so that run waits."""
    src.health, src.health_reason = "degraded", (QUIET_FLAG + reason)[:500]
    src.next_run_at = max(src.next_run_at or utcnow(), utcnow() + timedelta(days=2))
    src.config = {**(src.config or {}), "empty_flagged_at": utcnow().isoformat()}


def flag_contradicted_sources() -> list[str]:
    """Empty careers sources of companies that a job board shows hiring for IT, and no careers or ATS source lists that
    job: Plavi Tim's recipe (its Taleo feed filtered by a keyword) saw nothing while LinkedIn had its IT job from
    2026-12-15. Each board job flags its source once, and a source at most once a month: Jobgether, an aggregator,
    posts other firms' jobs on LinkedIn under its own name every few days, and its page rightly lists none of them.
    The agent decides."""
    since = utcnow() - timedelta(days=BOARD_JOB_DAYS)
    looked = utcnow() - timedelta(days=QUIET_CHECK_DAYS)
    flagged: list[str] = []
    with session_scope() as s:
        empty = _empty_careers_sources(s)
        if not empty:
            return flagged
        mine, mine_src = aliased(Posting), aliased(Source)
        tracked = select(mine.id).join(mine_src, mine_src.id == mine.source_id).where(
            mine.cluster_id == JobCluster.id, mine.status == "open", mine_src.kind.in_(("careers", "ats"))).exists()
        rows = s.execute(
            select(JobCluster.id, JobCluster.title, JobCluster.company_id, JobCluster.company_norm,
                   JobCluster.first_seen_at, Source.name)
            .join(Posting, Posting.cluster_id == JobCluster.id).join(Source, Source.id == Posting.source_id)
            .where(JobCluster.status == "open", JobCluster.prefilter_pass.is_(True),
                   JobCluster.is_evergreen.is_not(True), JobCluster.first_seen_at >= since,
                   Posting.status == "open", Source.kind == "board", ~tracked)
            .order_by(JobCluster.first_seen_at, JobCluster.id)).all()
        jobs: dict[object, list] = {}
        for r in rows:
            for key in ((r.company_id and ("id", r.company_id)), ("norm", r.company_norm)):
                if key and r not in jobs.setdefault(key, []):
                    jobs[key].append(r)
        for src in empty:
            if src.company is None:
                continue
            flagged_at = parse_dt((src.config or {}).get("empty_flagged_at"))
            if flagged_at and flagged_at > looked:
                continue
            done = set((src.config or {}).get("empty_page_checks") or [])
            hit = next((r for r in jobs.get(("id", src.company.id), []) + jobs.get(("norm", src.company.norm_name), [])
                        if r.id not in done), None)
            if hit is None:
                continue
            src.config = {**(src.config or {}), "empty_page_checks": sorted(done | {hit.id})}
            _flag_quiet(src, f"{hit.name} has had its IT job “{hit.title}” since {hit.first_seen_at:%Y-%m-%d} "
                             f"(job #{hit.id})")
            flagged.append(src.key)
    for key in flagged:
        log.info("%s: empty, but a job board shows the company hiring: sent to the recipe agent", key)
    return flagged


def _wanted(d, recipe: dict, mode: str | None, profile_mode: str) -> bool:
    """A job the source should be listing: IT, not an open application, where the profile looks for work, and in the
    recipe's one country if it keeps one (a worldwide page read for its Croatian jobs)."""
    keep = str(recipe.get("keep_country") or "").lower()
    if keep and not (str(d.country or "").lower() == keep or keep in (d.location or "").lower()):
        return False
    return (title_prefilter(d.title, d.tags)[0] and not is_evergreen_title(d.title)
            and scope_prefilter(country=d.country, remote_type=d.remote_type, mode=mode or "hr",
                                profile_mode=profile_mode)[0])


def verify_quiet_pages(max_checks: int = 1, *, router=None) -> list[tuple[str, str]]:
    """Claude reads an empty careers page whose recipe follows selectors or an API (it can't notice a page that moved
    on), about once a month, at most a few a day. A page naming IT jobs flags its source for the recipe agent: the
    jobs only on a company's own site are the ones with the fewest applicants."""
    from jobradar.fetch.router import default_router
    from jobradar.pipeline.notify import get_state, set_state

    today = utcnow().date().isoformat()
    cutoff = utcnow() - timedelta(days=QUIET_CHECK_DAYS)
    with session_scope() as s:
        st = get_state(s, "quiet_page_checks")
        used = int(st.get("n") or 0) if st.get("day") == today else 0
        if used >= QUIET_CHECKS_PER_DAY:
            return []
        todo = []
        for src in _empty_careers_sources(s):
            r, cfg = src.recipe or {}, src.config or {}
            if r.get("type") not in ("html_css", "json_api", "jsonld"):
                continue  # an llm_extract page is read by Claude whenever it changes
            checked = parse_dt(cfg.get("empty_verified_at"))
            if checked and checked > cutoff:
                continue
            url = (cfg.get("careers_url") or (src.company.careers_url if src.company else None)
                   or (r.get("list_url") if r.get("type") != "json_api" else None))
            if url:
                todo.append((checked or datetime.min, src.id, src.key, url,
                             src.company.name if src.company else src.name, r, src.mode))
    todo = sorted(todo)[:max(0, min(max_checks, QUIET_CHECKS_PER_DAY - used))]
    if not todo:
        return []
    router = router or default_router()
    profile_mode = load_profile().mode
    out: list[tuple[str, str]] = []
    for _, sid, key, url, company, r, mode in todo:
        ctx = RunContext(router=router, source_key=key, source_id=sid, config={"company_name": company}, priority=30)
        try:
            listing = run_llm_extract(ctx, {"type": "llm_extract", "url": url, "render": bool(r.get("render")),
                                            "escalate": False})
            titles = [d.title for d in listing.drafts if _wanted(d, r, mode, profile_mode)]
            verdict = f"names {len(titles)} IT job(s)" if titles else "no IT job"
        except (ClaudeDeferred, BudgetExceeded) as e:
            log.info("empty-page checks stopped: %s", e)
            break
        except RecipeError as e:
            titles, verdict = [], f"unreadable: {e}"
        except Exception as e:  # noqa: BLE001 - checked again next month
            titles, verdict = [], f"error: {type(e).__name__}: {e}"
        with session_scope() as s:
            src = s.get(Source, sid)
            src.config = {**(src.config or {}), "empty_verified_at": utcnow().isoformat()}
            listed = s.scalar(select(Posting.id).where(Posting.source_id == sid, Posting.status == "open").limit(1))
            if titles and src.enabled and src.health == "ok" and listed is None:
                shown = "; ".join(f"“{t}”" for t in titles[:3]) + (" …" if len(titles) > 3 else "")
                _flag_quiet(src, f"Claude reading its careers page ({url}) on {utcnow():%Y-%m-%d} found "
                                 f"{len(titles)} IT job(s): {shown}")
            st = get_state(s, "quiet_page_checks")
            n = (int(st.get("n") or 0) if st.get("day") == today else 0) + 1
            set_state(s, "quiet_page_checks", {"day": today, "n": n})
        out.append((key, verdict))
        log.info("%s: empty page checked: %s", key, verdict)
    return out


def enqueue_repairs(cooldown_days: int = 3) -> int:
    """Careers sources that need (re)learning get an agent session — at most one per source every few days."""
    from jobradar.db.models import AgentRun

    n = 0
    cutoff = utcnow() - timedelta(days=cooldown_days)
    try:
        flag_contradicted_sources()
    except Exception:  # noqa: BLE001 - a check must never stop the repairs
        log.exception("checking empty careers sources against the job boards failed")
    with session_scope() as s:
        recent = set(s.scalars(select(AgentRun.source_id).where(AgentRun.kind == "learn", AgentRun.started_at >= cutoff)))
        for src in s.scalars(select(Source).where(Source.kind.in_(("careers", "ats")), Source.enabled.is_(True),
                                                  Source.health.in_(("degraded", "broken", "needs_learning")))):
            if src.id in recent:
                continue
            # an ATS source that merely failed once (e.g. a 5xx) retries on its own; only persistent failures escalate
            if src.kind == "ats" and src.consecutive_failures < 3:
                continue
            rel = (src.company.relevance if src.company else None) or 0.5
            prio = int(50 + rel * 30) + (5 if src.health in ("degraded", "broken") else 0)
            if enqueue(s, "learn", src.id, priority=prio):
                n += 1
    return n


def process_learning_queue(max_sessions: int = 2) -> dict:
    cfg = config().claude
    done: list[tuple[str, str]] = []
    try:
        verify_quiet_pages()
    except Exception:  # noqa: BLE001 - a check must never stop the repairs
        log.exception("empty careers page check failed")
    enqueue_repairs()
    for _ in range(max_sessions):
        if runs_today("learn") >= cfg.max_agent_sessions_per_day:
            return {"done": done, "stopped": "daily agent-session cap"}
        with session_scope() as s:
            task = s.scalar(select(LLMTask).where(LLMTask.kind == "learn", LLMTask.status == "pending",
                                                  (LLMTask.not_before.is_(None)) | (LLMTask.not_before <= utcnow()))
                            .order_by(LLMTask.priority.desc(), LLMTask.id))
            if task is None:
                break
            src = s.get(Source, task.ref_id)
            if (src is None or not src.enabled or src.health in ("superseded", "no_jobs_page")
                    or (src.recipe and src.health == "ok")):
                task.status = "done"  # nothing to learn any more (or already learned/repaired meanwhile)
                continue
            task.status, task.attempts = "running", task.attempts + 1
            tid, sid = task.id, task.ref_id
            repair = bool(src and src.recipe and (src.recipe_version or 0) > 0)  # v0 = automatic starter recipe
            key = src.key if src else str(sid)
        try:
            out = learn_source(sid, repair=repair)
            status = "done"  # unresolved sources stay needs_learning/broken and get another try after the cool-down
        except ClaudeDeferred as e:
            with session_scope() as s:
                t = s.get(LLMTask, tid)
                t.status, t.not_before, t.attempts = "pending", e.retry_at, max(0, t.attempts - 1)
            return {"done": done, "stopped": str(e)}
        with session_scope() as s:
            s.get(LLMTask, tid).status = status
        done.append((key, out["outcome"]))
    return {"done": done}


def company_for_source(s, source_id: int) -> Company | None:
    src = s.get(Source, source_id)
    return src.company if src else None
