from __future__ import annotations

import json

from conftest import FakeRouter

from jobradar.careers.cleaner import clean_html
from jobradar.careers.executor import CareersAdapter, execute_recipe
from jobradar.discovery.finder import find_careers
from jobradar.sources.base import RunContext

LIST_HTML = """<html><body><nav><a href="/blog">Blog</a></nav>
<div class="jobs">
  <div class="job-card"><h3>Backend Developer (Python)</h3><span class="loc">Zagreb</span><a href="/karijere/backend-developer">Više</a></div>
  <div class="job-card"><h3>Frontend Developer</h3><span class="loc">Split, hybrid</span><a href="/karijere/frontend-developer">Više</a></div>
</div><a class="next" href="/karijere?page=2">Next</a></body></html>"""
PAGE2 = """<html><body><div class="job-card"><h3>DevOps Engineer</h3><span class="loc">Remote</span>
<a href="/karijere/devops">Više</a></div></body></html>"""
DETAIL = """<html><body><div class="job-body"><p>We use FastAPI and PostgreSQL.</p><ul><li>2+ years</li></ul></div></body></html>"""


def _ctx(routes, **cfg):
    return RunContext(router=FakeRouter(routes), source_key="careers:acme.hr", config={"company_name": "Acme", **cfg})


def test_html_css_recipe_with_next_pagination_and_detail():
    recipe = {"type": "html_css", "list_url": "https://acme.hr/karijere", "item_selector": ".job-card",
              "fields": {"title": {"sel": "h3"}, "url": {"sel": "a", "attr": "href"}, "location": {"sel": ".loc"}},
              "pagination": {"next_selector": "a.next", "max_pages": 3},
              "detail": {"description_selector": ".job-body"}}
    ctx = _ctx({r"page=2": lambda u: PAGE2, r"karijere$": lambda u: LIST_HTML, r"/karijere/": lambda u: DETAIL}, recipe=recipe)
    listing = execute_recipe(ctx, recipe)
    titles = [d.title for d in listing.drafts]
    assert titles == ["Backend Developer (Python)", "Frontend Developer", "DevOps Engineer"]
    assert listing.complete
    be = listing.drafts[0]
    assert be.url == "https://acme.hr/karijere/backend-developer" and be.city == "Zagreb" and be.company_name == "Acme"
    assert listing.drafts[1].remote_type == "hybrid" and listing.drafts[2].remote_type == "remote"
    out = CareersAdapter().detail(ctx, be)
    assert "FastAPI" in out.description and out.details_complete


def test_json_api_recipe_with_template_and_pages():
    pages = {1: {"data": [{"id": 1, "name": "Java Dev", "slug": "java-dev", "office": {"city": "Zagreb"}}], "meta": {"pages": 2}},
             2: {"data": [{"id": 2, "name": "QA Engineer", "slug": "qa", "office": {"city": "Osijek"}}], "meta": {"pages": 2}}}
    recipe = {"type": "json_api", "url": "https://api.acme.hr/jobs?lang=hr", "items_path": "data",
              "fields": {"id": "id", "title": "name", "url": "https://acme.hr/jobs/{slug}", "location": "office.city"},
              "pagination": {"param": "page", "start": 1, "max_pages": 5, "total_pages_path": "meta.pages"}}
    ctx = _ctx({r"page=(\d)": lambda u: json.dumps(pages[int(u.rsplit("page=", 1)[1])])})
    listing = execute_recipe(ctx, recipe)
    assert [(d.external_id, d.title, d.url, d.city) for d in listing.drafts] == [
        ("1", "Java Dev", "https://acme.hr/jobs/java-dev", "Zagreb"), ("2", "QA Engineer", "https://acme.hr/jobs/qa", "Osijek")]
    assert listing.complete and len(ctx.router.calls) == 2


def test_jsonld_recipe_follows_links_and_skips_known():
    detail = """<script type="application/ld+json">{"@type":"JobPosting","title":"Data Engineer",
      "hiringOrganization":{"name":"Acme"},"jobLocation":{"address":{"addressLocality":"Zagreb"}},"description":"Spark"}</script>"""
    listing_html = '<a href="/jobs/data-engineer">Data Engineer</a><a href="/jobs/old-role">Old role</a><a href="/about">About</a>'
    recipe = {"type": "jsonld", "list_url": "https://acme.hr/jobs", "link_pattern": r"/jobs/[a-z-]+$"}
    ctx = _ctx({r"/jobs$": lambda u: listing_html, r"/jobs/data-engineer": lambda u: detail})
    ctx.known_ids = {"https://acme.hr/jobs/old-role"}
    listing = execute_recipe(ctx, recipe)
    by_url = {d.url: d for d in listing.drafts}
    assert by_url["https://acme.hr/jobs/data-engineer"].description == "Spark"
    assert "https://acme.hr/jobs/old-role" in by_url, "known postings stay listed without a fetch"
    assert not any("old-role" in c for c in ctx.router.calls[1:])


def test_cleaner_keeps_structure_and_finds_apis():
    html = """<html><head><style>.x{}</style><script src="/static/app.js"></script>
    <script>window.__INITIAL_STATE__={"jobs":"/api/v2/jobs?lang=hr"}</script></head>
    <body><div class="job" style="color:red" data-v-123="">Dev</div><svg><path d="M0"/></svg></body></html>"""
    out = clean_html(html, "https://acme.hr/")
    assert 'class="job"' in out["html"] and "color:red" not in out["html"] and "<svg" not in out["html"]
    assert "https://acme.hr/static/app.js" in out["script_srcs"]
    assert "/api/v2/jobs?lang=hr" in out["api_urls"]


def test_finder_detects_ats_on_careers_page():
    home = '<a href="/o-nama">O nama</a><a href="/karijere">Karijere</a><a href="https://blog.acme.hr">Blog</a>'
    careers = '<p>Join us</p><a href="https://acme.bamboohr.com/careers/12">Backend Dev</a>'
    r = FakeRouter({r"acme\.hr/?$": lambda u: home, r"/karijere": lambda u: careers})
    res = find_careers("https://acme.hr", r, use_firecrawl_map=False)
    assert res.ats is not None and res.ats.ats == "bamboohr" and res.ats.config == {"subdomain": "acme"}
    assert res.careers_url == "https://acme.hr/karijere"


def test_finder_without_ats_returns_page_for_learning():
    home = '<a href="https://acme.hr/en/careers">Careers</a>'
    careers = '<div class="position"><h2>Java Developer</h2></div>'
    r = FakeRouter({r"acme\.hr/?$": lambda u: home, r"/en/careers": lambda u: careers})
    res = find_careers("https://acme.hr", r, use_firecrawl_map=False)
    assert res.ats is None and res.careers_url == "https://acme.hr/en/careers"


def test_html_css_card_fields_and_a_detail_page_without_the_selector():
    cards = """<div class="job"><h3>Java Developer</h3><a href="/jobs/java">Više</a><span class="date">20/11/2026</span>
      <span class="team">Engineering</span><span class="type">Full-time</span><p class="teaser">Spring Boot services.</p></div>"""
    detail = """<html><body><header><nav><a href="/">Home</a> <a href="/about">About us</a></nav></header>
      <div class="wrap"><h1>Java Developer</h1><p>We build payment systems in Java 21 and Spring Boot.</p>
      <ul><li>3+ years of Java</li><li>PostgreSQL, Kafka</li><li>Hybrid, Zagreb</li></ul>
      <p>Join a team of twelve engineers working on card processing for banks across Europe.</p></div>
      <footer>© Acme d.o.o. All rights reserved.</footer></body></html>"""
    recipe = {"type": "html_css", "list_url": "https://acme.hr/jobs", "item_selector": ".job",
              "fields": {"title": {"sel": "h3"}, "url": {"sel": "a", "attr": "href"}, "posted_at": {"sel": ".date"},
                         "department": {"sel": ".team"}, "employment_type": {"sel": ".type"},
                         "description": {"sel": ".teaser"}}}
    ctx = _ctx({r"/jobs$": lambda u: cards, r"/jobs/java": lambda u: detail}, recipe=recipe)
    d = execute_recipe(ctx, recipe).drafts[0]
    assert (d.posted_at.date().isoformat(), d.tags, d.employment_type) == ("2026-11-20", ["Engineering"], "Full-time")
    assert d.description == "Spring Boot services." and not d.details_complete, "a short teaser still wants the page"
    out = CareersAdapter().detail(ctx, d)  # no detail selector in the recipe, no <main> on the page
    assert out.details_complete and "card processing" in out.description
    assert "About us" not in out.description and "rights reserved" not in out.description


def test_detail_text_gives_up_on_pages_that_need_javascript():
    from jobradar.careers.executor import detail_text

    assert detail_text('<html><body><div id="app"></div><script>render()</script></body></html>') is None


def test_postings_listed_only_on_the_careers_page_fetch_nothing_more():
    recipe = {"type": "html_css", "list_url": "https://acme.hr/karijere", "item_selector": ".job-card",
              "fields": {"title": {"sel": "h3"}, "url": {"sel": "span.nolink", "attr": "href"}}}
    ctx = _ctx({r"karijere$": lambda u: LIST_HTML}, recipe=recipe)
    d = execute_recipe(ctx, recipe).drafts[0]
    assert d.url == "https://acme.hr/karijere"
    calls = len(ctx.router.calls)
    assert CareersAdapter().detail(ctx, d).details_complete is False and len(ctx.router.calls) == calls


def test_board_target_spots_two_sources_on_one_board():
    from jobradar.careers.learn import board_target

    ats_recipe = {"type": "ats", "ats": "bamboohr", "config": {"subdomain": "decode"}}
    assert board_target("careers", None, ats_recipe) == board_target("bamboohr", {"subdomain": "Decode", "company_name": "Decode"}, None)
    a = {"type": "html_css", "list_url": "https://asee.peopleforce.io/careers?utm_source=x", "item_selector": "x"}
    b = {"type": "html_css", "list_url": "https://ASEE.peopleforce.io/careers/", "item_selector": "y"}
    assert board_target("careers", {}, a) == board_target("careers", {}, b)
    assert board_target("careers", {}, {"type": "llm_extract", "url": "https://acme.hr/karijere"}) != board_target("careers", {}, a)
    assert board_target("careers", {"careers_url": "https://x.hr"}, None) is None


def test_saving_a_recipe_for_an_already_tracked_board_retires_the_duplicate(db):
    from jobradar.careers.learn import _Session
    from jobradar.db.models import Source

    with db.session_scope() as s:
        s.add(Source(key="bamboohr:decode", name="Decode", kind="ats", adapter="bamboohr", config={"subdomain": "decode"}))
        dup = Source(key="careers:decode.agency", name="Decode agency", kind="careers", adapter="careers")
        s.add(dup)
        s.flush()
        dup_id = dup.id
    sess = _Session(dup_id, FakeRouter(), 5)
    recipe = {"type": "ats", "ats": "bamboohr", "config": {"subdomain": "decode"}}
    sess.tested[json.dumps(recipe, sort_keys=True)] = {"ok": True, "count": 3}
    out = sess.save_recipe(recipe, "Decode uses BambooHR")
    assert out["saved"] and "bamboohr:decode" in out["note"]
    with db.session_scope() as s:
        src = s.get(Source, dup_id)
        assert (src.enabled, src.health, src.recipe) == (False, "superseded", recipe)


def test_a_slug_title_is_replaced_by_the_title_on_the_job_page():
    sitemap_card = '<div class="job"><a href="/jobs/java-developer-mz">java-developer-mz</a></div>'
    page = """<script type="application/ld+json">{"@type":"JobPosting","title":"Java Developer (m/ž)",
      "description":"Spring Boot, Kafka"}</script>"""
    recipe = {"type": "html_css", "list_url": "https://ht.hr/jobs", "item_selector": ".job",
              "fields": {"title": {"sel": "a"}, "url": {"sel": "a", "attr": "href"}}}
    ctx = _ctx({r"/jobs$": lambda u: sitemap_card, r"/jobs/java": lambda u: page}, recipe=recipe)
    d = CareersAdapter().detail(ctx, execute_recipe(ctx, recipe).drafts[0])
    assert (d.title, d.description) == ("Java Developer (m/ž)", "Spring Boot, Kafka")


def test_a_slug_title_falls_back_to_the_pages_heading():
    sitemap = "<urlset><url><loc>https://msan.talentlyft.com/jobs/java-developer-mz-cAb1</loc></url></urlset>"
    page = """<html><body><h1 class="wrapper__header__main">Java Developer (m/ž)</h1>
      <div class="JA-description__text"><p>Spring Boot, PostgreSQL.</p></div></body></html>"""
    recipe = {"type": "html_css", "list_url": "https://msan.talentlyft.com/sitemap.xml", "item_selector": "url",
              "fields": {"url": {"sel": "loc"}, "title": {"sel": "loc", "regex": "/jobs/([a-z0-9-]+)-[A-Za-z0-9]+$"}},
              "detail": {"description_selector": "div.JA-description__text"}}
    ctx = _ctx({r"sitemap": lambda u: sitemap, r"/jobs/java": lambda u: page}, recipe=recipe)
    d = execute_recipe(ctx, recipe).drafts[0]
    assert d.title == "java-developer-mz"
    d = CareersAdapter().detail(ctx, d)
    assert (d.title, d.description) == ("Java Developer (m/ž)", "Spring Boot, PostgreSQL.")


def test_board_target_knows_a_talentlyft_board_in_every_form():
    from jobradar.careers.learn import board_target

    native = board_target("talentlyft", {"subdomain": "in2", "company_name": "IN2"}, None)
    assert native == "talentlyft:in2"
    assert board_target("careers", {}, {"type": "ats", "ats": "talentlyft", "config": {"subdomain": "IN2"}}) == native
    # recipes written before the native adapter read the same board
    assert board_target("careers", {}, {"type": "html_css", "list_url": "https://in2.talentlyft.com/sitemap.xml"}) == native
    assert board_target("careers", {}, {"type": "llm_extract", "url": "https://in2.talentlyft.com/"}) == native
    widget = "https://api.talentlyft.com/public/convert/job_ads?companyId=59AD44A6-f6f7-4d23-a708-c8da96a2b7d1&perPage=100"
    assert board_target("careers", {}, {"type": "json_api", "url": widget}) == \
        board_target("talentlyft", {"company_id": "59ad44a6-f6f7-4d23-a708-c8da96a2b7d1"}, None)


def test_discovery_tracks_a_talentlyft_board_once(db):
    from sqlalchemy import select

    from jobradar.db.models import Company, Source
    from jobradar.discovery.finder import apply_finder_result

    home = '<html><body><a href="https://king-ict.talentlyft.com/">Karijere</a></body></html>'
    res = find_careers("https://www.king-ict.hr", FakeRouter({r"king-ict\.hr": lambda u: home}), use_firecrawl_map=False)
    assert (res.ats.ats, res.ats.config) == ("talentlyft", {"subdomain": "king-ict"})
    with db.session_scope() as s:
        king = Company(name="KING ICT", norm_name="king ict", status="active", website="https://www.king-ict.hr")
        group = Company(name="Aktivis", norm_name="aktivis", status="active", website="https://aktivis.hr")
        s.add_all([king, group])
        s.flush()
        king_id, group_id = king.id, group.id
    assert apply_finder_result(king_id, res) == "ats:talentlyft"
    # a group company whose page links the same board gets no second source (nor takes the first one over)
    assert apply_finder_result(group_id, res) == "already tracked by talentlyft:king-ict"
    with db.session_scope() as s:
        rows = [(x.key, x.adapter, x.company_id, x.config.get("subdomain")) for x in s.scalars(select(Source))]
    assert rows == [("talentlyft:king-ict", "talentlyft", king_id, "king-ict")]


def test_an_ats_board_replaces_the_starter_recipe_not_a_learned_one(db):
    from sqlalchemy import select

    from jobradar.ats.detect import AtsRef
    from jobradar.db.models import Company, Posting, Source
    from jobradar.discovery.finder import FinderResult, apply_finder_result

    with db.session_scope() as s:
        c = Company(name="Elixirr Digital", norm_name="elixirr digital", status="active")
        s.add(c)
        s.flush()
        starter = Source(key="careers:elixirrdigital.com", name="Elixirr Digital (careers page)", kind="careers",
                         adapter="careers", company_id=c.id, recipe_version=0,
                         recipe={"type": "llm_extract", "url": "https://www.elixirrdigital.com/join-us/", "auto": True})
        learned = Source(key="careers:elixirr.com", name="Elixirr (careers page)", kind="careers", adapter="careers",
                         company_id=c.id, recipe_version=2, recipe={"type": "jsonld", "list_url": "https://elixirr.com/careers"})
        s.add_all([starter, learned])
        s.flush()
        s.add(Posting(source_id=starter.id, external_id="de", url="https://www.elixirrdigital.com/join-us/data-engineer",
                      title="Data Engineer"))
        cid, starter_id, learned_id = c.id, starter.id, learned.id
    out = apply_finder_result(cid, FinderResult(ats=AtsRef("talentlyft", {"subdomain": "elixirrdigital"}),
                                                careers_url="https://elixirrdigital.talentlyft.com/"))
    assert out == "ats:talentlyft"
    with db.session_scope() as s:
        assert (s.get(Source, starter_id).enabled, s.get(Source, starter_id).health) == (False, "superseded")
        assert s.scalar(select(Posting.status).where(Posting.source_id == starter_id)) == "closed"
        assert s.get(Source, learned_id).enabled  # an agent's recipe stays


def test_a_site_that_repeats_its_last_page_gives_a_complete_listing():
    """Past their last page some boards serve it again (Asseco's peopleforce board): stop there, and the listing is
    complete, so jobs that disappear get closed."""
    def page(url):
        n = min(int(url.rsplit("page=", 1)[1]) if "page=" in url else 1, 2)  # page 3, 4, ... repeat page 2
        return "".join(f'<div class="job"><a href="/jobs/{n}-{i}">Developer {n}-{i}</a></div>' for i in range(3))
    recipe = {"type": "html_css", "list_url": "https://acme.hr/jobs", "item_selector": ".job",
              "fields": {"title": {"sel": "a"}, "url": {"sel": "a", "attr": "href"}},
              "pagination": {"param": "page", "start": 1, "max_pages": 10}}
    ctx = _ctx({r"acme\.hr/jobs": page})
    listing = execute_recipe(ctx, recipe)
    assert len(listing.drafts) == 6 and listing.complete
    assert len(ctx.router.calls) == 3, "stops at the first page with nothing new"

    api = {"type": "json_api", "url": "https://api.acme.hr/jobs", "items_path": "data",
           "fields": {"id": "id", "title": "name"}, "pagination": {"param": "page", "start": 1, "max_pages": 10}}
    ctx = _ctx({r"api\.acme\.hr": lambda u: json.dumps({"data": [{"id": 1, "name": "Java Dev"}]})})
    listing = execute_recipe(ctx, api)
    assert [d.external_id for d in listing.drafts] == ["1"] and listing.complete and len(ctx.router.calls) == 2


def test_a_detail_selector_that_catches_only_a_heading_reads_the_page_instead():
    from jobradar.careers.executor import detail_text

    body = "We build payment systems in Kotlin and Spring. You will design APIs, review code and mentor juniors. " * 3
    page = f"<html><body><main><h2 class='intro'>What it's like to work at Acme</h2><p>{body}</p></main></body></html>"
    assert "Kotlin" in detail_text(page, "h2.intro"), "35 characters of heading are no description"
    tiny = "<html><body><div class='ad'>Tražimo Java developera, javite se.</div></body></html>"
    assert detail_text(tiny, ".ad") == "Tražimo Java developera, javite se.", "a tiny ad on a tiny page is kept"
