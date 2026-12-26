"""Companies imported from big lists (Joberty's directory, the court register) — many aren't IT employers or are dead.

Flow, spread over days by the background job (`work_backlog`, paced by `discovery:` in config.yaml):
1. `import_candidates` stores new companies as status "candidate" with what the list says about them.
2. `triage_batch`: Haiku looks at ~30 candidates at once and keeps the ones that plausibly employ software developers
   in Croatia (status "active") and drops the rest (status "ignored", with the reason in notes).
3. `discover_batch`: kept companies get their careers page / ATS looked up (~2-3 proxy requests each). A website that
   doesn't answer at all marks the company dead (ignored).
All of it waits while jobs are waiting for Claude, so it never delays your matches.
"""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import func, select

from jobradar.db.models import Company, LLMTask, Source
from jobradar.db.session import session_scope
from jobradar.discovery.lists import Candidate, existing_match
from jobradar.fetch.ledger import Ledger
from jobradar.fetch.types import BudgetExceeded, ProviderNotConfigured
from jobradar.settings import config
from jobradar.util import domain_of, utcnow

log = logging.getLogger(__name__)

CANDIDATE = "candidate"
# "Infobip Croatia", "Endava Croatia (ex FIVE)", "IBM iX Hrvatska" are the companies we know as Infobip, Endava, IBM iX
_REGION = re.compile(r"\b(croatia|hrvatska|zagreb|hr|ex [a-z0-9 ]+)\b")
_SHARED_DOMAINS = re.compile(r"(^|\.)(linkedin|facebook|instagram|google|github|wixsite|wordpress|blogspot|joberty)\.", re.I)


def _match_key(norm: str) -> str:
    return re.sub(r"\s+", " ", _REGION.sub(" ", norm)).strip() or norm


def import_candidates(cands: list[Candidate], *, relevance) -> dict:
    """New companies become candidates; known ones get missing details filled in (a known one that was only seen on a
    board, never triaged, becomes a candidate too, so it gets triaged with this richer description)."""
    with session_scope() as s:
        companies = s.scalars(select(Company)).all()
        known = {c.norm_name: c.id for c in companies}
        known.update({_match_key(c.norm_name): c.id for c in companies if _match_key(c.norm_name) not in known})
        by_domain = {c.domain: c.id for c in companies if c.domain and not _SHARED_DOMAINS.search(c.domain)}
    new, updated, seen_norms = 0, 0, set()
    with session_scope() as s:
        for c in cands:
            norm, dom = c.norm, domain_of(c.website)
            if not norm or norm in seen_norms:
                continue
            seen_norms.add(norm)
            cid = existing_match(norm, known) or existing_match(_match_key(norm), known)
            if cid is None and dom and not _SHARED_DOMAINS.search(dom):
                cid = by_domain.get(dom)
            profile = {k: v for k, v in c.notes.items() if v not in (None, "", [])}
            if cid is None:
                s.add(Company(name=c.name, norm_name=norm, status=CANDIDATE, website=c.website, domain=dom, city=c.city,
                              size=profile.get("size"), industry=profile.get("industry"), relevance=relevance(c),
                              discovered_via=f"list:{c.origin}", notes=json.dumps({c.origin: profile}, ensure_ascii=False)))
                new += 1
                known[norm] = -1  # same company twice in one import
                continue
            if cid < 0:
                continue
            co = s.get(Company, cid)
            co.website = co.website or c.website
            co.domain = co.domain or dom
            co.city, co.size, co.industry = co.city or c.city, co.size or profile.get("size"), co.industry or profile.get("industry")
            co.relevance = max(co.relevance or 0, relevance(c))
            if co.status == "harvested":
                co.status = CANDIDATE
                co.notes = json.dumps({c.origin: profile, "before": co.notes}, ensure_ascii=False) if co.notes else \
                    json.dumps({c.origin: profile}, ensure_ascii=False)
            updated += 1
    return {"listed": len(cands), "new_candidates": new, "already_known": updated}


# ------------------------------------------------------------------ triage
TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {"type": "object", "properties": {
        "key": {"type": "string"},
        "track": {"type": "boolean"},
        "reason": {"type": "string"},
        "website": {"type": ["string", "null"]},
    }, "required": ["key", "track", "reason", "website"], "additionalProperties": False}}},
    "required": ["results"], "additionalProperties": False,
}
TRIAGE_SYSTEM = """You triage companies for a software developer looking for a job in Croatia.
For each company set track:
- true if it plausibly employs software developers or other IT engineers in Croatia and is still operating: software
  and product companies, IT services and consultancies, agencies or studios that build software, game studios, IT
  departments of banks, telecoms and large firms, IT recruitment agencies that advertise developer jobs in Croatia.
- false if: it has no office or staff in Croatia; it does not build or run software itself (retail, construction,
  accounting, hardware or licence resale, marketing or design without development, ...); it is known to have closed or
  to have been absorbed into another company (name it in the reason); it is an international group headquartered
  abroad that is listed with its global corporate website (siemens.com, atos.net, letsdeel.com, ...): its Croatian
  jobs already arrive through LinkedIn and the Croatian job boards, and its own careers site lists thousands of jobs
  worldwide. Such a group is fine when the website is its Croatian company's own site (usually a .hr domain).
When the information is thin but nothing speaks against it, choose true: a later step checks the website.
reason: at most 12 words. website: the official website only when the given one is missing or clearly wrong and you
know the right one with confidence; otherwise null. Never invent domains."""


def _describe(c: Company) -> str:
    try:
        notes = json.loads(c.notes or "{}")
    except ValueError:
        notes = {"notes": c.notes}
    prof: dict = {}
    for v in notes.values():
        if isinstance(v, dict):
            prof.update(v)
    guessed = " (guessed from its registered e-mail domain)" if prof.get("website_from") == "email" else ""
    parts = [c.name, f"web: {c.website or 'unknown'}{guessed if c.website else ''}"]
    if c.industry or prof.get("industry"):
        parts.append(f"industry: {c.industry or prof.get('industry')}")
    if prof.get("nkd") or prof.get("activity"):
        parts.append(f"registered activity: {prof.get('nkd', '')} {prof.get('activity', '')}".strip())
    if prof.get("founded"):
        parts.append(f"founded {prof['founded'][:4]}")
    if prof.get("foreign_branch"):
        parts.append("Croatian branch of a foreign company")
    if c.size or prof.get("size"):
        parts.append(f"size: {c.size or prof.get('size')}")
    if prof.get("offices"):
        parts.append(f"offices: {', '.join(prof['offices'][:6])}")
    elif c.city:
        parts.append(f"city: {c.city}")
    if prof.get("jobs") or prof.get("reviews"):
        parts.append(f"{prof.get('jobs', 0)} open jobs and {prof.get('reviews', 0)} reviews on Joberty")
    if prof.get("about"):
        parts.append(f"about: {prof['about'][:300]}")
    return " | ".join(parts)


def triage_batch(*, size: int = 30) -> dict:
    """One Haiku call over the next `size` candidates. Raises ClaudeDeferred when the plan window is nearly used up."""
    from jobradar.agent.runner import run_claude

    with session_scope() as s:
        todo = s.scalars(select(Company).where(Company.status == CANDIDATE)
                         .order_by(Company.relevance.desc().nulls_last(), Company.id).limit(size)).all()
        lines = {f"c{c.id}": _describe(c) for c in todo}
    if not lines:
        return {"triaged": 0}
    res = run_claude("Companies:\n" + "\n".join(f"- key {k}: {v}" for k, v in lines.items()), kind="discover",
                     model=config().claude.triage_model, effort="low", max_turns=3, schema=TRIAGE_SCHEMA,
                     system=TRIAGE_SYSTEM)
    kept, dropped = 0, 0
    with session_scope() as s:
        for r in (res.data or {}).get("results", []):
            if r.get("key") not in lines:
                continue
            co = s.get(Company, int(r["key"][1:]))
            if co is None or co.status != CANDIDATE:
                continue
            site = (r.get("website") or "").strip()
            if site.startswith("http") and domain_of(site):
                co.website, co.domain = site, domain_of(site)
            co.notes = _note(co.notes, "triage", f"{'keep' if r['track'] else 'drop'}: {r.get('reason', '')}"[:200])
            if r["track"] and co.website:
                co.status = "active"
                kept += 1
            elif r["track"]:
                co.status = "harvested"  # keep, but nothing to look up without a website (board posts still match it)
                kept += 1
            else:
                co.status = "ignored"
                dropped += 1
    return {"triaged": kept + dropped, "kept": kept, "dropped": dropped}


def _note(notes: str | None, key: str, value: str | int) -> str:
    try:
        data = json.loads(notes) if notes else {}
        if not isinstance(data, dict):
            data = {"notes": notes}
    except ValueError:
        data = {"notes": notes}
    data[key] = value
    return json.dumps(data, ensure_ascii=False)


# ------------------------------------------------------------------ careers-page lookups
LOOKUP_TRIES = 3  # a company whose lookup keeps raising is given up after this many ticks
LOOKUP_PRIORITY = 40  # the finder's requests: below the boards, so they stop at the soft budget limit
SKIPPED = "skipped"  # a lookup our own budget stopped: not counted, not given up, tried again later


def discover_batch(*, limit: int, workers: int = 5, router=None) -> list[tuple[str, str]]:
    """Look up the careers page of kept companies that were never checked (list imports first, by relevance)."""
    from jobradar.discovery.finder import apply_finder_result, find_careers
    from jobradar.fetch.router import default_router

    router = router or default_router()
    with session_scope() as s:
        tracked = set(s.scalars(select(Source.company_id).where(Source.company_id.is_not(None), Source.enabled.is_(True))))
        todo = [(c.id, c.name, c.website, c.relevance, '"website_from": "email"' in (c.notes or "")) for c in s.scalars(
            select(Company).where(Company.status == "active", Company.website.is_not(None), Company.careers_checked_at.is_(None))
            .order_by(Company.relevance.desc().nulls_last(), Company.id).limit(limit * 3)) if c.id not in tracked][:limit]

    def one(item: tuple[int, str, str, float | None, bool]) -> tuple[str, str]:
        cid, name, website, relevance, from_email = item
        small = relevance is not None and relevance < 0.4
        try:
            # Small firms from the register: a careers page they have is linked from the homepage, so 1 request, no
            # Firecrawl site map, no guessed paths. A website taken from a registered e-mail address may be the
            # accountant's: the homepage has to mention the company.
            res = find_careers(website, router, use_firecrawl_map=not small, guess_paths=not small,
                               expect_name=name if from_email else None)
            what = apply_finder_result(cid, res)
        except (BudgetExceeded, ProviderNotConfigured) as e:  # ours, not the company's: it stays in the queue
            return name, f"{SKIPPED}: {e}"
        except Exception as e:  # noqa: BLE001 - one company must never stop the batch
            log.warning("discovery %s failed: %s", name, e)
            return name, _lookup_failed(cid, e)
        if what == "not_found" and "site unreachable" in res.note and _looks_dead(res.note):
            with session_scope() as s:
                co = s.get(Company, cid)
                co.status = "ignored"
                co.notes = _note(co.notes, "dead", f"website unreachable {utcnow():%Y-%m-%d}: {res.note[:120]}")
            what = "dead (website unreachable)"
        return name, what

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        return list(pool.map(one, todo))


def _lookup_failed(cid: int, e: Exception) -> str:
    """Count a lookup that raised. After LOOKUP_TRIES the company leaves the queue (careers_checked_at is set, the
    error is in its notes): it heads the queue by relevance, so retrying it forever takes a slot in every tick."""
    with session_scope() as s:
        co = s.get(Company, cid)
        try:
            tries = int(json.loads(co.notes or "{}").get("lookup_failures", 0)) + 1
        except (ValueError, TypeError, AttributeError):
            tries = 1
        co.notes = _note(co.notes, "lookup_failures", tries)
        co.notes = _note(co.notes, "lookup_error", f"{utcnow():%Y-%m-%d} {type(e).__name__}: {e}"[:200])
        if tries < LOOKUP_TRIES:
            return f"error: {type(e).__name__}"
        co.careers_checked_at = utcnow()
        return f"error: {type(e).__name__} (gave up after {tries} tries)"


def _looks_dead(note: str) -> bool:
    """A domain that no longer resolves or refuses connections; not a proxy hiccup or our own budget limit."""
    n = note.lower()
    if "budget" in n or "429" in n or "timeout" in n or "timed out" in n:
        return False
    return any(k in n for k in ("name or service not known", "nodename", "getaddrinfo", "dns", "nxdomain",
                                "could not resolve", "connection refused", "err_name_not_resolved", "no such host",
                                "certificate has expired"))


# ------------------------------------------------------------------ pacing (called from the scheduler tick)
def backlog_counts() -> dict:
    with session_scope() as s:
        tracked = select(Source.company_id).where(Source.company_id.is_not(None), Source.enabled.is_(True))
        return {
            "candidates": s.scalar(select(func.count()).select_from(Company).where(Company.status == CANDIDATE)),
            "to_look_up": s.scalar(select(func.count()).select_from(Company).where(
                Company.status == "active", Company.website.is_not(None), Company.careers_checked_at.is_(None),
                Company.id.notin_(tracked))),
        }


def work_backlog(*, use_claude: bool = True, triage_per_tick: int = 1, lookups_per_tick: int = 5) -> dict | None:
    """A little triage and a few careers-page lookups, within the day's allowance. Skipped while jobs wait for Claude."""
    from jobradar.agent.runner import ClaudeDeferred
    from jobradar.pipeline.notify import get_state, set_state

    cfg = config().discovery
    counts = backlog_counts()
    if not counts["candidates"] and not counts["to_look_up"]:
        return None
    with session_scope() as s:
        if s.scalar(select(func.count()).select_from(LLMTask).where(LLMTask.status.in_(("pending", "running")),
                                                                    LLMTask.kind.in_(("triage", "rating")))):
            return {"waiting": "jobs are waiting for Claude"}
        day = f"{utcnow():%Y-%m-%d}"
        state = get_state(s, "discovery_backlog")
        if state.get("day") != day:
            state = {"day": day, "triage_batches": 0, "lookups": 0}
    out: dict = {}
    try:
        while use_claude and counts["candidates"] and state["triage_batches"] < cfg.triage_batches_per_day \
                and out.get("batches", 0) < triage_per_tick:
            r = triage_batch()
            state["triage_batches"] += 1
            out["batches"] = out.get("batches", 0) + 1
            for k in ("kept", "dropped"):
                out[k] = out.get(k, 0) + r.get(k, 0)
            if not r.get("triaged"):
                break
    except ClaudeDeferred as e:
        out["triage"] = f"deferred: {e}"
    room = min(lookups_per_tick, cfg.companies_per_day - state["lookups"])
    if room > 0:
        try:  # lookups pause while BrightData is past its soft limit (they're low priority): the rest is for jobs
            Ledger(config()).ensure("brightdata", 1.0, LOOKUP_PRIORITY)
        except BudgetExceeded as e:
            out["looked_up"] = f"paused: {e}"
        else:
            done = discover_batch(limit=room)
            state["lookups"] += sum(1 for _, what in done if not what.startswith(SKIPPED))
            out["looked_up"] = done
    with session_scope() as s:
        set_state(s, "discovery_backlog", state)
    return out or None
