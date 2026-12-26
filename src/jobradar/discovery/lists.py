"""Import companies from public lists of Croatian IT companies.

Built-in lists (fetched through the router):
  itjobscroatia   https://itjobscroatia.com/companies — IT employers registered on an IT job board (profiles have websites)
  ictbusiness     ICTbusiness TOP 100 ICT companies by 2021 revenue
  whoiswho        WHOISWHOINIT HR TOP TECH 1000 by 2017 revenue (old data: only firms with >= N employees are imported)

Lists without websites get them guessed by Haiku; a guess is kept only if the homepage mentions the company.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from rapidfuzz import fuzz
from selectolax.lexbor import LexborHTMLParser
from sqlalchemy import select

from jobradar.db.models import Company
from jobradar.db.session import session_scope
from jobradar.util import clean_text, domain_of, join_url, norm_company, strip_accents, utcnow

log = logging.getLogger(__name__)

LISTS = {
    "itjobscroatia": "https://itjobscroatia.com/companies",
    "ictbusiness": "https://www.ictbusiness.info/poslovanje/top-100-ict-tvrtki-prema-prihodima-2",
    "whoiswho": "https://www.whoiswhoinit.com/hr/novosti/26-top-1000-hrvatskih-visoko-tehnoloskih-tvrtki",
}
SOFTWARE_NKD = {"5821", "5829", "6201", "6202", "6203", "6209", "6311", "6312", "6110", "6120", "6130", "6190", "2620", "2630"}
# Renamed/rebranded companies that appear under old names in older lists.
ALIASES = {"vipnet": "a1 hrvatska", "tele2": "telemach hrvatska", "ht": "hrvatski telekom", "ht d": "hrvatski telekom",
           "optima telekom": "ot optima telekom"}


@dataclass
class Candidate:
    name: str
    origin: str
    city: str | None = None
    website: str | None = None
    profile_url: str | None = None
    employees: int | None = None
    open_ads: int = 0
    rank: int | None = None
    notes: dict = field(default_factory=dict)

    @property
    def norm(self) -> str:
        n = norm_company(self.name)
        return ALIASES.get(n, n)

    @property
    def relevance(self) -> float:
        """0..1 — how likely this company regularly hires developers (drives cadence + learning priority)."""
        score = 0.4
        if self.origin == "itjobscroatia":
            score = 0.6 + min(0.3, 0.1 * self.open_ads)
        elif self.origin == "ictbusiness":
            score = 0.7 if (self.rank or 100) <= 50 else 0.6
        elif self.employees:
            score = 0.5 if self.employees >= 50 else 0.4
        return round(score, 2)


def _title_name(raw: str) -> str:
    """'MERCURY PROCESSING SERVICES INTERNATIONAL D.O.O.' → 'Mercury Processing Services International d.o.o.'"""
    s = clean_text(raw)
    if s.isupper():
        s = " ".join(w if len(w) <= 3 and w.isalpha() and w not in ("ICT", "SEE") else w.capitalize() for w in s.split())
        s = re.sub(r"\bD\.O\.O\.|\bd\.o\.o\.", "d.o.o.", s, flags=re.I)
        s = re.sub(r"\bD\.D\.", "d.d.", s, flags=re.I)
    return s


def parse_itjobscroatia(html: str, base: str = LISTS["itjobscroatia"]) -> list[Candidate]:
    out = []
    for a in LexborHTMLParser(html).css("a.company"):
        name = clean_text((a.css_first("h3").text() if a.css_first("h3") else a.attributes.get("title")) or "")
        addr = clean_text(a.css_first("h5").text()) if a.css_first("h5") else ""
        ads = re.search(r"(\d+)\s*oglas", a.text() or "")
        if name:
            out.append(Candidate(name=name, origin="itjobscroatia", city=addr.split(",")[-2].strip() if addr.count(",") >= 2 else None,
                                 profile_url=urljoin(base, a.attributes.get("href") or ""), open_ads=int(ads.group(1)) if ads else 0,
                                 notes={"address": addr}))
    return out


def itjobscroatia_website(profile_html: str, profile_url: str) -> str | None:
    for a in LexborHTMLParser(profile_html).css("a[href]"):
        href = join_url(profile_url, a.attributes.get("href") or "")
        if href is None:
            continue
        d = domain_of(href) or ""
        if href.startswith("http") and d and not re.search(
                r"itjobscroatia|linkedin|facebook|instagram|twitter|x\.com|youtube|google|apple|tiktok|glassdoor", d):
            return href.split("#")[0]
    return None


def parse_ictbusiness(html: str) -> list[Candidate]:
    seen, out = set(), []
    for tr in LexborHTMLParser(html).css("tr"):
        cells = [clean_text(td.text(separator=" ")) for td in tr.css("td")]
        if len(cells) >= 4 and re.match(r"^\d+\.?$", cells[0] or "") and cells[1] and cells[1] not in seen:
            seen.add(cells[1])
            out.append(Candidate(name=cells[1], origin="ictbusiness", rank=int(cells[0].rstrip(".")),
                                 notes={"revenue_2021": cells[3]}))
    return out


def parse_whoiswho(html: str, *, min_employees: int = 15) -> list[Candidate]:
    out = []
    for tr in LexborHTMLParser(html).css("tr"):
        c = [clean_text(td.text(separator=" ")) for td in tr.css("td")]
        if len(c) < 7 or not c[3].isdigit():
            continue
        emp = int(re.sub(r"[^\d]", "", c[5]) or 0)
        if emp < min_employees or c[3] not in SOFTWARE_NKD:
            continue
        out.append(Candidate(name=_title_name(c[1]), origin="whoiswho", city=c[2].title() or None, employees=emp,
                             notes={"nkd": c[3], "activity": c[4], "employees_2017": emp}))
    return out


def collect(router, *, min_employees: int = 15, only: tuple[str, ...] | None = None) -> list[Candidate]:
    cands: list[Candidate] = []
    for key, url in LISTS.items():
        if only and key not in only:
            continue
        html = router.get(url, purpose="discovery:list", priority=40, cache_ttl_minutes=24 * 60).text
        parsed = {"itjobscroatia": parse_itjobscroatia, "ictbusiness": parse_ictbusiness,
                  "whoiswho": lambda h: parse_whoiswho(h, min_employees=min_employees)}[key](html)
        log.info("list %s: %d companies", key, len(parsed))
        cands += parsed
    # merge duplicates across lists (keep the richest record)
    merged: dict[str, Candidate] = {}
    for c in cands:
        if not c.norm:
            continue
        cur = merged.get(c.norm)
        if cur is None or c.relevance > cur.relevance:
            if cur is not None:
                c.website = c.website or cur.website
                c.profile_url = c.profile_url or cur.profile_url
            merged[c.norm] = c
    return list(merged.values())


def existing_match(norm: str, known: dict[str, int]) -> int | None:
    if norm in known:
        return known[norm]
    if len(norm) >= 5:
        for k, cid in known.items():
            if len(k) >= 5 and fuzz.ratio(norm, k) >= 93:
                return cid
    return None


def homepage_mentions(html: str, name: str) -> bool:
    """Cheap sanity check that a guessed website belongs to the company."""
    text = strip_accents(html).lower()
    tokens = [t for t in norm_company(name).split() if len(t) >= 3 and t not in GENERIC]
    return any(t in text for t in tokens[:2]) if tokens else True


DIRECTORIES = re.compile(
    r"companywall|emis\.com|poslovna\.hr|fininfo|bisnode|dnb\.com|linkedin|facebook|instagram|wikipedia|contactout|"
    r"findlps|crunchbase|mojposao|posao\.hr|joberty|glassdoor|zoominfo|kompass|infobel|europages|clutch\.co|"
    r"itjobscroatia|whoiswhoinit|ictbusiness|lider\.media|poslovni\.hr|index\.hr|jutarnji|vecernji|tportal|"
    r"rocketreach|apollo\.io|dun|opencorporates|sudreg|registar|bizi\.hr|tvrtke\.|imenik|youtube|twitter|x\.com|"
    r"gov\.hr|fina\.hr|infobiz|sec\.gov|wikimedia|github\.com|medium\.com", re.I)
# Words too generic to prove a domain belongs to a company ("Data d.o.o." must not match data.gov.hr).
GENERIC = {"data", "info", "soft", "software", "net", "tel", "tech", "web", "cloud", "digital", "sistemi", "sustavi",
           "systems", "system", "group", "grupa", "solutions", "services", "consulting", "media", "it", "ict", "com",
           "computer", "computers", "informatika", "inzenjering", "engineering", "telekom", "network", "global"}


def _domain_matches(domain: str, name: str) -> bool:
    label = re.sub(r"^www\.", "", domain).split(".")[0].replace("-", "")
    tokens = [t for t in norm_company(name).split() if len(t) >= 3 and t not in GENERIC]
    joined = norm_company(name).replace(" ", "")
    if not label or label in GENERIC:
        return False
    return any(t in label for t in tokens) or (len(label) >= 5 and label in joined)


def search_website(name: str, city: str | None, router) -> str | None:
    """First non-directory search result whose domain resembles the company name (DuckDuckGo HTML via the proxy)."""
    import html as htmllib
    from urllib.parse import quote_plus, unquote

    q = f"{re.sub(r'(?i)\b(d\.?o\.?o\.?|d\.?d\.?)', '', name).strip()} {city or 'Hrvatska'}"
    res = router.get(f"https://html.duckduckgo.com/html/?q={quote_plus(q)}", purpose="discovery:search", priority=40,
                     cache_ttl_minutes=30 * 24 * 60)
    for href in re.findall(r'class="result__a"[^>]*href="([^"]+)"', res.text)[:8]:
        m = re.search(r"uddg=([^&]+)", href)
        url = unquote(m.group(1)) if m else htmllib.unescape(href)
        d = domain_of(url) or ""
        if url.startswith("http") and d and not DIRECTORIES.search(d) and _domain_matches(d, name):
            return f"https://{d}"
    return None


def fill_missing_websites(router, *, workers: int = 8) -> list[int]:
    """List-imported companies without a website: look them up by search; returns ids now ready for discovery."""
    from concurrent.futures import ThreadPoolExecutor

    with session_scope() as s:
        todo = [(c.id, c.name, c.city) for c in s.scalars(select(Company).where(
            Company.discovered_via.like("list:%"), Company.website.is_(None), Company.status == "harvested"))]

    def one(item):
        cid, name, city = item
        try:
            return cid, search_website(name, city, router)
        except Exception as e:  # noqa: BLE001
            log.info("search %s failed: %s", name, e)
            return cid, None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        found = [x for x in pool.map(one, todo) if x[1]]
    ids = []
    with session_scope() as s:
        for cid, site in found:
            co = s.get(Company, cid)
            co.website, co.domain, co.status = site, domain_of(site), "active"
            co.notes = ((co.notes or "") + " website_guessed(search)")[:500]
            ids.append(cid)
    log.info("websites found by search: %d of %d", len(ids), len(todo))
    return ids


GUESS_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {"type": "object", "properties": {
        "key": {"type": "string"}, "website": {"type": ["string", "null"]}},
        "required": ["key", "website"], "additionalProperties": False}}},
    "required": ["results"], "additionalProperties": False,
}


def guess_websites(cands: list[Candidate], batch: int = 60) -> int:
    from jobradar.agent.runner import run_claude
    from jobradar.settings import config

    n = 0
    for i in range(0, len(cands), batch):
        chunk = cands[i:i + batch]
        lines = "\n".join(f"- key k{j}: {c.name} ({c.city or 'Croatia'}; {c.notes.get('activity') or 'ICT company'})"
                          for j, c in enumerate(chunk))
        res = run_claude(f"Croatian companies:\n{lines}", kind="discover", model=config().claude.triage_model,
                         effort="low", max_turns=3, schema=GUESS_SCHEMA,
                         system="Give each company's official website (https://...) only if you know it with confidence; "
                                "otherwise null. Never invent domains. Prefer the Croatian site of international groups.")
        for r in (res.data or {}).get("results", []):
            try:
                c = chunk[int(str(r.get("key", "k-1"))[1:])]
            except (ValueError, IndexError):
                continue
            if r.get("website"):
                c.website = r["website"]
                c.notes["website_guessed"] = True
                n += 1
    return n


def import_lists(router, *, min_employees: int = 15, only: tuple[str, ...] | None = None,
                 use_claude: bool = True) -> dict:
    """Fetch the lists, add new companies (status active) and return their ids for discovery."""
    cands = collect(router, min_employees=min_employees, only=only)
    with session_scope() as s:
        known = {c.norm_name: c.id for c in s.scalars(select(Company))}
    new = [c for c in cands if existing_match(c.norm, known) is None]
    already = len(cands) - len(new)
    # websites: itjobscroatia profiles first (1 request each, in parallel), Haiku guesses for the rest
    from concurrent.futures import ThreadPoolExecutor

    def profile_site(c: Candidate) -> None:
        try:
            prof = router.get(c.profile_url, purpose="discovery:list", priority=40, cache_ttl_minutes=7 * 24 * 60)
            c.website = itjobscroatia_website(prof.text, c.profile_url)
        except Exception as e:  # noqa: BLE001
            log.info("profile %s failed: %s", c.profile_url, e)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(profile_site, [c for c in new if c.profile_url and not c.website]))
    from concurrent.futures import ThreadPoolExecutor as _TP

    def _search(c: Candidate) -> None:
        try:
            site = search_website(c.name, c.city, router)
        except Exception:  # noqa: BLE001
            site = None
        if site:
            c.website = site
            c.notes["website_guessed"] = True

    with _TP(max_workers=8) as pool:
        list(pool.map(_search, [c for c in new if not c.website]))
    guessed = sum(1 for c in new if c.notes.get("website_guessed"))
    if use_claude and any(not c.website for c in new):
        guessed += guess_websites([c for c in new if not c.website])
    ids: list[int] = []
    rows: list[tuple[str, str | None, str]] = []
    with session_scope() as s:
        for c in new:
            co = Company(name=c.name, norm_name=c.norm, status="active" if c.website else "harvested",
                         website=c.website, domain=domain_of(c.website), city=c.city, relevance=c.relevance,
                         discovered_via=f"list:{c.origin}", notes=str({k: v for k, v in c.notes.items() if k != 'address'})[:500])
            s.add(co)
            s.flush()
            if c.website:
                ids.append(co.id)
            rows.append((c.name, c.website, c.origin))
        # existing companies seen on a list: raise their relevance, so they're learned/checked sooner
        for c in cands:
            cid = existing_match(c.norm, known)
            if cid is not None:
                co = s.get(Company, cid)
                co.relevance = max(co.relevance or 0, c.relevance)
                if co.status == "harvested" and co.website:
                    co.status = "active"
                    ids.append(co.id)
    return {"candidates": len(cands), "already_known": already, "new": len(new), "websites_guessed": guessed,
            "to_discover": ids, "at": utcnow().isoformat()}
