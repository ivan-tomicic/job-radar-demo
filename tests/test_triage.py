from __future__ import annotations

import json

from sqlalchemy import select

from conftest import FakeRouter
from jobradar.db.models import Company, LLMTask
from jobradar.discovery import triage
from jobradar.discovery.joberty import collect_joberty, employees_floor, joberty_relevance


class _Res:
    def __init__(self, data):
        self.data = data


def test_joberty_directory_parses_into_candidates():
    router = FakeRouter({r"backend\.joberty\.com/api/v1/companies/all": "joberty/companies_page0.json"})
    cands = collect_joberty(router)
    assert "search=croatia" in router.calls[0] and "pageSize=15" in router.calls[0], "unfiltered, it lists ~11,000"
    by = {c.name: c for c in cands}
    span = by["Span"]
    assert span.city == "Zagreb" and span.website == "https://www.span.eu" and span.employees == 501
    assert span.notes["industry"] == "IT Services" and span.open_ads == 3 and joberty_relevance(span) == 0.6
    assert by["Happening"].website is None, "a link shortener is no website"
    assert employees_floor("1000+") == 1000 and employees_floor(None) is None


def test_import_triage_and_pacing(db, monkeypatch):
    from jobradar.discovery.lists import Candidate

    with db.session_scope() as s:
        s.add(Company(name="Infobip", norm_name="infobip", status="active", website="https://www.infobip.com",
                      domain="infobip.com"))
        s.add(Company(name="Span d.o.o.", norm_name="span", status="harvested"))
    cands = [
        Candidate(name="Infobip Croatia", origin="joberty", website="https://www.infobip.com", notes={"industry": "IT"}),
        Candidate(name="Span", origin="joberty", website="https://www.span.eu", notes={"industry": "IT Services"}),
        Candidate(name="Acme Soft", origin="joberty", website="https://acme.hr", notes={"industry": "Software"}),
        Candidate(name="Beton Gradnja", origin="joberty", website="https://beton.hr", notes={"industry": "Construction"}),
        Candidate(name="No Site Labs", origin="joberty", notes={"industry": "IT Services"}),
    ]
    out = triage.import_candidates(cands, relevance=lambda c: 0.45)
    assert out == {"listed": 5, "new_candidates": 3, "already_known": 2}
    with db.session_scope() as s:
        assert s.scalar(select(Company.status).where(Company.norm_name == "infobip")) == "active", "tracked stays tracked"
        span = s.scalar(select(Company).where(Company.norm_name == "span"))
        assert span.status == "candidate" and span.website == "https://www.span.eu", "board-only company gets triaged"

    seen = []

    def fake_claude(prompt, **kw):
        seen.append(prompt)
        keys = {line.split(":")[0].split()[-1]: line for line in prompt.splitlines() if line.startswith("- key")}
        return _Res({"results": [{"key": k, "track": "Beton" not in line, "reason": "test", "website": None}
                                 for k, line in keys.items()]})

    monkeypatch.setattr("jobradar.agent.runner.run_claude", fake_claude)
    # jobs waiting for Claude come first: the backlog waits
    with db.session_scope() as s:
        s.add(LLMTask(kind="triage", ref_id=1, status="pending"))
    assert triage.work_backlog() == {"waiting": "jobs are waiting for Claude"} and not seen
    with db.session_scope() as s:
        s.query(LLMTask).delete()

    looked_up = []
    monkeypatch.setattr(triage, "discover_batch", lambda limit: looked_up.append(limit) or [("x", "not_found")] * limit)
    out = triage.work_backlog()
    assert out["kept"] == 3 and out["dropped"] == 1 and "industry: Construction" in seen[0]
    with db.session_scope() as s:
        st = {c.name: c.status for c in s.scalars(select(Company))}
        beton = s.scalar(select(Company).where(Company.name == "Beton Gradnja"))
        assert json.loads(beton.notes)["triage"] == "drop: test"
    assert st["Beton Gradnja"] == "ignored" and st["Acme Soft"] == "active" and st["Span d.o.o."] == "active"
    assert st["No Site Labs"] == "harvested", "kept, but nothing to look up without a website"
    assert looked_up == [5], "a few careers-page lookups per tick"

    from jobradar.settings import config

    monkeypatch.setattr(config().discovery, "companies_per_day", 7)
    triage.work_backlog()
    assert looked_up == [5, 2], "the day's allowance is shared across ticks"


def test_a_homepage_typo_doesnt_stop_a_lookup_and_one_that_keeps_failing_leaves_the_queue(db, monkeypatch):
    from jobradar.careers.cleaner import links

    # A typo'd link on a homepage (as on a real one: "http://www.<photographer>.hr]") made urljoin raise
    home = '<a href="http://www.photographer.hr]">Photos</a> <a href="/karijere">Karijere</a>'
    assert [lk["href"] for lk in links(home, "https://typo.hr")] == ["https://typo.hr/karijere"]
    with db.session_scope() as s:
        s.add(Company(name="Typo d.o.o.", norm_name="typo", status="active", website="https://typo.hr",
                      domain="typo.hr", relevance=0.35))
        s.add(Company(name="Broken d.o.o.", norm_name="broken", status="active", website="https://broken.hr",
                      domain="broken.hr", relevance=0.3))
    router = FakeRouter({r"typo\.hr/?$": lambda u: home, r"typo\.hr/karijere": lambda u: "<h1>Karijere</h1>"})
    import jobradar.discovery.finder as finder

    find = finder.find_careers

    def find_or_fail(website, r, **kw):  # a lookup that raises every time, whatever the reason
        if "broken" in website:
            raise ValueError("Invalid IPv6 URL")
        return find(website, r, **kw)

    monkeypatch.setattr(finder, "find_careers", find_or_fail)  # imported at call time: patched at its home
    first = dict(triage.discover_batch(limit=5, router=router))
    assert not first["Typo d.o.o."].startswith("error"), first
    assert first["Broken d.o.o."] == "error: ValueError"
    assert dict(triage.discover_batch(limit=5, router=router)) == {"Broken d.o.o.": "error: ValueError"}
    assert triage.backlog_counts()["to_look_up"] == 1, "still queued after two failures"
    assert dict(triage.discover_batch(limit=5, router=router)) == {
        "Broken d.o.o.": "error: ValueError (gave up after 3 tries)"}
    assert triage.backlog_counts()["to_look_up"] == 0, "the third failure takes it out of the queue"
    assert triage.discover_batch(limit=5, router=router) == []
    with db.session_scope() as s:
        notes = json.loads(s.scalar(select(Company.notes).where(Company.norm_name == "broken")))
    assert notes["lookup_failures"] == 3 and notes["lookup_error"].endswith("ValueError: Invalid IPv6 URL")


def test_dead_website_detection():
    assert triage._looks_dead("homepage failed: brightdata error 502: could not resolve host acme.hr site unreachable")
    assert not triage._looks_dead("homepage failed: BudgetExceeded: brightdata soft budget reached site unreachable")
    assert not triage._looks_dead("homepage failed: ReadTimeout: timed out site unreachable")


def _register_router() -> FakeRouter:
    """A tiny court register, rows shaped as the live API serves them."""
    nkd = [{"id": 1, "sifra": "62.01", "verzija": "NKD 2007", "puni_naziv": "Računalno programiranje"},
           {"id": 2, "sifra": "62.1", "verzija": "NKD 2002", "puni_naziv": "Zračni prijevoz"},
           {"id": 3, "sifra": "72.20", "verzija": "NKD 2002", "puni_naziv": "Savjetovanje i programska oprema"},
           {"id": 4, "sifra": "47.11", "verzija": "NKD 2007", "puni_naziv": "Trgovina"},
           {"id": 5, "sifra": "62.100", "verzija": "NKD 2025", "puni_naziv": "Računalno programiranje"},
           {"id": 6, "sifra": "62.01", "verzija": "NKD 1994", "puni_naziv": "Zračni prijevoz"},
           {"id": 7, "sifra": "63.12", "verzija": "NKD 2007", "puni_naziv": "Internetski portali"}]
    # as the API serves them: postupak 1 = no proceedings, glavna_djelatnost a bare current code (6201 = 62.01)
    subjects = [
        {"mbs": 10, "status": 1, "postupak": 1, "glavna_djelatnost": 6201, "datum_osnivanja": "2015-03-01T00:00:00"},
        {"mbs": 11, "status": 1, "postupak": 1},                                    # air transport (2002 table)
        {"mbs": 12, "status": 1, "postupak": 1, "datum_osnivanja": "2024-01-01"},   # main activity from its table
        {"mbs": 13, "status": 1, "postupak": 1, "glavna_djelatnost": 4711},         # retail
        {"mbs": 14, "status": 1, "postupak": 1, "glavna_djelatnost": 6201, "likvidacijska_masa": 1},  # liquidation
        {"mbs": 15, "status": 1, "postupak": 1, "glavna_djelatnost": 6201},         # gmail only
        {"mbs": 16, "status": 1, "postupak": 1},                                    # accountant's domain
        {"mbs": 17, "status": 1, "postupak": 1, "glavna_djelatnost": 6312},         # accountant's domain
        {"mbs": 18, "status": 1, "postupak": 2, "glavna_djelatnost": 6201},         # bankrupt
        {"mbs": 19, "status": 1, "postupak": 4, "glavna_djelatnost": 1072, "ino_podruznica": 1},  # IT by its table
        {"mbs": 20, "status": 1, "postupak": 1, "glavna_djelatnost": 7220},         # 72 is R&D since NKD 2007
        {"mbs": 21, "status": 1, "postupak": 1},                                    # NKD 1994 62 is air transport too
        {"mbs": 22, "status": 1, "postupak": 1, "glavna_djelatnost": 620},          # 06.20 natural gas, not 62.0
    ]
    primary = [{"mbs": 11, "nacionalna_klasifikacija_djelatnosti_id": 2},
               {"mbs": 12, "nacionalna_klasifikacija_djelatnosti_id": 5},
               {"mbs": 16, "nacionalna_klasifikacija_djelatnosti_id": 3},
               {"mbs": 19, "nacionalna_klasifikacija_djelatnosti_id": 1},
               {"mbs": 21, "nacionalna_klasifikacija_djelatnosti_id": 6}]
    names = [{"mbs": m, "ime": n} for m, n in [(10, "ACME SOFT d.o.o."), (11, "Avio d.o.o."), (12, "Mala Firma j.d.o.o."),
                                               (14, "X d.o.o."), (15, "Y d.o.o."), (16, "Z d.o.o."), (17, "W d.o.o."),
                                               (18, "B d.o.o."), (19, "Nordsoft d.o.o. Podružnica Zagreb"), (20, "Lab d.o.o."),
                                               (21, "Let d.o.o."), (22, "Plin d.o.o.")]]
    seats = [{"mbs": 10, "naziv_naselja": "ZAGREB"}, {"mbs": 12, "naziv_naselja": "Osijek"}]
    emails = [{"mbs": 10, "adresa": "ana@gmail.com"}, {"mbs": 10, "adresa": "info@acme.hr"},
              {"mbs": 11, "adresa": "a@avio.hr"},
              {"mbs": 12, "adresa": "mala@mala-firma.hr"}, {"mbs": 14, "adresa": "x@x.hr"},
              {"mbs": 15, "adresa": "y@gmail.com"}, {"mbs": 15, "adresa": "y@zg.t-com.hr"},
              {"mbs": 16, "adresa": "racuni@knjigovodstvo.hr"}, {"mbs": 17, "adresa": "ured@knjigovodstvo.hr"},
              {"mbs": 18, "adresa": "b@b.hr"}, {"mbs": 19, "adresa": "hr@branch.com"}, {"mbs": 20, "adresa": "l@lab.hr"},
              {"mbs": 21, "adresa": "l@let.hr"}, {"mbs": 22, "adresa": "p@plin.hr"}]
    tables = {"snapshots": [{"id": 6, "staleness": 2}, {"id": 7, "staleness": 1}], "subjekti": subjects,
              "nacionalna_klasifikacija_djelatnosti": nkd, "pretezite_djelatnosti": primary, "skracene_tvrtke": names,
              "sjedista": seats, "email_adrese": emails}

    def serve(rows):
        return lambda url: json.dumps(rows)

    router = FakeRouter({r"oauth/token": lambda u: '{"access_token": "tok", "expires_in": 21600}',
                         **{rf"/api/javni/{t}\?": serve(rows) for t, rows in tables.items()}})
    return router


def test_register_import_joins_tables_and_keeps_own_domains(monkeypatch):
    from jobradar.discovery import sudreg

    router = _register_router()
    monkeypatch.setattr(sudreg.time, "sleep", lambda s: None)
    cands = sudreg.collect_register(router, client_id="id", client_secret="secret")
    by = {c.name: c for c in cands}
    assert set(by) == {"ACME SOFT d.o.o.", "Mala Firma j.d.o.o.", "Nordsoft d.o.o. Podružnica Zagreb"}
    acme = by["ACME SOFT d.o.o."]
    assert acme.website == "https://acme.hr" and acme.city == "Zagreb"
    assert acme.notes["nkd"] == "62.01" and acme.notes["activity"] == "Računalno programiranje"
    assert acme.notes["founded"] == "2015-03-01" and "foreign_branch" not in acme.notes
    assert by["Mala Firma j.d.o.o."].notes["nkd"] == "62.100", "NKD 2025 codes, main activity from its own table"
    branch = by["Nordsoft d.o.o. Podružnica Zagreb"]
    assert branch.notes["foreign_branch"] and branch.notes["nkd"] == "62.01", "IT by its table, pre-bankruptcy kept"
    assert sudreg.register_relevance(acme) == 0.35 and sudreg.register_relevance(by["Mala Firma j.d.o.o."]) == 0.3
    assert all("snapshot_id=7" in u for u in router.calls if "/api/javni/" in u and "snapshots" not in u)


def test_register_import_runs_every_three_weeks_at_night(db, monkeypatch):
    from datetime import datetime, timedelta

    from jobradar import settings
    from jobradar.discovery import sudreg
    from jobradar.pipeline.notify import get_state, set_state
    from jobradar.util import utcnow

    monkeypatch.setattr(sudreg.time, "sleep", lambda s: None)
    router, night = _register_router(), datetime(2027, 1, 4, 3, 10)
    assert sudreg.maybe_import_register(night, router=router) is None and not router.calls, "no credentials: off"
    monkeypatch.setenv("SUDREG_CLIENT_ID", "id")
    monkeypatch.setenv("SUDREG_CLIENT_SECRET", "secret")
    settings.reset_caches()
    assert sudreg.maybe_import_register(night.replace(hour=1), router=router) is None, "only from 03:00"
    assert sudreg.maybe_import_register(night, router=router)["new_candidates"] == 3
    with db.session_scope() as s:
        assert s.scalar(select(Company).where(Company.name == "ACME SOFT d.o.o.")).status == triage.CANDIDATE
    calls = len(router.calls)
    assert sudreg.maybe_import_register(night, router=router) is None and len(router.calls) == calls, "3 weeks rest"

    def weeks_pass(days: int = 21) -> None:
        with db.session_scope() as s:
            state = get_state(s, sudreg.STATE_KEY)
            state["at"] = (utcnow() - timedelta(days=days)).isoformat()
            set_state(s, sudreg.STATE_KEY, state)

    weeks_pass(20)
    assert sudreg.maybe_import_register(night, router=router) is None
    weeks_pass()
    again = sudreg.maybe_import_register(night, router=router)
    assert again["new_candidates"] == 0 and again["already_known"] == 3, "known companies are matched, not duplicated"

    weeks_pass()
    down = FakeRouter({})  # the API answers 404 to everything
    assert "token request failed" in sudreg.maybe_import_register(night, router=down)["error"]
    assert sudreg.maybe_import_register(night, router=router) is None, "after a failure: wait 6 hours"
    with db.session_scope() as s:
        state = get_state(s, sudreg.STATE_KEY)
        state["failed_at"] = (utcnow() - timedelta(hours=7)).isoformat()
        set_state(s, sudreg.STATE_KEY, state)
    assert sudreg.maybe_import_register(night, router=router)["already_known"] == 3, "then it tries again"


def test_our_own_budget_pauses_lookups_and_uses_none_up(db, monkeypatch):
    """A refusal from our own budget (BrightData past its soft limit) isn't the company's site failing: until
    2026-12-25 the finder took it for one, and the company left the queue as checked, with no careers page."""
    import pytest

    from jobradar.discovery.finder import find_careers
    from jobradar.fetch.ledger import Ledger
    from jobradar.fetch.types import BudgetExceeded
    from jobradar.settings import config

    with db.session_scope() as s:
        s.add(Company(name="Acme d.o.o.", norm_name="acme", status="active", website="https://acme.hr",
                      domain="acme.hr", relevance=0.6))

    class Broke:
        def get(self, url, **kw):
            raise BudgetExceeded("brightdata", 4000, 4000, soft=True)

    with pytest.raises(BudgetExceeded):
        find_careers("https://acme.hr", Broke())
    assert triage.discover_batch(limit=5, router=Broke())[0][1].startswith("skipped: ")
    assert triage.backlog_counts()["to_look_up"] == 1, "still queued: not checked, not given up"
    with db.session_scope() as s:
        assert "lookup_failures" not in (s.scalar(select(Company.notes).where(Company.norm_name == "acme")) or "")

    Ledger(config()).record("brightdata", "request", units=4000)  # 80% of the 5,000 a month: the soft limit
    monkeypatch.setattr(triage, "discover_batch", lambda limit: pytest.fail("no lookups past the soft limit"))
    assert triage.work_backlog(use_claude=False)["looked_up"].startswith("paused: ")


def test_website_guessing_that_fails_leaves_the_companies_for_next_month(db, monkeypatch):
    """Monthly discovery: a failed Haiku call (not a usage limit) escaped promote_harvested until 2026-12-25, and the
    tick didn't catch it, so every tick stopped there until it worked."""
    from test_ingest import FakeAdapter, _draft, _make_source

    from jobradar.agent.runner import ClaudeError
    from jobradar.db.models import JobCluster
    from jobradar.discovery.monthly import promote_harvested
    from jobradar.pipeline.ingest import run_source

    FakeAdapter.drafts = [_draft("1", "Java Developer", company="Nova Firma")]
    run_source(_make_source(db, key="fake:monthly"), router=FakeRouter())
    with db.session_scope() as s:
        s.scalar(select(JobCluster)).triage_score = 7

    def failing(*a, **kw):
        raise ClaudeError("Claude error (discover): error_max_turns")

    monkeypatch.setattr("jobradar.agent.runner.run_claude", failing)
    assert promote_harvested() == {"promoted": 0, "websites_guessed": 0}
    with db.session_scope() as s:
        assert s.scalar(select(Company.status).where(Company.norm_name == "nova firma")) == "harvested"
