"""Find a company's careers page and decide how to track it: native ATS adapter, or a learned recipe.

Cheap first: homepage via BrightData (1 request) → career-ish links → candidate page (1-2 requests) → ATS
detection. Firecrawl `map` (1 credit) only when the homepage gives nothing.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit, urlunsplit

from sqlalchemy import select

from jobradar.ats.detect import AtsRef, detect_ats
from jobradar.careers.cleaner import links as page_links
from jobradar.careers.jsonld import job_postings
from jobradar.db.models import Company, Source
from jobradar.db.session import session_scope
from jobradar.fetch.types import BudgetExceeded, ProviderNotConfigured
from jobradar.pipeline.ingest import board_target, retire_source
from jobradar.util import domain_of, html_to_text, utcnow

log = logging.getLogger(__name__)

CAREER_WORDS = re.compile(
    r"karijer|career|/jobs?\b|jobads?|/posao|poslovi|zaposlen|join[-_ ]?us|work[-_ ]with[-_ ]us|radi[-_ ]s[-_ ]nama|"
    r"pridru[zž]i|open[-_ ]positions|otvorene[-_ ]pozicije|natje[cč]aj|vacanc|we.?re[-_ ]hiring|zapo[sš]ljavamo",
    re.I,
)
PARKED = re.compile(r"hugedomains|sedo\.com|dan\.com|afternic|parkingcrew|bodis\.com|buydomains|"
                    r"domain (?:name )?(?:is|may be) for sale|this domain is for sale|kupite ovu domenu", re.I)
CAREER_CONTENT = re.compile(r"karijer|careers?\b|open positions|otvorene pozicije|job openings|zapo[sš]ljavamo|"
                            r"we.?re hiring|join (?:our|the) team|pridru[zž]i se (?:na[sš]em )?timu|natje[cč]aj za|"
                            r"radna mjesta|slobodna radna|current openings|vacanc", re.I)
# What a page has to say when only Firecrawl's map turned it up and neither its URL nor its title is about jobs. "Careers"
# alone isn't enough, because nearly every footer links one. Until 2026-12-25 that word made a battery's product page, a
# GIS Cloud blog post, an Entrio event and an "about us" page the careers pages of companies that have none.
HIRING = re.compile(r"open positions|otvorene pozicije|open roles|job openings|current openings|we.?re hiring|"
                    r"careers at \w|zapo[sš]ljavamo|slobodna radna mjesta|otvorena radna mjesta|natje[cč]aj za (?:radno "
                    r"mjesto|prijem|zasnivanje)|vacanc(?:y|ies)|join (?:our|the)(?: \w+)? team|pridru[zž]i se (?:na[sš]em )?"
                    r"timu|tra[zž]imo (?:nove? )?(?:kolege?|kolegicu|suradnike?|djelatnike?|zaposlenike?)|apply now", re.I)
COMMON_PATHS = ("/karijere", "/careers", "/career", "/jobs", "/posao", "/en/careers", "/hr/karijere", "/karijera")
ATS_HOSTS = re.compile(r"greenhouse\.io|lever\.co|workable\.com|bamboohr\.com|teamtailor\.com|recruitee\.com|"
                       r"smartrecruiters\.com|personio\.(?:de|com)|ashbyhq\.com|myworkdayjobs\.com|breezy\.hr|"
                       r"pinpointhq\.com|talentlyft\.com", re.I)


@dataclass
class FinderResult:
    ats: AtsRef | None = None
    careers_url: str | None = None
    candidates: list[str] = field(default_factory=list)
    has_jsonld: bool = False
    website_mismatch: bool = False
    note: str = ""
    requests: int = 0


_SEG = r"(?:^https?://(?:[^/]*\.)?|/)"  # a path segment or a subdomain, never the middle of a slug
_CAREER_SEG = re.compile(_SEG + r"(?:karijer\w*|careers?|career-center)(?:[/.?#-]|$)", re.I)
_JOBS_SEG = re.compile(_SEG + r"(?:jobs?|jobads?|posao|poslovi|zaposlenje|zaposljavamo|natjecaji?(?:-u-tijeku)?|"
                                r"radna-mjesta|open-positions|otvorene-pozicije)(?:[/.?#]|$)", re.I)


_LISTING_SEG = re.compile(r"(?:karijer\w*|careers?|career-center|jobs?|jobads?|posao|poslovi|zaposlenje|zaposljavamo|"
                          r"natjecaji?(?:-u-tijeku)?|radna-mjesta|open-positions|otvorene-pozicije)(?:\.\w+)?", re.I)
# A last segment saying it lists jobs (/karijere/otvorena-radna-mjesta, /job/list, /Jobs/All): not one job's ad.
_LISTING_TAIL = re.compile(r"\b(?:list|search|all|index|overview)\b|opportunit|openings?\b|positions|pozicije|vacanc|"
                           r"radna-mjesta|zaposljavanje|otvoren|karijer|career|jobs\b|poslovi|oglasi\b", re.I)


def listing_parent(url: str) -> str | None:
    """The careers page a job ad's URL sits under: /careers/frontend-developer → /careers. None when the URL is a
    listing itself (it ends in a careers or jobs segment), has no such segment, or is on an ATS (detected instead).
    Aktiva Info's homepage linked its three ads, never /careers, and until 2026-12-25 the first ad became "the careers
    page": one job tracked of three."""
    p = urlsplit(url)
    segs = [x for x in p.path.split("/") if x]
    if not segs or ATS_HOSTS.search(p.netloc) or _LISTING_SEG.fullmatch(segs[-1]) or _LISTING_TAIL.search(segs[-1]):
        return None
    for i in range(len(segs) - 2, -1, -1):  # the deepest careers/jobs segment with an ad's slug after it
        if _LISTING_SEG.fullmatch(segs[i]):
            return urlunsplit((p.scheme, p.netloc, "/" + "/".join(segs[: i + 1]), "", ""))
    return None


def _rank(url: str, text: str) -> int:
    u = url.lower()
    score = 0
    if ATS_HOSTS.search(u):
        score += 50
    if _CAREER_SEG.search(u):
        score += 30
    if _JOBS_SEG.search(u):
        score += 20
    if CAREER_WORDS.search(text or ""):
        score += 10
    if any(x in u for x in ("blog", "news", "novost", "linkedin.com", "facebook.com", "instagram.com", ".pdf",
                            ".xml", "sitemap", "/api/", ".json", "wp-content", "/tag/", "/category/")):
        score -= 60
    return score


def find_careers(website: str, router, *, use_firecrawl_map: bool = True, expect_name: str | None = None,
                 guess_paths: bool = True) -> FinderResult:
    """`expect_name`: the homepage must mention the company (used for guessed websites). `guess_paths=False`: when the
    homepage links no careers page, stop there instead of trying /karijere, /careers... (small firms: 1 request)."""
    res = FinderResult()
    base = website if website.startswith("http") else f"https://{website}"
    site_domain = domain_of(base) or ""
    try:
        home = router.get(base, purpose="discovery", priority=40, cache_ttl_minutes=24 * 60)
        res.requests += 0 if home.from_cache else 1
    except (BudgetExceeded, ProviderNotConfigured):
        # Our own limit, not the company's site: until 2026-12-25 it read as a site that wouldn't load, and the company
        # left the backlog as checked, with no careers page.
        raise
    except Exception as e:  # noqa: BLE001
        res.note = f"homepage failed: {e}"
        home = None
    candidates: dict[str, int] = {}
    mapped: set[str] = set()
    if home is not None and home.ok and (PARKED.search(home.url or "") or PARKED.search(home.text[:20000])):
        res.note = "domain is parked / for sale"
        res.website_mismatch = True
        return res
    if home is not None and home.ok and expect_name:
        from jobradar.discovery.lists import homepage_mentions

        if not homepage_mentions(home.text, expect_name):
            res.note = f"website mismatch: {base} doesn't mention {expect_name}"
            res.website_mismatch = True
            return res
    if home is not None and home.ok:
        ats = detect_ats(home.text)
        if ats:
            res.ats = ats
            res.careers_url = base
            res.note = "ATS linked from homepage"
            return res
        for link in page_links(home.text, base, limit=400):
            href, text = link["href"], link["text"]
            d = domain_of(href) or ""
            if not (CAREER_WORDS.search(href) or CAREER_WORDS.search(text) or ATS_HOSTS.search(href)):
                continue
            if d and site_domain and not (d.endswith(site_domain) or site_domain.endswith(d) or ATS_HOSTS.search(href)):
                continue
            candidates[href.split("#")[0]] = max(candidates.get(href, -999), _rank(href, text))
    if not candidates and use_firecrawl_map:
        try:
            for link in router.map_site(base, search="careers karijere posao jobs", limit=10):
                url = link.get("url") or ""
                if url:
                    candidates[url] = _rank(url, link.get("title") or "")
                    mapped.add(url)
            res.note += " (firecrawl map)"
        except Exception as e:  # noqa: BLE001
            res.note += f" map failed: {e}"
    derived: set[str] = set()
    for url, score in list(candidates.items()):  # links to job ads: their careers page comes first
        parent = listing_parent(url)
        if parent and candidates.get(parent, -999) <= score:
            candidates[parent] = score + 5
            derived.add(parent)
    if not candidates:
        if home is None or not home.ok:
            # The site itself is unreachable (timeouts, DNS, blocks): guessing paths would only burn minutes and credits.
            res.note = (res.note + " site unreachable").strip()
            return res
        if not guess_paths:
            res.note = (res.note + " no careers link on the homepage").strip()
            return res
        candidates = {urljoin(base, p): 0 for p in COMMON_PATHS[:3]}
    ranked = sorted(candidates, key=lambda u: -candidates[u])
    res.candidates = ranked[:8]
    for url in ranked[:2]:
        try:
            page = router.get(url, purpose="discovery", priority=40, cache_ttl_minutes=24 * 60)
            res.requests += 0 if page.from_cache else 1
        except (BudgetExceeded, ProviderNotConfigured):
            raise  # the lookup isn't finished: it's done again when there's budget
        except Exception as e:  # noqa: BLE001
            res.note += f" {url}: {e}"
            continue
        if not page.ok or PARKED.search(page.text[:20000]):
            continue
        if url in derived and not urlsplit(page.url or url).path.strip("/"):
            continue  # the guessed page redirects to the homepage: try the ad itself
        ats = detect_ats(url, page.text)
        # Only accept a page as "the careers page" when something says so (URL/link text, or its content):
        # otherwise a product page that happened to rank first becomes a bogus source.
        if candidates[url] > 0:
            says_so = True
        elif url in mapped:
            says_so = bool(HIRING.search(html_to_text(page.text)[:60000]))
        else:  # a guessed /karijere, /careers... that answers: the path itself says it's the careers page
            says_so = bool(CAREER_CONTENT.search(page.text))
        if says_so:
            res.careers_url = res.careers_url or url
        if ats:
            res.ats = ats
            res.careers_url = url
            res.note = (res.note + f" ATS {ats.ats} on careers page").strip()
            return res
        if job_postings(page.text):
            res.has_jsonld = True
        if candidates[url] >= 30:  # a real careers page without ATS → the agent learns it
            break
    par = listing_parent(res.careers_url or "")
    if par and home is not None and home.ok and sum(listing_parent(u) == par for u in candidates) >= 2:
        res.careers_url, res.has_jsonld = base, False  # no page lists the ads but the homepage, which links them all
        res.note = (res.note + " the homepage lists the ads").strip()
    if res.careers_url is None:
        res.note = (res.note + " no careers page found").strip()
    return res


# Sources switched off on purpose: a foreign company's page, a duplicate of another source, a site with no job list
# (that one has its own recheck: recheck_no_jobs). Discovery used to switch a starter-recipe one back on when it next
# looked at the company (every 30 days once none of its sources was on), with whatever it had been switched off for.
LEFT_OFF = ("disabled", "superseded", "no_jobs_page")


def _left_off(src: Source | None) -> bool:
    return src is not None and not src.enabled and src.health in LEFT_OFF


def apply_finder_result(company_id: int, result: FinderResult) -> str:
    """Create/refresh the source for a company. Returns what happened."""
    with session_scope() as s:
        company = s.get(Company, company_id)
        company.careers_checked_at = utcnow()
        if result.careers_url:
            company.careers_url = result.careers_url
        if result.ats:
            key = f"{result.ats.ats}:{result.ats.key_suffix}".lower()
            # A board another source already reads (a group's shared board, a company listed twice, a careers source
            # that learned it): scraping it again would only list every job twice, under two company names.
            target = board_target(result.ats.ats, result.ats.config, None)
            for o in s.scalars(select(Source).where(Source.enabled.is_(True), Source.kind.in_(("careers", "ats")))):
                same_source = o.key == key and o.company_id in (None, company.id)
                if target and not same_source and board_target(o.adapter, o.config, o.recipe) == target:
                    company.status = "active"
                    return f"already tracked by {o.key}"
            src = s.scalar(select(Source).where(Source.key == key))
            if _left_off(src):
                company.status = "active"
                return f"left switched off: {key} ({src.health})"
            if src is None:
                src = Source(key=key, next_run_at=utcnow())
                s.add(src)
            src.name, src.kind, src.adapter = f"{company.name} ({result.ats.ats})", "ats", result.ats.ats
            src.company_id, src.mode, src.priority, src.cadence_minutes = company.id, "hr", 60, 24 * 60
            src.config = {**result.ats.config, "company_name": company.name}
            src.enabled, src.health = True, "new"
            company.status = "active"
            # An ATS board supersedes the company's careers-page source that no agent has learned yet (no recipe, or only
            # the automatic starter one): it reads the same jobs, worse. Its postings close; the board lists them.
            for other in s.scalars(select(Source).where(Source.company_id == company.id, Source.adapter == "careers",
                                                        Source.enabled.is_(True))):
                if not other.recipe or not other.recipe_version:
                    retire_source(s, other, f"tracked via {key}")
            return f"ats:{result.ats.ats}"
        if result.careers_url:
            key = f"careers:{domain_of(company.website or result.careers_url)}"
            src = s.scalar(select(Source).where(Source.key == key))
            if _left_off(src):
                company.status = "active"
                return f"left switched off: {key} ({src.health})"
            if src is None:
                src = Source(key=key, name=f"{company.name} (careers page)", kind="careers", adapter="careers",
                             next_run_at=utcnow())
                s.add(src)
                s.flush()
            if not src.recipe or (src.recipe_version or 0) == 0:  # automatic starter recipes may be replaced
                src.name, src.kind, src.adapter = f"{company.name} (careers page)", "careers", "careers"
                src.company_id, src.mode, src.priority = company.id, "hr", 50
                src.cadence_minutes = cadence_for(company.relevance)
                src.config = {"careers_url": result.careers_url, "careers_candidates": result.candidates}
                src.recipe = starter_recipe(result)
                src.recipe_version = 0  # 0 = automatic starter recipe, not learned by the agent yet
                src.enabled, src.health, src.next_run_at = True, "ok", utcnow()
            company.status = "active"
            return f"tracking ({src.recipe['type']})"
        if result.website_mismatch:
            company.status = "harvested"  # website was a wrong guess: don't track until someone fixes it
        return "not_found"


def starter_recipe(result: FinderResult) -> dict:
    """Cheap tracking from day one, no agent session needed:
    JSON-LD job postings on the page → deterministic jsonld recipe; otherwise Haiku reads the page when it changes
    (rendered only if the plain page shows nothing). The Opus recipe agent steps in only if this finds nothing."""
    url = result.careers_url
    if result.has_jsonld:
        return {"type": "jsonld", "list_url": url, "render": False, "auto": True}
    return {"type": "llm_extract", "url": url, "render": False, "escalate": True, "auto": True}


def cadence_for(relevance: float | None) -> int:
    """Minutes between checks of a careers page: active hirers every 3 days, the rest weekly, small firms found only in a
    register (relevance below 0.4) every two weeks."""
    if relevance is None:
        return 7 * 24 * 60
    return 3 * 24 * 60 if relevance >= 0.6 else 7 * 24 * 60 if relevance >= 0.4 else 14 * 24 * 60


def start_pending_with_starter_recipes() -> int:
    """Careers pages still waiting for an agent session get a starter recipe now (tracked immediately)."""
    from jobradar.db.models import LLMTask

    n = 0
    with session_scope() as s:
        for src in s.scalars(select(Source).where(Source.adapter == "careers", Source.enabled.is_(True),
                                                  Source.recipe.is_(None), Source.health == "needs_learning")):
            url = (src.config or {}).get("careers_url") or (src.company.careers_url if src.company else None)
            if not url:
                continue
            src.recipe = starter_recipe(FinderResult(careers_url=url))
            src.recipe_version, src.health, src.next_run_at = 0, "ok", utcnow()
            src.cadence_minutes = cadence_for(src.company.relevance if src.company else None)
            for t in s.scalars(select(LLMTask).where(LLMTask.kind == "learn", LLMTask.ref_id == src.id,
                                                    LLMTask.status == "pending")):
                t.status = "done"
            n += 1
    return n
