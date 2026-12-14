from __future__ import annotations

from conftest import FakeRouter

from jobradar.careers.executor import execute_recipe
from jobradar.discovery.finder import FinderResult, find_careers, starter_recipe
from jobradar.discovery.lists import (
    Candidate,
    homepage_mentions,
    itjobscroatia_website,
    parse_ictbusiness,
    parse_itjobscroatia,
    parse_whoiswho,
)
from jobradar.sources.base import RunContext

ITJ = """<div><a href="/companies/tC5x81Gdtn" class="company" title="GDi "><span class="company-logo"><img src="x.png"></span>
<h3>GDi </h3><h5>Baštijanova ulica 52A, Zagreb, Croatia</h5><span class="company-not-rated">5 oglasa</span></a>
<a href="/companies/abc" class="company" title="Cinnamon"><h3>Cinnamon</h3><h5>Slavonska avenija 6, Zagreb, Croatia</h5></a></div>"""
WHO = """<table><tr><td></td><td>Naziv poslovnog subjekta</td><td>Mjesto</td><td>NKD2007</td><td>Opis</td><td>Broj</td><td>Prihod</td></tr>
<tr><td>.</td><td>APIS IT D.O.O.</td><td>ZAGREB</td><td>6201</td><td>Računalno programiranje</td><td>375</td><td>209.309.463</td></tr>
<tr><td>.</td><td>MALI OBRT D.O.O.</td><td>ČAKOVEC</td><td>6201</td><td>Računalno programiranje</td><td>3</td><td>1.183.711</td></tr>
<tr><td>.</td><td>NEKA TVORNICA D.D.</td><td>SPLIT</td><td>2910</td><td>Proizvodnja</td><td>900</td><td>9.000.000</td></tr></table>"""
ICT = """<table><tr><td>Tvrtka</td><td>2020</td><td>2021</td><td>YoY</td></tr><tr><td>1.</td><td>HT d.d.</td><td>5.879</td><td>6.093</td><td>3%</td></tr>
<tr><td>10.</td><td>INFOBIP d.o.o.</td><td>345</td><td>456</td><td>31%</td></tr></table>"""


def test_parse_lists():
    itj = parse_itjobscroatia(ITJ)
    assert [(c.name, c.city, c.open_ads) for c in itj] == [("GDi", "Zagreb", 5), ("Cinnamon", "Zagreb", 0)]
    assert itj[0].profile_url == "https://itjobscroatia.com/companies/tC5x81Gdtn"
    who = parse_whoiswho(WHO, min_employees=15)
    assert [(c.name, c.employees) for c in who] == [("Apis IT d.o.o.", 375)], "small firms and non-software NKD are skipped"
    ict = parse_ictbusiness(ICT)
    assert [(c.name, c.rank) for c in ict] == [("HT d.d.", 1), ("INFOBIP d.o.o.", 10)]
    assert ict[0].norm == "hrvatski telekom", "renamed/abbreviated companies map to their current name"


def test_profile_website_and_name_check():
    prof = '<a href="https://www.facebook.com/gdi">fb</a><a href="https://gdi.net/hr/">https://gdi.net/hr/</a>'
    assert itjobscroatia_website(prof, "https://itjobscroatia.com/companies/x") == "https://gdi.net/hr/"
    assert homepage_mentions("<title>APIS IT — informacijske tehnologije</title>", "Apis IT d.o.o.")
    assert not homepage_mentions("<title>Some other business</title>", "Apis IT d.o.o.")


def test_relevance_ordering():
    assert Candidate("A", "itjobscroatia", open_ads=3).relevance > Candidate("B", "whoiswho", employees=20).relevance


def test_finder_rejects_wrong_guessed_website():
    r = FakeRouter({r"wrong\.hr": lambda u: "<html><title>Pizzeria Napoli</title><a href='/karijere'>Karijere</a></html>"})
    res = find_careers("https://wrong.hr", r, use_firecrawl_map=False, expect_name="Apis IT d.o.o.")
    assert res.website_mismatch and res.careers_url is None


def test_starter_recipe_choice():
    assert starter_recipe(FinderResult(careers_url="https://x.hr/karijere", has_jsonld=True))["type"] == "jsonld"
    r = starter_recipe(FinderResult(careers_url="https://x.hr/karijere"))
    assert r["type"] == "llm_extract" and r["escalate"] and not r["render"]


def test_llm_extract_escalates_to_render_then_fails(monkeypatch):
    calls = []

    class Res:
        def __init__(self, data):
            self.data = data

    def fake_claude(prompt, **kw):
        calls.append(prompt)
        return Res({"jobs": [], "no_openings_statement": False})

    monkeypatch.setattr("jobradar.agent.runner.run_claude", fake_claude)
    router = FakeRouter({r"x\.hr": lambda u: "<html><body><main>Join our team!</main></body></html>"})
    ctx = RunContext(router=router, source_key="careers:x.hr", config={"company_name": "X"})
    import pytest

    from jobradar.careers.executor import RecipeError

    with pytest.raises(RecipeError):
        execute_recipe(ctx, {"type": "llm_extract", "url": "https://x.hr/karijere", "escalate": True})
    assert len(calls) == 2, "plain fetch, then one rendered retry, then give up (→ agent)"


def test_llm_extract_render_success_patches_recipe(monkeypatch):
    class Res:
        def __init__(self, data):
            self.data = data

    seen = {"n": 0}

    def fake_claude(prompt, **kw):
        seen["n"] += 1
        jobs = [{"title": "Java Developer", "url": "/karijere/java", "location": "Zagreb"}] if seen["n"] == 2 else []
        return Res({"jobs": jobs, "no_openings_statement": False})

    monkeypatch.setattr("jobradar.agent.runner.run_claude", fake_claude)
    router = FakeRouter({r"x\.hr": lambda u: f"<html><body><main>page {seen['n']}</main></body></html>"})
    out = execute_recipe(RunContext(router=router, source_key="careers:x.hr", config={"company_name": "X"}),
                         {"type": "llm_extract", "url": "https://x.hr/karijere", "escalate": True})
    assert [d.title for d in out.drafts] == ["Java Developer"] and out.recipe_patch == {"render": True}


def test_search_website_skips_directories_and_unrelated(fake_router):
    from jobradar.discovery.lists import search_website

    ddg = ('<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.companywall.hr%2Ftvrtka%2Fapis&rut=1">x</a>'
           '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.pizzeria.hr%2F&rut=1">y</a>'
           '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.apis-it.hr%2Fhr%2F&rut=1">z</a>')
    r = fake_router({r"duckduckgo": lambda u: ddg})
    assert search_website("APIS IT D.O.O.", "Zagreb", r) == "https://apis-it.hr"


def test_finder_rejects_parked_domain_and_non_careers_pages():
    parked = FakeRouter({r"dead\.hr": lambda u: "<html><title>dead.hr is for sale | HugeDomains</title>This domain is for sale</html>"})
    res = find_careers("https://dead.hr", parked, use_firecrawl_map=False)
    assert res.website_mismatch and res.careers_url is None
    # no careers link, map disabled, guessed paths are plain product pages → no careers page
    product = FakeRouter({r"shop\.hr/?$": lambda u: "<a href='/products'>Products</a>",
                          r"/(karijere|careers|career)$": lambda u: "<h1>Our products</h1><p>Analytics for teams</p>"})
    assert find_careers("https://shop.hr", product, use_firecrawl_map=False).careers_url is None


def test_generic_words_dont_match_unrelated_domains():
    from jobradar.discovery.lists import _domain_matches

    assert not _domain_matches("data.gov.hr", "Data d.o.o.")
    assert not _domain_matches("info.hr", "Info Sistemi d.o.o.")
    assert _domain_matches("msan.hr", "M SAN Grupa d.o.o.") and _domain_matches("apis-it.hr", "APIS IT D.O.O.")


def test_rank_only_counts_career_words_as_path_segments():
    from jobradar.discovery.finder import _rank

    assert _rank("https://acme.hr/karijere", "") >= 30 and _rank("https://careers.acme.com/", "") >= 30
    assert _rank("https://acme.hr/posao/", "") >= 20 and _rank("https://acme.hr/jobs?x=1", "") >= 20
    assert _rank("https://inin.hr/post/aplikacija-za-ocitavanje-ubrzava-posao-brod-plinu", "") <= 0
    assert _rank("https://www.apis-it.hr/web/natjecaji-u-tijeku/374", "") >= 20
    assert _rank("https://mcs-informatika.hr/zaposljavamo.html", "") >= 20
