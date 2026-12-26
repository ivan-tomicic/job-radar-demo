from __future__ import annotations

import json

import pytest
from conftest import FakeRouter

from jobradar.careers.cleaner import clean_html
from jobradar.careers.executor import CareersAdapter, RecipeError, execute_recipe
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


def test_json_api_offset_pages_and_joined_fields():
    jobs = [{"name": f"Dev {i}", "seo": {"url": f"/en/vacancy/dev-{i}_en"}, "vacancy_type": "Hybrid",
             "city": [{"name": "Zagreb"}] if i == 0 else None, "intro": "We build things.",
             "category": {"requirements": ["Python", "SQL"], "nice_to_have": None}} for i in range(5)]
    recipe = {"type": "json_api", "url": "https://acme.hr/api/jobs?size=2", "items_path": "data.jobs",
              "fields": {"title": "name", "url": "https://acme.hr{seo.url}",
                         "location": {"join": ["city.0.name", "{vacancy_type}, Croatia"], "sep": ", "},
                         "description": {"join": ["intro", "Requirements:\n{category.requirements}",
                                                  "Nice to have:\n{category.nice_to_have}"]}},
              "pagination": {"param": "from", "start": 0, "step": 2, "max_pages": 5, "total_items_path": "data.total"}}

    def page(u):
        start = int(u.rsplit("from=", 1)[1])
        return json.dumps({"data": {"total": 5, "jobs": jobs[start:start + 2]}})

    ctx = _ctx({r"from=\d+": page})
    listing = execute_recipe(ctx, recipe)
    assert [d.title for d in listing.drafts] == [f"Dev {i}" for i in range(5)]
    assert listing.complete and [c.rsplit("from=", 1)[1] for c in ctx.router.calls] == ["0", "2", "4"]
    first, second = listing.drafts[:2]
    assert first.external_id == first.url == "https://acme.hr/en/vacancy/dev-0_en"
    assert first.location == "Zagreb, Hybrid, Croatia" and first.city == "Zagreb" and first.remote_type == "hybrid"
    assert second.location == "Hybrid, Croatia" and second.country == "Croatia" and second.city is None
    assert first.description == "We build things.\n\nRequirements:\n• Python\n• SQL", "an empty part leaves no label"


def test_html_css_load_more_post_json_cards_and_country():
    """A WordPress "load more": POST admin-ajax with the page in the form, the cards' HTML inside a JSON answer."""
    from urllib.parse import parse_qs

    from jobradar.fetch.types import FetchResult

    def card(i, where):
        return (f'<a href="/vacancy/dev-{i}/" class="card_item"><div class="card_title">Dev {i}</div>'
                f'<div class="location"><span>{where}</span></div><div class="type_work">Remote</div></a>')

    pages = {1: [card(1, "Bulgaria, Croatia, Poland, P..."), card(2, "Argentina, Bulgaria, Colombia, P...")],
             2: [card(3, "Croatia")], 3: []}

    class PostRouter:
        calls: list[dict] = []

        def get(self, url, **kw):
            self.calls.append({"url": url, **kw})
            form = parse_qs(kw.get("body") or "")
            body = json.dumps({"posts": pages[int(form["page"][0])], "total": 3})
            return FetchResult(url=url, provider="fake", status=200, text=body)

    recipe = {"type": "html_css", "list_url": "https://acme.hr/wp-admin/admin-ajax.php", "method": "POST",
              "body": "filter%5Blocation%5D%5B%5D=croatia&action=load_jobs", "html_path": "posts",
              "base_url": "https://acme.hr/", "item_selector": "a.card_item", "country": "Croatia",
              "fields": {"title": {"sel": ".card_title"}, "url": {"sel": ".", "attr": "href"},
                         "location": {"sel": ".location"}},
              "pagination": {"param": "page", "in": "body", "start": 1, "max_pages": 5}}
    ctx = RunContext(router=PostRouter(), source_key="careers:acme.hr", config={"company_name": "Acme"})
    listing = execute_recipe(ctx, recipe)
    assert [d.title for d in listing.drafts] == ["Dev 1", "Dev 2", "Dev 3"] and listing.complete
    assert [d.url for d in listing.drafts] == [f"https://acme.hr/vacancy/dev-{i}/" for i in (1, 2, 3)]
    assert {d.country for d in listing.drafts} == {"Croatia"}, "the list is the site's Croatia filter"
    calls = ctx.router.calls
    assert [c["method"] for c in calls] == ["POST"] * 3 and {c["url"] for c in calls} == {recipe["list_url"]}
    forms = [parse_qs(c["body"]) for c in calls]
    assert [f["page"] for f in forms] == [["1"], ["2"], ["3"]]
    assert all(f["action"] == ["load_jobs"] and f["filter[location][]"] == ["croatia"] for f in forms)
    assert calls[0]["headers"]["Content-Type"].startswith("application/x-www-form-urlencoded")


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


def test_finder_takes_the_careers_page_above_the_ads_it_links():
    """Aktiva Info's homepage linked its three ads (/careers/<slug>), never /careers: the first ad was tracked as the
    careers page, and the other two jobs never were."""
    from jobradar.discovery.finder import listing_parent

    home = ('<a href="https://www.aktiva.hr/careers/frontend-developer">Frontend Developer</a>'
            '<a href="https://www.aktiva.hr/careers/junior-full-stack-developer">Junior Full Stack Developer</a>')
    careers = '<h1>Careers</h1><a href="/careers/frontend-developer">Frontend</a><a href="/careers/pm">PM</a>'
    r = FakeRouter({r"aktiva\.hr/?$": lambda u: home, r"/careers$": lambda u: careers})
    res = find_careers("https://www.aktiva.hr", r, use_firecrawl_map=False)
    assert res.careers_url == "https://www.aktiva.hr/careers" and res.candidates[0] == res.careers_url
    # no such page: the homepage links every ad (devgenii.com); one ad alone is still better than nothing
    r = FakeRouter({r"aktiva\.hr/?$": lambda u: home, r"/careers/": lambda u: "<h1>Frontend Developer</h1>"})
    assert find_careers("https://www.aktiva.hr", r, use_firecrawl_map=False).careers_url == "https://www.aktiva.hr"
    one = '<a href="https://www.aktiva.hr/careers/frontend-developer">Frontend Developer</a>'
    r = FakeRouter({r"aktiva\.hr/?$": lambda u: one, r"/careers/": lambda u: "<h1>Frontend Developer</h1>"})
    assert find_careers("https://www.aktiva.hr", r, use_firecrawl_map=False).careers_url.endswith("/frontend-developer")
    assert listing_parent("https://acme.hr/hr/karijere/java-developer?x=1") == "https://acme.hr/hr/karijere"
    assert listing_parent("https://acme.hr/careers/jobs/123") == "https://acme.hr/careers/jobs"
    assert listing_parent("https://acme.hr/job/senior-data-specialist/") == "https://acme.hr/job"
    for url in ("https://acme.hr/en/careers", "https://acme.hr/careers/open-positions", "https://acme.hr/karijere.html",
                "https://acme.hr/blog/careers-tips", "https://jobs.lever.co/acme/abc-123", "https://acme.hr/",
                "https://acme.hr/karijere/trenutno-otvorena-radna-mjesta/", "https://acme.hr/de/job/list?x=1",
                "https://acme.hr/Jobs/All", "https://acme.hr/careers/career-opportunities", "https://acme.hr/jobs/search",
                "https://acme.hr/o-nama/karijera/zaposljavanje", "https://acme.hr/career/index.html"):
        assert listing_parent(url) is None, url


def test_finder_takes_a_page_only_firecrawl_found_only_when_it_says_it_hires():
    """Soldered's homepage links no careers page; Firecrawl's map gave its product pages, and the battery's page became
    the careers page because its footer said "Careers"."""

    class MapRouter(FakeRouter):
        def __init__(self, routes, mapped):
            super().__init__(routes)
            self.mapped = mapped

        def map_site(self, url, **kw):
            return [{"url": u, "title": ""} for u in self.mapped]

    footer = '<footer><a href="/pages/careers">Careers</a> <a href="/blog">Blog</a></footer>'
    battery = f"<h1>Li-Po battery 3000mAh</h1><p>Add to cart</p>{footer}"
    r = MapRouter({r"soldered\.com/?$": lambda u: "<p>Shop</p>", r"/products/": lambda u: battery},
                  ["https://soldered.com/products/li-po-battery", "https://soldered.com/products/inkplate"])
    res = find_careers("https://soldered.com", r, guess_paths=False)
    assert res.careers_url is None and "no careers page" in res.note
    hiring = f"<h1>We're hiring</h1><p>Backend Developer: Python, Zagreb</p>{footer}"
    r = MapRouter({r"soldered\.com/?$": lambda u: "<p>Shop</p>", r"/o-nama": lambda u: hiring},
                  ["https://soldered.com/o-nama"])
    assert find_careers("https://soldered.com", r, guess_paths=False).careers_url == "https://soldered.com/o-nama"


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


def test_a_job_page_that_places_the_job_abroad_takes_it_out_of_croatia():
    """A list without places makes every job Croatian until its page says otherwise. EPAM's "Security Champion" page
    gives addressCountry "USA"; only its location was copied, and the job stayed in Croatia."""
    cards = '<div class="job"><h3>Security Champion</h3><a href="/vacancy/security-champion">More</a></div>'
    page = """<html><head><script type="application/ld+json">{"@type":"JobPosting","title":"Security Champion",
      "jobLocation":[{"@type":"Place","address":{"@type":"PostalAddress","addressCountry":"USA"}}],
      "description":"Threat models, secure code reviews and training for delivery teams. """ + "Details. " * 30 + """"}
      </script></head><body><main>Security Champion</main></body></html>"""
    recipe = {"type": "html_css", "list_url": "https://acme.hr/jobs", "item_selector": ".job",
              "fields": {"title": {"sel": "h3"}, "url": {"sel": "a", "attr": "href"}}}
    for own_list, country in ((None, "USA"), ("Croatia", "Croatia")):
        r = {**recipe, "country": own_list} if own_list else recipe
        ctx = _ctx({r"/jobs$": lambda u: cards, r"/vacancy/": lambda u: page}, recipe=r)
        d = execute_recipe(ctx, r).drafts[0]
        assert (d.location, d.country) == (None, "Croatia")
        out = CareersAdapter().detail(ctx, d)
        assert out.details_complete and (out.location, out.country) == ("USA", country), \
            "the site's own one-country list keeps its country"


def test_the_next_read_of_a_list_without_places_keeps_the_country_a_job_page_gave(db):
    """The list's assumption (Croatia) came back with every read and undid the page's "USA"."""
    from sqlalchemy import select
    from test_ingest import _make_source

    from jobradar.db.models import Posting
    from jobradar.pipeline.ingest import run_source

    cards = '<div class="job"><h3>Python Developer</h3><a href="/vacancy/python-developer">More</a></div>'
    page = """<html><head><script type="application/ld+json">{"@type":"JobPosting","title":"Python Developer",
      "jobLocation":{"address":{"addressLocality":"Austin","addressCountry":"USA"}},
      "description":"Django services for logistics. """ + "Details. " * 30 + """"}</script></head></html>"""
    recipe = {"type": "html_css", "list_url": "https://acme.hr/jobs", "item_selector": ".job",
              "fields": {"title": {"sel": "h3"}, "url": {"sel": "a", "attr": "href"}}}
    sid = _make_source(db, key="careers:acme.hr", adapter="careers", kind="careers", recipe=recipe)
    routes = {r"/jobs$": lambda u: cards, r"/vacancy/": lambda u: page}
    for _ in range(2):
        run_source(sid, router=FakeRouter(routes))
        with db.session_scope() as s:
            p = s.scalar(select(Posting))
            assert (p.location, p.country) == ("Austin, USA", "USA")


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


def test_an_ats_board_kept_to_one_country_stays_a_careers_source(db):
    from jobradar.careers.learn import _Session
    from jobradar.db.models import Source

    with db.session_scope() as s:
        whole, croatian = (Source(key=f"careers:{k}.com", name=k, kind="careers", adapter="careers") for k in ("a", "b"))
        s.add_all([whole, croatian])
        s.flush()
        ids = whole.id, croatian.id
    recipes = [{"type": "ats", "ats": "recruitee", "config": {"subdomain": "a"}},
               {"type": "ats", "ats": "recruitee", "config": {"subdomain": "b"}, "keep_country": "Croatia"}]
    for sid, recipe in zip(ids, recipes, strict=True):
        sess = _Session(sid, FakeRouter(), 5)
        sess.tested[json.dumps(recipe, sort_keys=True)] = {"ok": True, "count": 3}
        assert sess.save_recipe(recipe, "Recruitee")["saved"]
    with db.session_scope() as s:
        assert (s.get(Source, ids[0]).adapter, s.get(Source, ids[0]).kind) == ("recruitee", "ats"), "a whole board"
        assert (s.get(Source, ids[1]).adapter, s.get(Source, ids[1]).kind) == ("careers", "careers"), (
            "the recipe keeps its Croatian jobs only when it runs as a recipe")


def test_a_slug_title_is_replaced_by_the_title_on_the_job_page():
    sitemap_card = '<div class="job"><a href="/jobs/java-developer-mz">java-developer-mz</a></div>'
    page = """<script type="application/ld+json">{"@type":"JobPosting","title":"Java Developer (m/ž)",
      "description":"Spring Boot, Kafka"}</script>"""
    recipe = {"type": "html_css", "list_url": "https://ht.hr/jobs", "item_selector": ".job",
              "fields": {"title": {"sel": "a"}, "url": {"sel": "a", "attr": "href"}}}
    ctx = _ctx({r"/jobs$": lambda u: sitemap_card, r"/jobs/java": lambda u: page}, recipe=recipe)
    d = CareersAdapter().detail(ctx, execute_recipe(ctx, recipe).drafts[0])
    assert (d.title, d.description) == ("Java Developer (m/ž)", "Spring Boot, Kafka")


def test_keep_country_reads_only_one_countrys_jobs_from_a_worldwide_ats_board():
    def offer(i, title, location):
        return {"id": i, "title": title, "slug": f"job-{i}", "location": location, "description": "<p>Lotteries.</p>",
                "careers_url": f"https://bi.recruitee.com/o/job-{i}"}

    offers = {"offers": [offer(1, "Online Gaming Product Specialist", "Zagreb, Croatia"),
                         offer(2, "Contracting Expert", "Athens, Greece"),
                         offer(3, "BI Developer", "Little Rock, Arkansas, United States"),
                         offer(4, "QA Engineer", "Bulgaria, Croatia, Poland"),
                         offer(5, "Field Service Technician", "Berlin, Colebrook, Keene")]}
    recipe = {"type": "ats", "ats": "recruitee", "config": {"subdomain": "bi"}, "keep_country": "Croatia"}
    ctx = _ctx({r"bi\.recruitee\.com/api/offers": lambda u: json.dumps(offers)}, recipe=recipe)
    listing = execute_recipe(ctx, recipe)
    assert [d.title for d in listing.drafts] == ["Online Gaming Product Specialist", "QA Engineer"]
    assert {d.country for d in listing.drafts} == {"Croatia"} and listing.complete


def test_keep_country_drops_a_location_less_job_whose_title_names_another_country():
    # Shiji's Zoho board: a remote job has no city or country, so it was kept as Croatian, "(Indonesia)" and all
    items = {"data": [{"id": 1, "t": "Business Development Representative (Indonesia)", "loc": None},
                      {"id": 2, "t": "Java Developer", "loc": None},
                      {"id": 3, "t": "Remote Engineer (EU)", "loc": None},
                      {"id": 4, "t": "Support Engineer", "loc": "Zagreb"}]}
    recipe = {"type": "json_api", "url": "https://shiji.example/api/jobs", "items_path": "data",
              "fields": {"id": "id", "title": "t", "url": "https://shiji.example/jobs/{id}", "location": "loc"},
              "keep_country": "Croatia"}
    ctx = _ctx({r"shiji\.example/api/jobs": lambda u: json.dumps(items)}, recipe=recipe)
    drafts = execute_recipe(ctx, recipe).drafts
    assert [d.title for d in drafts] == ["Java Developer", "Remote Engineer (EU)", "Support Engineer"]


def test_an_eightfold_search_with_a_list_of_places_and_a_unix_timestamp():
    # Ericsson's board (Eightfold PCSX): every job lists several cities, and the date is seconds since 1970
    found = {"data": {"count": 2, "positions": [
        {"id": 7, "name": "UDM Support Solution Architect", "positionUrl": "/careers/job/7", "postedTs": 1797847666,
         "standardizedLocations": ["Zagreb, HR", "Warsaw, Masovian Voivodeship, PL"]},
        {"id": 8, "name": "Network Engineer", "positionUrl": "/careers/job/8", "postedTs": 1797847666000,
         "standardizedLocations": ["Warsaw, Masovian Voivodeship, PL", "Budapest, HU"]}]}}
    recipe = {"type": "json_api", "url": "https://jobs.eric.example/api/pcsx/search?location=Croatia",
              "items_path": "data.positions", "keep_country": "Croatia",
              "fields": {"id": "id", "title": "name", "url": "https://jobs.eric.example{positionUrl}",
                         "location": "standardizedLocations", "posted_at": "postedTs"}}
    ctx = _ctx({r"eric\.example/api": lambda u: json.dumps(found)}, recipe=recipe)
    [d] = execute_recipe(ctx, recipe).drafts
    assert (d.title, d.location, d.city) == ("UDM Support Solution Architect",
                                             "Zagreb, HR; Warsaw, Masovian Voivodeship, PL", "Zagreb")
    assert d.posted_at is not None and d.posted_at.year == 2026 and d.url == "https://jobs.eric.example/careers/job/7"


def test_a_json_ld_stub_gives_way_to_the_description_on_the_page():
    card = '<a class="card" href="/vacancies/java-developer/">Java Developer</a>'
    body = "We build fleet software in Kotlin and Java. " * 8
    page = f"""<script type="application/ld+json">{{"@type":"JobPosting","title":"Java Developer",
      "description":"What it’s like to work at Intellias"}}</script>
      <main><div class="right fdc flex"><h2>Responsibilities</h2><p>{body}</p></div></main>"""
    recipe = {"type": "html_css", "list_url": "https://career.ias.com/vacancies", "item_selector": "a.card",
              "fields": {"title": {"sel": "."}, "url": {"sel": ".", "attr": "href"}},
              "detail": {"description_selector": ".right.fdc.flex"}}
    ctx = _ctx({r"/vacancies$": lambda u: card, r"/vacancies/java": lambda u: page}, recipe=recipe)
    d = CareersAdapter().detail(ctx, execute_recipe(ctx, recipe).drafts[0])
    assert d.description.startswith("Responsibilities") and "fleet software" in d.description
    assert d.details_complete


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


def test_discovery_leaves_a_source_switched_off_on_purpose_off_but_adds_a_new_board(db):
    from jobradar.ats.detect import AtsRef
    from jobradar.db.models import Company, Source
    from jobradar.discovery.finder import FinderResult, apply_finder_result

    with db.session_scope() as s:
        c = Company(name="Daxima", norm_name="daxima", status="active", website="https://www.daxima.com")
        s.add(c)
        s.flush()
        off = Source(key="careers:daxima.com", name="Daxima (careers page)", kind="careers", adapter="careers",
                     company_id=c.id, recipe_version=0, enabled=False, health="disabled",
                     recipe={"type": "llm_extract", "url": "https://daxima.com/careers/", "auto": True})
        s.add(off)
        s.flush()
        cid, off_id = c.id, off.id
    page = FinderResult(careers_url="https://daxima.com/careers/")
    assert apply_finder_result(cid, page) == "left switched off: careers:daxima.com (disabled)"
    with db.session_scope() as s:
        assert (s.get(Source, off_id).enabled, s.get(Source, off_id).health) == (False, "disabled")
    # a job board the company starts using is still picked up
    board = FinderResult(ats=AtsRef("greenhouse", {"token": "daxima"}), careers_url="https://daxima.com/careers/")
    assert apply_finder_result(cid, board) == "ats:greenhouse"


def test_a_foreign_companys_page_keeps_only_jobs_it_places_in_croatia(monkeypatch):
    from types import SimpleNamespace

    from jobradar.agent import runner

    jobs = [{"title": ".NET developer", "url": None, "location": "Beograd", "description": "C#"},
            {"title": "Junior analyst", "url": None, "location": None, "description": "SQL"},
            {"title": "Java developer", "url": None, "location": "Zagreb", "description": "Spring"}]
    monkeypatch.setattr(runner, "run_claude", lambda *a, **k: SimpleNamespace(
        data={"jobs": jobs, "no_openings_statement": False}))
    recipe = {"type": "llm_extract", "url": "https://petrol.example/karijera", "keep_country": "Croatia",
              "assume_croatia": False, "allow_empty": True}
    ctx = _ctx({r"petrol\.example": lambda u: "<main>Karijera</main>"}, recipe=recipe)
    drafts = execute_recipe(ctx, recipe).drafts
    assert [(d.title, d.country) for d in drafts] == [("Java developer", "Croatia")]
    # without the flag, the job that names no place is taken for a Croatian one
    del recipe["assume_croatia"]
    assert [d.title for d in execute_recipe(ctx, recipe).drafts] == ["Junior analyst", "Java developer"]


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


def test_llm_extract_reads_long_pages_and_a_cut_one_closes_nothing(monkeypatch):
    """Haiku read 12,000 characters of a careers page, and the listing still counted as complete: on 12 of 303 pages
    (up to 54,000 characters) a job further down could go unseen, or be closed while still listed."""
    prompts = []

    class Res:
        def __init__(self, data):
            self.data = data

    def fake_claude(prompt, **kw):
        prompts.append(prompt)
        return Res({"jobs": [{"title": "Java Developer", "url": "/karijere/java"}], "no_openings_statement": False})

    monkeypatch.setattr("jobradar.agent.runner.run_claude", fake_claude)
    para = "<p>We value people who care about their craft and each other.</p>"  # 61 characters of text
    long_page = f"<main>{para * 400}<h3>Senior Kotlin Developer</h3></main>"  # ~25,000 characters
    huge_page = f"<main>{para * 1200}</main>"  # ~74,000 characters
    router = FakeRouter({r"long\.hr": lambda u: long_page, r"huge\.hr": lambda u: huge_page})
    out = execute_recipe(_ctx(router.routes), {"type": "llm_extract", "url": "https://long.hr/karijere"})
    assert "Senior Kotlin Developer" in prompts[-1] and out.complete and not out.notes
    out = execute_recipe(_ctx(router.routes), {"type": "llm_extract", "url": "https://huge.hr/karijere"})
    assert [d.title for d in out.drafts] == ["Java Developer"]
    assert not out.complete and "cut at 60,000 of" in out.notes[0], "jobs past the cut aren't missing"


def test_an_empty_page_the_agent_confirmed_is_a_listing_of_no_jobs():
    """"allow_empty" is the agent's answer to a company with no openings, and save_recipe asks for it; until
    2026-12-25 an html_css recipe raised on the empty page even so, so the recipe failed its own test."""
    recipe = {"type": "html_css", "list_url": "https://acme.hr/karijere", "item_selector": ".job-card",
              "fields": {"title": {"sel": "h3"}, "url": {"sel": "a", "attr": "href"}}}
    ctx = _ctx({r"acme\.hr": lambda u: "<html><body><p>Trenutno nema otvorenih pozicija.</p></body></html>"})
    with pytest.raises(RecipeError):
        execute_recipe(ctx, recipe)
    listing = execute_recipe(ctx, {**recipe, "allow_empty": True})
    assert listing.drafts == [] and listing.complete


def test_a_missing_page_past_the_first_ends_the_list():
    """Past their last page some sites and APIs answer 404: the list ended on the page before, and until 2026-12-25
    the run failed instead. A missing first page is still a broken recipe."""
    recipe = {"type": "html_css", "list_url": "https://acme.hr/jobs", "item_selector": ".job",
              "fields": {"title": {"sel": "a"}, "url": {"sel": "a", "attr": "href"}},
              "pagination": {"param": "page", "start": 1, "max_pages": 10}}
    ctx = _ctx({r"acme\.hr/jobs$": lambda u: '<div class="job"><a href="/jobs/1">Java Developer</a></div>'})
    listing = execute_recipe(ctx, recipe)
    assert [d.title for d in listing.drafts] == ["Java Developer"] and listing.complete
    with pytest.raises(RecipeError):
        execute_recipe(_ctx({}), recipe)

    api = {"type": "json_api", "url": "https://api.acme.hr/jobs", "items_path": "data",
           "fields": {"id": "id", "title": "name"}, "pagination": {"param": "page", "start": 1, "max_pages": 10}}
    ctx = _ctx({r"jobs\?page=1$": lambda u: json.dumps({"data": [{"id": 1, "name": "Java Dev"}]})})
    listing = execute_recipe(ctx, api)
    assert [d.external_id for d in listing.drafts] == ["1"] and listing.complete and len(ctx.router.calls) == 2
    with pytest.raises(RecipeError):
        execute_recipe(_ctx({}), api)


def test_a_typo_in_a_link_costs_that_link_only():
    """A link like "http://www.acme.hr]" (typos like it are on real pages) made urljoin raise, failing the run."""
    recipe = {"type": "html_css", "list_url": "https://acme.hr/karijere", "item_selector": ".job-card",
              "fields": {"title": {"sel": "h3"}, "url": {"sel": "a", "attr": "href"}},
              "pagination": {"next_selector": "a.next", "max_pages": 3}}
    page = ('<div class="job-card"><h3>Java Developer</h3><a href="/karijere/java">Više</a></div>'
            '<div class="job-card"><h3>QA Engineer</h3><a href="http://www.acme.hr]/qa">Više</a></div>'
            '<a class="next" href="http://acme.hr]/karijere?page=2">Next</a>')
    listing = execute_recipe(_ctx({r"acme\.hr/karijere$": lambda u: page}), recipe)
    assert [d.title for d in listing.drafts] == ["Java Developer", "QA Engineer"]
    assert listing.drafts[0].url == "https://acme.hr/karijere/java"
    assert not listing.complete, "the next page couldn't be read: the jobs it lists aren't missing"


def test_a_repair_that_waits_for_claude_keeps_the_source_running(db, monkeypatch):
    """A session put off (a usage window, Claude down) left the source "needs_learning", which is never read: a
    degraded source whose recipe still worked stopped being scraped while it waited."""
    from datetime import timedelta

    from test_ingest import _make_source

    from jobradar.agent.runner import ClaudeUnavailable
    from jobradar.careers import learn
    from jobradar.db.models import Source
    from jobradar.util import utcnow

    recipe = {"type": "html_css", "list_url": "https://acme.hr/karijere", "item_selector": ".job"}
    sid = _make_source(db, key="careers:acme.hr", adapter="careers", kind="careers", recipe=recipe, health="degraded")

    def down(*a, **kw):
        raise ClaudeUnavailable("Claude unavailable (learn): Failed to authenticate", utcnow() + timedelta(minutes=30))

    monkeypatch.setattr(learn, "run_claude", down)
    with pytest.raises(ClaudeUnavailable):
        learn.learn_source(sid, router=FakeRouter(), repair=True)
    with db.session_scope() as s:
        assert s.get(Source, sid).health == "degraded"
