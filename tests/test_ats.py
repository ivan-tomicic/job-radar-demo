from __future__ import annotations

import re

from conftest import FakeRouter, fixture_text

from jobradar.ats.adapters import BambooHRAdapter, GreenhouseAdapter, TalentLyftAdapter, WorkableAdapter, tl_job_code
from jobradar.ats.detect import detect_ats
from jobradar.careers.jsonld import draft_from_jobposting, job_postings
from jobradar.sources.base import PostingDraft, RunContext


def test_detect_ats_variants():
    assert detect_ats('<a href="https://boards.greenhouse.io/microblink/jobs/4016762007">').config == {"token": "microblink"}
    assert detect_ats("https://job-boards.eu.greenhouse.io/acme").ats == "greenhouse"
    assert detect_ats("https://jobs.eu.lever.co/infinum/abc").config == {"site": "infinum", "region": "eu"}
    assert detect_ats("https://apply.workable.com/reversinglabs/j/78A1302027/").config == {"subdomain": "reversinglabs"}
    assert detect_ats("https://decode.bamboohr.com/careers/110?source=x").config == {"subdomain": "decode"}
    wd = detect_ats("https://infobip.wd3.myworkdayjobs.com/en-US/InfobipCareers")
    assert wd.ats == "workday" and wd.config == {"tenant": "infobip", "wd": "wd3", "site": "InfobipCareers"}
    assert detect_ats("https://acme.jobs.personio.de/job/123").config == {"subdomain": "acme", "tld": "de"}
    assert detect_ats("https://king-ict.talentlyft.com/").ats == "talentlyft"
    assert detect_ats("https://www.example.hr/karijere") is None
    # apply.workable.com/j/<code> is a job link, not an account
    assert detect_ats("https://apply.workable.com/j/78A1302027") is None


def test_greenhouse_fixture():
    r = FakeRouter({r"greenhouse": "ats/greenhouse_microblink.json"})
    lst = GreenhouseAdapter().listing(RunContext(router=r, source_key="greenhouse:microblink", config={"token": "microblink"}))
    assert lst.complete and len(lst.drafts) == 7
    android = next(d for d in lst.drafts if "Android" in d.title)
    assert android.city == "Zagreb" and android.country == "Croatia" and android.details_complete
    assert "&lt;" not in android.description and len(android.description) > 500
    us = next(d for d in lst.drafts if d.location == "United States")
    assert us.country == "USA"


def test_workable_fixture():
    r = FakeRouter({r"workable": "ats/workable_reversinglabs.json"})
    lst = WorkableAdapter().listing(RunContext(router=r, source_key="workable:rl", config={"subdomain": "reversinglabs"}))
    assert len(lst.drafts) == 9
    zg = [d for d in lst.drafts if d.country == "Croatia"]
    assert zg and all(d.city == "Zagreb" for d in zg)
    assert any(d.remote_type == "remote" for d in lst.drafts)
    assert lst.drafts[0].company_name  # account name from the feed


def test_bamboohr_fixture_and_detail():
    r = FakeRouter({r"careers/list": "ats/bamboohr_decode_list.json", r"careers/110/detail": "ats/bamboohr_decode_110.json"})
    ctx = RunContext(router=r, source_key="bamboohr:decode", config={"subdomain": "decode", "company_name": "DECODE"})
    a = BambooHRAdapter()
    lst = a.listing(ctx)
    assert len(lst.drafts) == 8 and lst.drafts[0].company_name == "DECODE"
    oa = next(d for d in lst.drafts if d.external_id == "110")
    assert oa.title == "Open application" and oa.city == "Zagreb"
    out = a.detail(ctx, oa)
    assert out.details_complete and out.posted_at.year == 2024


def test_jsonld_jobposting():
    html = """<html><script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"Organization"},
    {"@type":"JobPosting","title":"Backend Developer (Python)","datePosted":"2026-11-01","validThrough":"2026-12-01T00:00",
     "hiringOrganization":{"@type":"Organization","name":"Acme d.o.o."},"jobLocation":{"@type":"Place","address":
     {"addressLocality":"Zagreb","addressCountry":"HR"}},"jobLocationType":"TELECOMMUTE","employmentType":["FULL_TIME"],
     "baseSalary":{"currency":"EUR","value":{"minValue":2000,"maxValue":3000,"unitText":"MONTH"}},
     "description":"&lt;p&gt;FastAPI &amp;amp; PostgreSQL&lt;/p&gt;","identifier":{"value":"BE-42"}}]}</script></html>"""
    jobs = job_postings(html)
    assert len(jobs) == 1
    d = draft_from_jobposting(jobs[0], "https://acme.hr/karijere")
    assert (d.external_id, d.title, d.company_name, d.city, d.remote_type) == ("BE-42", "Backend Developer (Python)", "Acme d.o.o.", "Zagreb", "remote")
    assert (d.salary_min, d.salary_max, d.salary_currency, d.salary_period) == (2000.0, 3000.0, "EUR", "month")
    assert "FastAPI" in d.description and d.expires_at.month == 12


def test_workday_nested_location_facets():
    from jobradar.ats.adapters import _croatia_facets

    facets = [
        {"facetParameter": "jobFamilyGroup", "values": [{"descriptor": "Software", "id": "sw"}]},
        {"facetParameter": "locationMainGroup", "values": [
            {"facetParameter": "locationCountry", "values": [{"descriptor": "Croatia", "id": "hr"}, {"descriptor": "Spain", "id": "es"}]},
            {"facetParameter": "primaryLocation", "values": [{"descriptor": "Zagreb (Croatia)", "id": "zg"}]},
        ]},
    ]
    assert _croatia_facets(facets, ["croatia", "zagreb"]) == {"locationCountry": ["hr"]}


def test_workday_remembers_the_croatia_facet_and_keeps_pages_when_a_later_one_fails():
    import json

    from jobradar.ats.adapters import WorkdayAdapter
    from jobradar.fetch.types import FetchError, FetchResult
    from jobradar.sources.base import RunContext

    facets = [{"facetParameter": "locationMainGroup", "values": [{"facetParameter": "locationCountry", "values": [
        {"descriptor": "Croatia", "id": "hr1", "count": 25}, {"descriptor": "Serbia", "id": "rs1", "count": 9}]}]}]
    bodies: list[dict] = []

    class Router:
        def get(self, url, **kw):
            body = kw.get("body") or {}
            bodies.append(body)
            if body.get("offset") == 20:
                raise FetchError("brightdata error 200: Evaluation failed: TypeError: Failed to fetch", provider="brightdata")
            jobs = [{"title": f"Engineer {i}", "externalPath": f"/job/Zagreb/Engineer_JR{i}", "locationsText": "Zagreb, Croatia"}
                    for i in range(20)]
            return FetchResult(url=url, provider="fake", status=200,
                               text=json.dumps({"total": 25, "facets": facets, "jobPostings": jobs}))

    cfg = {"tenant": "infobip", "wd": "wd3", "site": "InfobipCareers", "company_name": "Infobip"}
    listing = WorkdayAdapter().listing(RunContext(router=Router(), source_key="workday:infobip", config=cfg))
    assert len(listing.drafts) == 20 and not listing.complete, "the first page is kept; nothing will be closed"
    assert listing.config_patch == {"learned_facets": {"locationCountry": ["hr1"]}}
    assert [b.get("appliedFacets") for b in bodies] == [{}, {"locationCountry": ["hr1"]}, {"locationCountry": ["hr1"]}]

    bodies.clear()
    WorkdayAdapter().listing(RunContext(router=Router(), source_key="workday:infobip",
                                        config={**cfg, **listing.config_patch}))
    assert bodies[0]["appliedFacets"] == {"locationCountry": ["hr1"]}, "the next run starts with the facet: one request less"


WD_SITEMAP = """<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
<url><loc>https://infobip.wd3.myworkdayjobs.com/InfobipCareers/job/Zagreb-Croatia/Mid-Backend-Engineer---Java_JR105111-1</loc></url>
<url><loc>https://infobip.wd3.myworkdayjobs.com/InfobipCareers/job/Vodnjan-Croatia/DevOps-Engineer_JR103733</loc></url>
<url><loc>https://infobip.wd3.myworkdayjobs.com/InfobipCareers/job/Sao-Paulo-Brazil/Software-Engineer_JR105161</loc></url>
<url><loc>https://infobip.wd3.myworkdayjobs.com/InfobipCareers/job/Digital-Customer-Success-Associate_JR104805</loc></url>
<url><loc>https://infobip.wd3.myworkdayjobs.com/InfobipCareers/job/Tuzla-BiH/Product-Manager_JR104999</loc></url>
</urlset>"""


def test_workday_reads_the_sitemap_when_the_jobs_api_fails():
    import pytest

    from jobradar.ats.adapters import WorkdayAdapter
    from jobradar.fetch.types import FetchError, FetchResult

    class Router:
        def __init__(self, sitemap: str | None):
            self.sitemap, self.urls = sitemap, []

        def get(self, url, **kw):
            self.urls.append(url)
            if kw.get("method") == "POST":
                raise FetchError("brightdata error 200: Evaluation failed: TypeError: Failed to fetch", provider="brightdata")
            if self.sitemap is None:
                return FetchResult(url=url, provider="fake", status=404, text="")
            return FetchResult(url=url, provider="fake", status=200, text=self.sitemap)

    cfg = {"tenant": "infobip", "wd": "wd3", "site": "InfobipCareers", "company_name": "Infobip"}
    router = Router(WD_SITEMAP)
    ctx = RunContext(router=router, source_key="workday:infobip", config=cfg, known_ids={"JR104999"})
    listing = WorkdayAdapter().listing(ctx)
    assert router.urls[-1] == "https://infobip.wd3.myworkdayjobs.com/InfobipCareers/siteMap.xml"
    assert listing.complete is False and "siteMap.xml" in listing.notes[0], "nothing gets closed"
    by_id = {d.external_id: d for d in listing.drafts}
    assert set(by_id) == {"JR105111-1", "JR103733", "JR104999"}, "jobs in Croatia, and known ones wherever they are"
    new = by_id["JR105111-1"]
    assert (new.title, new.city, new.country, new.stub) == ("Mid Backend Engineer Java", "Zagreb", "Croatia", False)
    assert new.url == "https://infobip.wd3.myworkdayjobs.com/en-US/InfobipCareers/job/Zagreb-Croatia/Mid-Backend-Engineer---Java_JR105111-1"
    assert new.raw["path"] == "/job/Zagreb-Croatia/Mid-Backend-Engineer---Java_JR105111-1", "the API path, for detail()"
    assert by_id["JR104999"].stub, "a known job is only marked as still listed"

    with pytest.raises(FetchError):  # the sitemap failing too: the run fails as before
        WorkdayAdapter().listing(RunContext(router=Router(None), source_key="workday:infobip", config=cfg))


def test_workday_detail_gives_the_real_title():
    import json

    from jobradar.ats.adapters import WorkdayAdapter

    info = {"jobPostingInfo": {"title": "Mid Data Backend Engineer", "jobDescription": "<p>Java, Kafka</p>",
                               "startDate": "2026-12-01", "timeType": "Full time"}}
    r = FakeRouter({r"/wday/cxs/infobip/InfobipCareers/job/": lambda u: json.dumps(info)})
    cfg = {"tenant": "infobip", "wd": "wd3", "site": "InfobipCareers"}
    draft = PostingDraft(external_id="JR105111-1", url="u", title="Mid Backend Engineer Java",
                         raw={"path": "/job/Zagreb-Croatia/Mid-Backend-Engineer---Java_JR105111-1"})
    out = WorkdayAdapter().detail(RunContext(router=r, source_key="workday:infobip", config=cfg), draft)
    assert (out.title, out.details_complete) == ("Mid Data Backend Engineer", True)


# ---------------------------------------------------------------- TalentLyft

KING_ICT = {"subdomain": "king-ict", "company_name": "KING ICT"}


def test_talentlyft_job_codes_and_detection():
    assert tl_job_code("https://king-ict.talentlyft.com/jobs/network-engineer-mz-ckvD") == "ckvD"
    assert tl_job_code("https://karijere.in2.eu/cwn-efg/jobs/otvorene-molbe-cF1") == "cF1"  # custom domain, sub-site
    assert tl_job_code("https://abysalto.talentlyft.com/jobs/net-developer-mf-cgXp_4825183") == "cgXp"  # one city's copy
    assert tl_job_code("https://king-ict.talentlyft.com/blog/aktivmanager-lP") is None
    assert tl_job_code("https://karijere.in2.eu/cwn-efg") is None
    assert detect_ats("https://King-ICT.talentlyft.com/").config == {"subdomain": "king-ict"}
    # a custom-domain career site still names its board
    assert detect_ats("https://karijera.altpro.com/", "window.tlApp = { appPath: 'https://altpro.talentlyft.com' }").config == {"subdomain": "altpro"}
    widget = ("<div id=\"talentlyftWidget\"></div><script src=\"https://widget.talentlyft.com/widget.js\"></script>"
              "<script>window.tlOptions = {companyId:'59AD44A6-F6F7-4D23-A708-C8DA96A2B7D1', language: 'en'};</script>")
    ref = detect_ats(widget)
    assert (ref.ats, ref.config, ref.key_suffix) == ("talentlyft", {"company_id": "59ad44a6-f6f7-4d23-a708-c8da96a2b7d1"}, "59ad44a6")
    assert detect_ats('<script src="https://widget.talentlyft.com/widget.js"></script>') is None  # names no board


def test_talentlyft_board_from_its_sitemap():
    r = FakeRouter({r"king-ict\.talentlyft\.com/sitemap\.xml$": "talentlyft/kingict_sitemap.xml",
                    r"/jobs/-cmhU$": "talentlyft/kingict_job.html"})
    ctx = RunContext(router=r, source_key="talentlyft:king-ict", config=KING_ICT, known_ids={"clvU"})
    lst = TalentLyftAdapter().listing(ctx)
    by_code = {d.external_id: d for d in lst.drafts}
    # 23 URLs: 17 jobs, three under the /smartenergy sub-site; the root, sub-site pages and a blog post are no jobs
    assert lst.complete and len(by_code) == 17 and "lP" not in by_code
    ne = by_code["ckvD"]
    assert (ne.title, ne.company_name, ne.stub) == ("Network engineer (m/ž)", "KING ICT", False)
    assert ne.url == "https://king-ict.talentlyft.com/jobs/network-engineer-mz-ckvD" and ne.raw["lastmod"].startswith("2026-11-02")
    assert by_code["cl8u"].url == "https://king-ict.talentlyft.com/smartenergy/jobs/razvojni-inzenjer-za-led-proizvode-mz-cl8u"
    assert by_code["clvU"].stub  # already stored with its page's title: only "still listed"
    # /jobs/-cmhU spells no title: its page is read during the listing (the fixture is another job's page)
    assert by_code["cmhU"].title == "Network Engineer (m/ž)" and by_code["cmhU"].details_complete
    assert len(r.calls) == 2


def test_talentlyft_job_page_gives_title_and_description():
    page = fixture_text("talentlyft/kingict_job.html")
    url = "https://king-ict.talentlyft.com/jobs/network-engineer-mz-ckvD"
    a = TalentLyftAdapter()
    ctx = RunContext(router=FakeRouter({r"/jobs/network-engineer": lambda u: page}), source_key="talentlyft:king-ict", config=KING_ICT)
    d = a.detail(ctx, PostingDraft(external_id="ckvD", url=url, title="Network engineer (m/ž)", company_name="KING ICT",
                                   raw={"lastmod": "2026-11-02T08:17:27.2+00:00"}))
    assert d.title == "Network Engineer (m/ž)" and d.details_complete and "Core Network Engineering" in d.description
    assert (d.city, d.country, d.employment_type, d.posted_at.date().isoformat()) == ("Zagreb", "Croatia", "FULL_TIME", "2026-11-02")
    # a theme without JSON-LD: the job's text block
    bare = re.sub(r'<script type="application/ld\+json">.*?</script>', "", page, flags=re.S)
    ctx = RunContext(router=FakeRouter({r"/jobs/": lambda u: bare}), source_key="talentlyft:king-ict", config=KING_ICT)
    d = a.detail(ctx, PostingDraft(external_id="ckvD", url=url, title="Network engineer (m/ž)", raw={"lastmod": "2026-11-02T08:17:27.2+00:00"}))
    assert d.details_complete and "Core Network Engineering" in d.description and d.posted_at.day == 2


def test_talentlyft_custom_domain_board():
    r = FakeRouter({r"in2\.talentlyft\.com/sitemap\.xml$": "talentlyft/in2_sitemap.xml"})
    lst = TalentLyftAdapter().listing(RunContext(router=r, source_key="talentlyft:in2", config={"subdomain": "in2"}))
    codes = [d.external_id for d in lst.drafts]
    # 19 URLs on karijere.in2.eu: 16 jobs (four on the /cwn-efg sub-site), the root and two sub-site pages
    assert len(codes) == 16 == len(set(codes)) and "93x" in codes
    assert all(d.url.startswith("https://karijere.in2.eu/") for d in lst.drafts)


def test_talentlyft_widget_api_one_posting_per_job():
    r = FakeRouter({r"api\.talentlyft\.com/public/convert/job_ads": "talentlyft/abysalto_api.json"})
    cfg = {"company_id": "59ad44a6-f6f7-4d23-a708-c8da96a2b7d1", "company_name": "Abysalto"}
    lst = TalentLyftAdapter().listing(RunContext(router=r, source_key="talentlyft:59ad44a6", config=cfg))
    assert "companyId=59ad44a6" in r.calls[0] and len(r.calls) == 1
    # 11 rows: three jobs are listed once per city
    assert lst.complete and len(lst.drafts) == 8
    net = next(d for d in lst.drafts if d.external_id == "cgXp")
    assert (net.title, net.location, net.remote_type) == (".NET Developer (m/f)", "Zagreb, Croatia / Split, Croatia", "hybrid")
    assert net.url == "https://abysalto.talentlyft.com/jobs/net-developer-mf-cgXp" and not net.tags  # "Other" is no department
