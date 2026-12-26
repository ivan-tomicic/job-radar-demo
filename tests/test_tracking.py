"""Job tracking: one posting per job, closed when the job is, judged on its text, kept while the user is applying."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import ClassVar

from conftest import FakeRouter, fixture_text
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from test_ingest import FakeAdapter, _draft, _make_source, _postings

from jobradar.careers.executor import _title_kinship, execute_recipe, settle_ids
from jobradar.db.models import Company, JobCluster, LLMTask, Posting, Source
from jobradar.pipeline.dedup import name_variant
from jobradar.pipeline.ingest import board_target, run_source
from jobradar.sources.base import Listing, PostingDraft, RunContext, SourceAdapter, register
from jobradar.sources.boards import LinkedInAdapter, linkedin_job_open
from jobradar.util import sha, utcnow


class _Res:
    def __init__(self, data):
        self.data = data


def _fake_extract(monkeypatch, answers: list[list[dict]]) -> list[str]:
    """Claude reading careers pages (llm_extract): the n-th read gets answers[n] (the last one from then on)."""
    prompts: list[str] = []

    def fake(prompt, **kw):
        prompts.append(prompt)
        jobs = answers[min(len(prompts), len(answers)) - 1]
        return _Res({"jobs": [{"url": None, "location": None, "description": None, **j} for j in jobs],
                     "no_openings_statement": not jobs})

    monkeypatch.setattr("jobradar.agent.runner.run_claude", fake)
    return prompts


def _llm_source(db, key="careers:acme.hr", url="https://acme.hr/karijere", **kw) -> int:
    return _make_source(db, key=key, adapter="careers", kind="careers", recipe={"type": "llm_extract", "url": url},
                        **kw)


def _ctx(routes, **kw):
    return RunContext(router=FakeRouter(routes), source_key="careers:acme.hr", config={"company_name": "Acme"}, **kw)


# ------------------------------------------------------------------ closing


@register
class FakePageAdapter(SourceAdapter):
    """A careers page whose reads can come back "unchanged" (as llm_extract's do)."""

    name = "fake_page"
    drafts: ClassVar[list[PostingDraft]] = []
    unchanged: ClassVar[bool] = False
    hashes: ClassVar[list] = []

    def listing(self, ctx: RunContext) -> Listing:
        FakePageAdapter.hashes.append(ctx.config.get("content_hash"))
        if self.unchanged:
            return Listing([], complete=False, unchanged=True, content_hash="h")
        return Listing([PostingDraft(**vars(d)) for d in self.drafts], complete=True, content_hash="h")


def test_an_unchanged_page_still_counts_a_missing_job_as_missing(db):
    """Until 2026-12-21 an unchanged page counted every open posting as listed: a job taken off a page that then
    stayed the same never closed."""
    sid = _make_source(db, key="fake:page", adapter="fake_page", kind="careers")
    FakePageAdapter.hashes, FakePageAdapter.unchanged = [], False
    FakePageAdapter.drafts = [_draft("a", "Java Developer"), _draft("b", "Python Developer")]
    run_source(sid, router=FakeRouter())
    FakePageAdapter.drafts = [_draft("a", "Java Developer")]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        before = s.scalar(select(Posting.last_seen_at).where(Posting.external_id == "a"))
    FakePageAdapter.unchanged = True
    try:
        run_source(sid, router=FakeRouter())
    finally:
        FakePageAdapter.unchanged = False
    snap = _postings(db, sid)
    assert snap["b"][0] == "closed", "missed by the last read and by this one"
    assert snap["a"][:3] == ("open", True, 0)
    with db.session_scope() as s:
        assert s.scalar(select(Posting.last_seen_at).where(Posting.external_id == "a")) > before, "seen again"
    assert FakePageAdapter.hashes == [None, "h", None], "a missed job asks for a fresh read, not the shortcut"


def test_a_job_taken_off_a_careers_page_closes_though_the_page_then_stays_the_same(db, monkeypatch):
    sid = _llm_source(db)
    page = {"html": "<main>Java Developer. Python Developer.</main>"}
    router = FakeRouter({r"acme\.hr": lambda u: page["html"]})
    prompts = _fake_extract(monkeypatch, [[{"title": "Java Developer"}, {"title": "Python Developer"}],
                                          [{"title": "Java Developer"}]])
    java, python = sha("java developer", 20), sha("python developer", 20)
    run_source(sid, router=router)
    page["html"] = "<main>Java Developer.</main>"  # the Python job comes down
    run_source(sid, router=router)
    assert _postings(db, sid)[python][:3] == ("open", True, 1)
    run_source(sid, router=router)  # the same page: read again, since a job is missing from it
    assert len(prompts) == 3 and _postings(db, sid)[python][0] == "closed"
    run_source(sid, router=router)  # nothing missing: the unchanged page isn't paid for again
    assert len(prompts) == 3 and _postings(db, sid)[java][0] == "open"


# ------------------------------------------------------------------ one posting per job


def test_jobs_sharing_a_placeholder_identifier_stay_apart():
    """Acronis's JSON-LD gave all 45 jobs the identifier "~": they were stored as one."""
    objs = [{"@type": "JobPosting", "title": t, "identifier": "~", "url": f"https://acronis.com/jobs/{i}",
             "description": "x" * 50} for i, t in enumerate(("Java Developer", "QA Engineer", "Accountant"))]
    html = f'<script type="application/ld+json">{json.dumps(objs)}</script>'
    out = execute_recipe(_ctx({r"acronis": lambda u: html}), {"type": "jsonld", "list_url": "https://acronis.com/c"})
    assert len({d.external_id for d in out.drafts}) == 3 and "~" not in {d.external_id for d in out.drafts}


def test_cards_sharing_one_link_stay_apart_and_the_stored_one_keeps_its_id():
    """Unikie's cards all link to its Odoo jobs page: two jobs were one posting."""
    link = "https://odoo.unikie.com/jobs"
    html = "".join(f'<div class="job"><h3>{t}</h3><a href="{link}">Apply</a></div>'
                   for t in ("Embedded Engineer", "Rust Developer", "Embedded Engineer"))
    ctx = _ctx({r"unikie": lambda u: html}, known_ids={link}, open_titles={link: "Embedded Engineer"})
    out = execute_recipe(ctx, {"type": "html_css", "list_url": "https://www.unikie.com/careers",
                               "item_selector": ".job", "fields": {"title": {"sel": "h3"}}})
    ids = {d.title: d.external_id for d in out.drafts}
    assert len(out.drafts) == 2, "a card repeated is one job"
    assert ids["Embedded Engineer"] == link and ids["Rust Developer"] != link


def test_api_items_sharing_an_id_stay_apart():
    data = {"jobs": [{"id": 1, "title": "Java Developer"}, {"id": 1, "title": "Go Developer"}]}
    out = execute_recipe(_ctx({r"api": lambda u: json.dumps(data)}),
                         {"type": "json_api", "url": "https://acme.hr/api/jobs", "items_path": "jobs",
                          "fields": {"id": "id", "title": "title"}})
    assert len({d.external_id for d in out.drafts}) == 2


def test_a_careers_page_read_by_claude_tells_jobs_without_a_page_of_their_own_apart(monkeypatch):
    """Neos's jobs came back linked to ".../careers/" (its page is ".../careers") and were one posting; jobs given one
    contact link (Mavenmule, Kodilion) were too."""
    _fake_extract(monkeypatch, [[{"title": "Java Developer", "url": "/careers/"},
                                 {"title": "QA Engineer", "url": "https://www.neos.hr/careers/"},
                                 {"title": "Designer", "url": "/contact"},
                                 {"title": "Product Manager", "url": "/contact"},
                                 {"title": "DevOps Engineer", "url": "/careers/devops"}]])
    page = "https://www.neos.hr/careers"
    out = execute_recipe(_ctx({r"neos": lambda u: "<main>jobs</main>"}), {"type": "llm_extract", "url": page})
    d = {x.title: x for x in out.drafts}
    assert len({x.external_id for x in out.drafts}) == 5
    assert d["Java Developer"].external_id == sha("java developer", 20) and d["Java Developer"].url == page
    assert d["Designer"].url == page, "a shared contact link is no job's page (its text isn't read as the job's)"
    assert d["DevOps Engineer"].external_id == "https://www.neos.hr/careers/devops"


def test_title_kinship():
    assert _title_kinship("Transporter", "Transporter (m/ž)") == 3
    assert _title_kinship("Front-end Developer", "Frontend Developer") == 3, "spelling variants are one title"
    assert _title_kinship("Java Developer", "Java Developers") == 2
    assert _title_kinship("Lakirer", "Lakirer - KONČAR - Helb") == 1
    assert _title_kinship("Developer", "Developer Advocate") == 0
    assert _title_kinship("Java Developer", "Python Developer") == 0


def test_a_careers_page_rewording_its_titles_keeps_its_postings(db, monkeypatch):
    """Končar's titles gained " - KONČAR - Helb" on 2026-12-18: 18 jobs looked new and 15 closed."""
    sid = _llm_source(db, key="careers:koncar.hr", url="https://koncar.hr/karijere")
    page = {"html": "<main>v1</main>"}
    router = FakeRouter({r"koncar\.hr": lambda u: page["html"]})
    reworded = [{"title": "Lakirer - KONČAR - Helb"}, {"title": "Transporter (m/ž)"}, {"title": "Java Developers"},
                {"title": "Developer Advocate"}]
    _fake_extract(monkeypatch, [[{"title": "Lakirer"}, {"title": "Transporter"}, {"title": "Java Developer"}],
                                reworded])
    run_source(sid, router=router)
    for v in ("v2", "v3"):  # and the next read, worded the same, finds the same postings
        page["html"] = f"<main>{v}</main>"
        st = run_source(sid, router=router)
        assert (st.new, st.closed) == ((1, 0) if v == "v2" else (0, 0)), v
    with db.session_scope() as s:
        titles = sorted(s.scalars(select(Posting.title).where(Posting.status == "open")))
    assert titles == sorted(j["title"] for j in reworded)


def test_a_reworded_title_matching_two_postings_takes_neither():
    ctx = RunContext(router=None, source_key="k", config={}, known_ids={"a", "b"},
                     open_titles={"a": "Lakirer", "b": "Lakirer"})
    out = settle_ids([PostingDraft(external_id="new", url="u", title="Lakirer - Helb")], ctx, adopt=True)
    assert out[0].external_id == "new"


def test_a_job_moving_to_a_new_address_keeps_its_posting(db, monkeypatch):
    sid = _llm_source(db)
    page = {"html": "<main>v1</main>"}
    router = FakeRouter({r"acme\.hr": lambda u: page["html"]})
    _fake_extract(monkeypatch, [[{"title": "Java Developer", "url": "/karijere/java"}],
                                [{"title": "Java Developer", "url": "/karijere/java-developer-2027"}]])
    run_source(sid, router=router)
    page["html"] = "<main>v2</main>"
    st = run_source(sid, router=router)
    assert (st.new, st.closed) == (0, 0)
    with db.session_scope() as s:
        p = s.scalar(select(Posting))
    assert p.external_id == "https://acme.hr/karijere/java" and p.url.endswith("/java-developer-2027")


# ------------------------------------------------------------------ one job under two names


def test_name_variants():
    assert name_variant("orqa", "orqa fpv") and name_variant("ent ericsson nikola tesla", "ericsson nikola tesla")
    assert name_variant("f24 service notifications and alerts", "f24")
    assert not name_variant("it", "it consulting"), "a generic word names no employer"
    assert not name_variant("span", "spanware") and not name_variant("acme", "acme")


def test_one_job_under_two_forms_of_the_employers_name_is_one_job(db):
    """Orqa's careers page and LinkedIn's "Orqa FPV" made two jobs of one, rated and emailed twice."""
    site, board = _make_source(db, key="fake:orqa", kind="careers"), _make_source(db, key="fake:li")
    FakeAdapter.drafts = [_draft("s1", "Embedded Software Engineer", company="Orqa"),
                          _draft("s2", "Java Developer", company="Span")]
    run_source(site, router=FakeRouter())
    with db.session_scope() as s:
        s.scalar(select(Company).where(Company.norm_name == "span")).domain = "span.eu"
        s.add(Company(name="Span Ware", norm_name="span ware", domain="spanware.hr", status="harvested"))
    FakeAdapter.drafts = [_draft("b1", "Embedded Software Engineer", company="Orqa FPV"),
                          _draft("b2", "Backend Developer", company="Orqa FPV"),
                          _draft("b3", "Java Developer", company="Span Ware")]
    run_source(board, router=FakeRouter())
    with db.session_scope() as s:
        jobs = dict(s.execute(select(Posting.external_id, Posting.cluster_id)).all())
    assert jobs["b1"] == jobs["s1"]
    assert jobs["b2"] != jobs["s1"], "another title is another job"
    assert jobs["b3"] != jobs["s2"], "the two websites say they're two employers"


def test_board_target_ignores_www():
    """careers:alfatec.ai and careers:alfatec.hr read www.alfatec.ai/en/careers and alfatec.ai/en/careers."""
    a = board_target("careers", {}, {"type": "llm_extract", "url": "https://www.alfatec.ai/en/careers"})
    assert a == board_target("careers", {}, {"type": "html_css", "list_url": "https://alfatec.ai/en/careers/"})


# ------------------------------------------------------------------ empty careers pages


def test_an_empty_careers_page_is_checked_when_a_board_shows_the_company_hiring(db):
    """Plavi Tim's recipe (its Taleo feed filtered by a keyword) saw nothing while LinkedIn had its IT job."""
    from jobradar.careers.learn import QUIET_FLAG, flag_contradicted_sources

    with db.session_scope() as s:
        co = Company(name="Plavi Tim", norm_name="plavi tim", status="active")
        s.add(co)
        s.flush()
        cid = co.id
    page = _make_source(db, key="careers:plavitim.hr", adapter="careers", kind="careers", company_id=cid, health="ok",
                        recipe={"type": "json_api", "url": "https://x.taleo.net/rss", "allow_empty": True})
    board = _make_source(db, key="fake:li")
    FakeAdapter.drafts = [_draft("li1", "Java Developer", company="Plavi Tim d.o.o.")]
    run_source(board, router=FakeRouter())
    assert flag_contradicted_sources() == ["careers:plavitim.hr"]
    with db.session_scope() as s:
        src = s.get(Source, page)
        assert src.health == "degraded" and src.health_reason.startswith(QUIET_FLAG)
        assert "Java Developer" in src.health_reason
        assert src.next_run_at > utcnow() + timedelta(days=1), "its own run must not set it back to ok first"
        src.health = "ok"  # the agent found the job only on boards and kept allow_empty
    assert flag_contradicted_sources() == [], "one look per board job"


def test_an_aggregators_page_goes_to_the_agent_once_a_month_not_once_per_board_job(db):
    """Jobgether posts other firms' jobs on LinkedIn under its own name; its page rightly lists none of them."""
    from jobradar.careers.learn import flag_contradicted_sources

    with db.session_scope() as s:
        co = Company(name="Jobgether", norm_name="jobgether", status="active")
        s.add(co)
        s.flush()
        cid = co.id
    page = _make_source(db, key="careers:jobgether.com", adapter="careers", kind="careers", company_id=cid,
                        health="ok", recipe={"type": "html_css", "list_url": "https://jobgether.com/careers",
                                             "item_selector": ".job", "allow_empty": True})
    board = _make_source(db, key="fake:li")
    FakeAdapter.drafts = [_draft("li1", "Java Developer", company="Jobgether"),
                          _draft("li2", "Go Developer", company="Jobgether")]
    run_source(board, router=FakeRouter())
    assert flag_contradicted_sources() == ["careers:jobgether.com"]
    with db.session_scope() as s:
        s.get(Source, page).health = "ok"  # the agent kept allow_empty
    assert flag_contradicted_sources() == [], "the other board job waits for next month"
    with db.session_scope() as s:
        src = s.get(Source, page)
        src.config = {**src.config, "empty_flagged_at": (utcnow() - timedelta(days=31)).isoformat()}
    assert flag_contradicted_sources() == ["careers:jobgether.com"]


def test_an_empty_careers_page_is_read_by_claude_about_once_a_month(db, monkeypatch):
    from jobradar.careers import learn

    def quiet(key):
        url = f"https://{key}/karijere"
        return _make_source(db, key=f"careers:{key}", adapter="careers", kind="careers", health="ok",
                            config={"careers_url": url},
                            recipe={"type": "html_css", "list_url": url, "item_selector": ".job", "allow_empty": True})

    acme, beta = quiet("acme.hr"), quiet("beta.hr")
    prompts = _fake_extract(monkeypatch, [[{"title": "Java Developer", "url": "/karijere/java"},
                                           {"title": "Otvorena prijava"},
                                           {"title": "Go Developer", "url": "/karijere/go",
                                            "location": "Sofia, Bulgaria"}]])
    router = FakeRouter({r"\.hr": lambda u: "<main>Java Developer</main>"})
    monkeypatch.setattr(learn, "QUIET_CHECKS_PER_DAY", 1)
    assert learn.verify_quiet_pages(max_checks=5, router=router) == [("careers:acme.hr", "names 1 IT job(s)")]
    assert learn.verify_quiet_pages(max_checks=5, router=router) == [], "a few a day"
    with db.session_scope() as s:
        src = s.get(Source, acme)
        assert src.health == "degraded" and "“Java Developer”" in src.health_reason
        assert src.config["empty_verified_at"] and "empty_verified_at" not in (s.get(Source, beta).config or {})
    assert len(prompts) == 1


def test_a_worldwide_page_kept_to_croatia_is_not_flagged_for_its_jobs_abroad(db, monkeypatch):
    """Acronis's page lists 45 jobs, none in Croatia: its source keeps only Croatian ones and is empty on purpose."""
    from jobradar.careers import learn

    url = "https://www.acronis.com/en/careers/"
    sid = _make_source(db, key="careers:acronis.com", adapter="careers", kind="careers", health="ok",
                       config={"careers_url": url},
                       recipe={"type": "jsonld", "list_url": url, "keep_country": "Croatia", "allow_empty": True})
    _fake_extract(monkeypatch, [[{"title": "Go Developer", "url": "/careers/go", "location": "Sofia, Bulgaria"},
                                 {"title": "Java Developer", "url": "/careers/java", "location": "Remote"}]])
    out = learn.verify_quiet_pages(router=FakeRouter({r"acronis": lambda u: "<main>jobs</main>"}))
    assert out == [("careers:acronis.com", "no IT job")]
    with db.session_scope() as s:
        assert s.get(Source, sid).health == "ok"


# ------------------------------------------------------------------ judged on the job's text


def test_a_job_without_its_own_page_takes_its_text_from_the_careers_page(monkeypatch):
    text = "Radimo u Pythonu i Djangu. " * 20
    _fake_extract(monkeypatch, [[{"title": "Python Developer", "description": text},
                                 {"title": "DevOps Engineer", "url": "/karijere/devops", "description": "Short."}]])
    out = execute_recipe(_ctx({r"acme": lambda u: "<main>jobs</main>"}),
                         {"type": "llm_extract", "url": "https://acme.hr/karijere"})
    py, devops = out.drafts
    assert py.description == text.strip() and py.details_complete
    assert devops.description is None and not devops.details_complete, "its own page is read for it"


def test_a_job_rated_on_its_title_is_judged_again_when_the_page_gives_its_text(db, monkeypatch):
    """87 jobs listed only on a careers page were rated by Opus on their title alone."""
    sid = _llm_source(db)
    page = {"html": "<main>v1</main>"}
    router = FakeRouter({r"acme\.hr": lambda u: page["html"]})
    _fake_extract(monkeypatch, [[{"title": "Python Developer"}],
                                [{"title": "Python Developer", "description": "Radimo u Pythonu. " * 30}]])
    run_source(sid, router=router)
    with db.session_scope() as s:
        c = s.scalar(select(JobCluster))
        c.triage_score, c.overall_score, c.verdict = 6, 7.0, "maybe"
        for t in s.scalars(select(LLMTask)):
            t.status = "done"
    page["html"] = "<main>v2</main>"
    st = run_source(sid, router=router)
    assert any("re-triage" in n for n in st.notes)
    with db.session_scope() as s:
        c = s.scalar(select(JobCluster))
        assert c.triage_score is None and c.overall_score is None
        assert len(s.get(Posting, c.best_posting_id).description) > 300, "judged on the text this time"
        assert s.scalar(select(func.count()).select_from(LLMTask).where(LLMTask.status == "pending")) == 1


# ------------------------------------------------------------------ LinkedIn jobs that were filled


def test_linkedin_says_when_a_job_stopped_taking_applications():
    assert linkedin_job_open(fixture_text("linkedin/job_closed_4493639370.html")) is False
    assert linkedin_job_open(fixture_text("linkedin/job_4488169797.html")) is True
    assert linkedin_job_open("<html><body>Sign in to see this job</body></html>") is None
    d = PostingDraft(external_id="4493639370", url="https://www.linkedin.com/jobs/view/4493639370/", title="x")
    closed = RunContext(router=FakeRouter({r"jobPosting/4493639370": "linkedin/job_closed_4493639370.html"}),
                        source_key="linkedin:hr", config={})
    assert LinkedInAdapter().still_open(closed, d) is False
    gone = RunContext(router=FakeRouter(), source_key="linkedin:hr", config={})  # 404
    assert LinkedInAdapter().still_open(gone, d) is False


@register
class FakeRecheckAdapter(SourceAdapter):
    """An incremental source (like LinkedIn's last-day searches) that can ask a job's own page."""

    name = "fake_recheck"
    rechecks_open = True
    drafts: ClassVar[list[PostingDraft]] = []
    closed: ClassVar[set[str]] = set()
    asked: ClassVar[list[str]] = []

    def listing(self, ctx: RunContext) -> Listing:
        return Listing([PostingDraft(**vars(d)) for d in self.drafts], complete=False)

    def still_open(self, ctx: RunContext, draft: PostingDraft) -> bool | None:
        FakeRecheckAdapter.asked.append(draft.external_id)
        return draft.external_id not in self.closed


def test_good_jobs_only_a_search_lists_close_when_their_page_says_so(db):
    """LinkedIn jobs stayed open for stale_days (30) after they were filled: 41 good ones among 384."""
    li, other = _make_source(db, key="fake:li", adapter="fake_recheck"), _make_source(db, key="fake:mp")
    FakeRecheckAdapter.asked, FakeRecheckAdapter.closed = [], {"go"}
    FakeRecheckAdapter.drafts = [_draft(x, f"{x.title()} Developer") for x in ("go", "rust", "java", "elm", "php")]
    run_source(li, router=FakeRouter())
    FakeAdapter.drafts = [_draft("mp-java", "Java Developer")]  # the Java job is on another board too
    run_source(other, router=FakeRouter())
    with db.session_scope() as s:
        for p in s.scalars(select(Posting).where(Posting.source_id == li)):
            p.last_seen_at = utcnow() - timedelta(days=3)
            c = s.get(JobCluster, p.cluster_id)
            c.overall_score = 5.0 if p.external_id == "php" else 8.0
            c.user_status = "hidden" if p.external_id == "elm" else "new"
    FakeRecheckAdapter.drafts = []
    st = run_source(li, router=FakeRouter())
    assert sorted(FakeRecheckAdapter.asked) == ["go", "rust"], "not Java (listed elsewhere), Elm (hidden), PHP (5)"
    snap = _postings(db, li)
    assert snap["go"][0] == "closed" and snap["rust"][0] == "open" and st.closed == 1
    FakeRecheckAdapter.asked.clear()
    run_source(li, router=FakeRouter())
    assert FakeRecheckAdapter.asked == [], "asked again in a few days"


# ------------------------------------------------------------------ the dashboard


def test_an_applied_job_stays_listed_when_its_ad_closes(db):
    """Swivel's "Backend Engineer", applied to on 2026-11-21, left the dashboard when its ad came down."""
    from jobradar.web.app import create_app

    sid = _make_source(db, key="fake:web-closed")
    FakeAdapter.drafts = [_draft("1", "Alpha Developer"), _draft("2", "Beta Developer")]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        for c in s.scalars(select(JobCluster)):
            c.status = "closed"
            c.user_status = "applied" if c.title.startswith("Alpha") else "seen"
    html = TestClient(create_app()).get("/jobs?unrated=1&status=all").text
    assert "Alpha Developer</a>" in html and ">Ad closed</span>" in html
    assert "Beta Developer</a>" not in html, "a closed job not applied to is gone"
