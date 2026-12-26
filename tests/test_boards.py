from __future__ import annotations

import re

from conftest import FakeRouter, fixture_text

from jobradar.sources.base import PostingDraft, RunContext
from jobradar.sources.boards import (
    JobertyAdapter,
    LinkedInAdapter,
    MojPosaoAdapter,
    PosaoHrAdapter,
    joberty_draft,
    mojposao_drafts_from_search,
    parse_linkedin_detail,
    parse_linkedin_search,
    parse_posaohr_detail,
    parse_posaohr_listing,
    parse_posaohr_rss,
)

# ------------------------------------------------------------------ LinkedIn


def test_linkedin_search_cards():
    drafts = parse_linkedin_search(fixture_text("linkedin/search_developer_p0.html"))
    assert len(drafts) == 10
    first = drafts[0]
    assert first.external_id.isdigit()
    assert first.url == f"https://www.linkedin.com/jobs/view/{first.external_id}/"
    assert first.title and first.company_name
    assert all(d.posted_at is not None for d in drafts)
    assert any(d.city == "Zagreb" and d.country == "Croatia" for d in drafts)
    hibob = next(d for d in drafts if d.company_name == "HiBob")
    assert hibob.company_url == "https://www.linkedin.com/company/hibob"


def test_linkedin_detail():
    d = parse_linkedin_detail(fixture_text("linkedin/job_4488169797.html"))
    assert len(d["description"]) > 1500
    assert "Global Payments" in d["description"] or "payments" in d["description"].lower()
    assert d["criteria"]["Employment type"] == "Full-time"
    assert "applicants" in d["applicants"]


def _li_pages(pages: dict[int, str]):
    """A search endpoint that serves `pages` by start offset and an empty page past the last one."""
    def serve(url: str) -> str:
        return pages.get(int(re.search(r"start=(\d+)", url).group(1)), "")
    return serve


def test_linkedin_listing_reads_every_page_of_the_window():
    """Results come by relevance, not date: a page of known jobs can be followed by a page with a new one."""
    p0 = fixture_text("linkedin/search_developer_p0.html")
    p1 = p0.replace("jobPosting:", "jobPosting:9")  # ten other jobs
    router = FakeRouter({r"seeMoreJobPostings": _li_pages({0: p0, 10: p1})})
    known = {d.external_id for d in parse_linkedin_search(p0)}
    ctx = RunContext(router=router, source_key="linkedin:hr", known_ids=known,
                     config={"queries": [{"keywords": "developer"}], "max_pages": 4})
    listing = LinkedInAdapter().listing(ctx)
    assert len(listing.drafts) == 20, "page 2's new jobs are found although page 1 held only known ones"
    assert listing.complete is False
    assert len(router.calls) == 3, "stops at the first empty page"

    router = FakeRouter({r"seeMoreJobPostings": "linkedin/search_developer_p0.html"})
    ctx = RunContext(router=router, source_key="linkedin:hr", config={"queries": [{"keywords": "developer"}], "max_pages": 4})
    LinkedInAdapter().listing(ctx)
    assert len(router.calls) == 4, "never more than max_pages"


def test_linkedin_one_failed_query_keeps_the_others():
    import pytest

    from jobradar.fetch.types import FetchError

    p0 = fixture_text("linkedin/search_developer_p0.html")
    inner = FakeRouter({r"keywords=good": _li_pages({0: p0})})

    class Router:
        def get(self, url, **kw):
            if "keywords=bad" in url:
                raise FetchError("brightdata error 200: request timeout", provider="brightdata")
            return inner.get(url, **kw)

    cfg = {"queries": [{"name": "bad", "keywords": "bad"}, {"name": "good", "keywords": "good"}], "max_pages": 4}
    ctx = RunContext(router=Router(), source_key="linkedin:hr", config=cfg)
    listing = LinkedInAdapter().listing(ctx)
    assert len(listing.drafts) == 10 and listing.complete is False
    assert any("'bad'" in n and "failed" in n for n in ctx.log)

    cfg = {"queries": [{"name": "bad", "keywords": "bad"}, {"name": "bad2", "keywords": "bad"}], "max_pages": 4}
    with pytest.raises(FetchError):  # nothing came back at all: still a failed run
        LinkedInAdapter().listing(RunContext(router=Router(), source_key="linkedin:hr", config=cfg))


def test_linkedin_detail_enrichment():
    router = FakeRouter({r"jobPosting/4488169797": "linkedin/job_4488169797.html"})
    ctx = RunContext(router=router, source_key="linkedin:hr")
    draft = PostingDraft(external_id="4488169797", url="u", title="Software Developer")
    out = LinkedInAdapter().detail(ctx, draft)
    assert out.details_complete and out.employment_type == "Full-time"


# ------------------------------------------------------------------ MojPosao


def test_mojposao_it_search_complete():
    drafts, pages = mojposao_drafts_from_search(fixture_text("mojposao/search_it_p1.html"))
    assert pages == 1
    assert len(drafts) == 86
    assert all(d.title and d.company_name and d.posted_at for d in drafts)
    java = next(d for d in drafts if "Java" in d.title)
    assert java.url.startswith("https://mojposao.hr/posao/")
    assert java.salary_min is None  # 0/0 means "not stated"


def test_mojposao_listing_and_detail():
    router = FakeRouter(
        {
            r"pretraga-poslova": "mojposao/search_it_p1.html",
            r"/posao/25d49dc6": "mojposao/job_it_analiticar.html",
        }
    )
    ctx = RunContext(router=router, source_key="mojposao:it", config={"positions": [11]})
    listing = MojPosaoAdapter().listing(ctx)
    assert listing.complete and len(listing.drafts) == 86
    draft = PostingDraft(external_id="25d49dc6-d6bb-11f1-8b88-0280a8fb46bd", url="https://mojposao.hr/posao/25d49dc6-d6bb-11f1-8b88-0280a8fb46bd/it-analiticar-m-z", title="IT Analitičar")
    out = MojPosaoAdapter().detail(ctx, draft)
    assert out.details_complete
    assert out.remote_type == "onsite"
    assert out.apply_url == "https://jobs.intesasanpaolo.com/job-invite/42376/"
    assert out.raw["root_position"] == "IT, telekomunikacije"
    assert "SQL" in out.description


# ------------------------------------------------------------------ Posao.hr


def test_posaohr_rss():
    drafts = parse_posaohr_rss(fixture_text("posaohr/rss_it.xml"))
    assert len(drafts) == 26
    d = drafts[0]
    assert d.company_name == "Lugera Talent Solutions d.o.o."
    assert d.expires_at is not None and d.expires_at.year == 2026
    assert d.posted_at is not None


def test_posaohr_listing_html():
    drafts, pages = parse_posaohr_listing(fixture_text("posaohr/it_p1.html"))
    assert pages == 5
    assert len(drafts) == 26  # sidebar "featured ads" (other categories) are excluded
    java = next(d for d in drafts if d.external_id == "1255983")
    assert java.company_name == "Hrvatski Telekom d.d."
    assert java.city == "Osijek"
    assert java.expires_at is not None
    assert all(d.company_name for d in drafts)


def test_posaohr_detail():
    d = parse_posaohr_detail(fixture_text("posaohr/job_1255983.html"))
    assert d["meta"]["Poslodavac"] == "Hrvatski Telekom d.d."
    assert d["meta"]["Mjesto rada"] == "Osijek"
    assert "Spring Boot" in d["description"]
    assert "font-family" not in d["description"]  # inline <style> stripped


def test_posaohr_adapter_uses_rss_incrementally():
    router = FakeRouter({r"/rss/": "posaohr/rss_it.xml", r"/djelatnosti/": "posaohr/it_p1.html"})
    listing = PosaoHrAdapter().listing(RunContext(router=router, source_key="posaohr:it"))
    assert not listing.complete and len(listing.drafts) == 26
    full = PosaoHrAdapter().listing(RunContext(router=router, source_key="posaohr:it", full_listing=True))
    assert full.complete and len(full.drafts) == 26  # fixture repeats page 1 for every page


# ------------------------------------------------------------------ Joberty


def test_joberty_list_and_detail():
    router = FakeRouter({r"/api/v1/jobs\?": "joberty/jobs_croatia_p0.json", r"/api/v1/jobs/83724": "joberty/job_83724.json"})
    ctx = RunContext(router=router, source_key="joberty:hr", config={"location": "Croatia", "max_pages": 1})
    listing = JobertyAdapter().listing(ctx)
    assert len(listing.drafts) == 10
    first = next(d for d in listing.drafts if d.external_id == "83724")
    assert first.remote_type == "hybrid" and first.country == "Croatia"
    assert first.company_url == "https://www.infobip.com"
    out = JobertyAdapter().detail(ctx, first)
    assert out.details_complete and out.seniority == "Intermediate"
    assert out.raw["aggregated_from"] == "linkedin"


def test_joberty_draft_remote():
    d = joberty_draft({"id": 1, "jobTitle": "Backend Dev", "companyName": "X", "cities": ["Remote (Croatia)"]})
    assert d.remote_type == "remote" and d.url.endswith("/backend-dev/1")


def test_itjobscroatia_listing_and_detail():
    from jobradar.sources.boards import parse_itjobscroatia_detail, parse_itjobscroatia_listing

    drafts = parse_itjobscroatia_listing(fixture_text("itjobscroatia/jobs_p1.html"))
    assert len(drafts) == 15
    gp = next(d for d in drafts if d.external_id == "87233daf-61d3-4d26-a240-c2be16760ad6")
    assert gp.title == "Junior Software Developer" and gp.company_name == "Global Payments Software & Services d.o.o."
    assert gp.seniority == "Junior" and gp.employment_type == "Na neodređeno" and gp.city == "Zagreb"
    assert any(x.expires_at is not None for x in drafts), "deadline '31.12.' becomes an expiry date"
    from jobradar.sources.boards import _itj_salary

    assert _itj_salary("3000 – ∞ EUR") == (3000.0, None) and _itj_salary("1.800 - 2.500 €") == (1800.0, 2500.0)
    d = parse_itjobscroatia_detail(fixture_text("itjobscroatia/job_detail.html"))
    assert "Global Payments" in d["description"]
    assert d["salary_min"] is None, "salaries of 'similar jobs' cards on the page must not leak into this job"
    assert d["posted_at"].date().isoformat() == "2026-11-09", "'Objavljeno 09.11.2026.' in the sidebar"


def test_workable_search_pages_and_drafts():
    from jobradar.sources.boards import WorkableSearchAdapter

    router = FakeRouter({r"pageToken=": "workable/search_croatia_p2.json", r"api/v1/jobs\?location=Croatia$": "workable/search_croatia_p1.json"})
    listing = WorkableSearchAdapter().listing(RunContext(router=router, source_key="workablejobs:hr",
                                                         config={"location": "Croatia"}, baseline=True))
    assert len(router.calls) == 2 and listing.complete and len(listing.drafts) == 26
    rl = next(d for d in listing.drafts if d.company_name == "ReversingLabs")
    assert (rl.title, rl.city, rl.country, rl.remote_type) == ("Senior Software Engineer", "Zagreb", "Croatia", "hybrid")
    assert rl.details_complete and len(rl.description) > 500 and rl.url.startswith("https://jobs.workable.com/view/")
    remote = next(d for d in listing.drafts if d.title.startswith("Ramp-Up Account Manager"))
    assert (remote.location, remote.country, remote.remote_type) == ("Croatia", "Croatia", "remote")

    # incremental run: page one holds nothing new, so it stops there
    known = {d.external_id for d in listing.drafts}
    router = FakeRouter({r"pageToken=": "workable/search_croatia_p2.json", r"location=Croatia$": "workable/search_croatia_p1.json"})
    inc = WorkableSearchAdapter().listing(RunContext(router=router, source_key="workablejobs:hr", known_ids=known))
    assert len(router.calls) == 1 and not inc.complete


def test_cybersecurityjobsite_pages_and_detail():
    from jobradar.sources.boards import CyberSecurityJobsiteAdapter, _csj_salary

    router = FakeRouter({r"/jobs/croatia/$": "cybersecurityjobsite/croatia_p1.html",
                         r"/jobs/croatia/2/$": "cybersecurityjobsite/croatia_p2.html",
                         r"/job/5586339/": "cybersecurityjobsite/job_5586339.html"})
    ad, key = CyberSecurityJobsiteAdapter(), "cybersecurityjobsite:hr"
    listing = ad.listing(RunContext(router=router, source_key=key, config={"path": "/jobs/croatia/"}))
    assert len(router.calls) == 2 and listing.complete and len(listing.drafts) == 22, "two pages: 'Found 22 jobs'"
    rl = next(d for d in listing.drafts if d.external_id == "5586339")
    assert rl.url == "https://www.cybersecurityjobsite.com/job/5586339/senior-security-engineer/"
    assert (rl.title, rl.company_name) == ("Senior Security Engineer", "ReversingLabs")
    assert (rl.city, rl.country) == ("Zagreb", "Croatia")
    assert (rl.salary_min, rl.salary_currency, rl.salary_period) == (2123.0, "EUR", "month")
    assert rl.raw == {"backfill": True}, "a copy of an ad posted elsewhere"
    assert all(d.posted_at is not None for d in listing.drafts), "'39 days ago' becomes a date"
    assert not any(d.salary_text for d in listing.drafts if d.salary_min is None), "'Competitive' is no salary"
    epam = [d for d in listing.drafts if d.company_name == "EPAM"]
    assert len(epam) == 10 and all((d.location, d.city, d.country) == ("Croatia", None, "Croatia") for d in epam)

    d = ad.detail(RunContext(router=router, source_key=key), rl)
    assert d.details_complete and len(d.description) > 3000 and "threat intelligence" in d.description
    assert d.apply_url == "https://apply.workable.com/j/0F8F5C6D50", "the original ad, which dedup joins it to"
    assert (d.posted_at.date().isoformat(), d.expires_at.date().isoformat()) == ("2026-11-10", "2027-01-13")
    assert d.employment_type == "Permanent" and d.tags == ["Security Engineer"]

    assert _csj_salary("£40,000 - £50,000 per annum") == (40000.0, 50000.0, "GBP", "year")
    assert _csj_salary("€50k - €60k") == (50000.0, 60000.0, "EUR", None)
    assert _csj_salary("Competitive") == (None, None, None, None)
