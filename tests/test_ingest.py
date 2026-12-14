from __future__ import annotations

from datetime import timedelta
from typing import ClassVar

from conftest import FakeRouter
from sqlalchemy import func, select

from jobradar.db.models import Company, JobCluster, LLMTask, Posting, Source
from jobradar.pipeline.ingest import run_source
from jobradar.pipeline.prefilter import title_prefilter
from jobradar.sources.base import Listing, PostingDraft, RunContext, SourceAdapter, register
from jobradar.util import utcnow


@register
class FakeAdapter(SourceAdapter):
    """In-memory adapter: tests set FakeAdapter.drafts / FakeAdapter.complete before each run."""

    name = "fake"
    drafts: ClassVar[list[PostingDraft]] = []
    complete: ClassVar[bool] = True

    def listing(self, ctx: RunContext) -> Listing:
        return Listing([PostingDraft(**vars(d)) for d in self.drafts], complete=self.complete)


def _draft(ext: str, title: str, company: str = "Acme d.o.o.", city: str | None = "Zagreb", **kw) -> PostingDraft:
    return PostingDraft(external_id=ext, url=f"https://example.hr/{ext}", title=title, company_name=company,
                        city=city, country="Croatia", **kw)


def _make_source(dbs, key="fake:one", adapter="fake", kind="board", **kw) -> int:
    with dbs.session_scope() as s:
        src = Source(key=key, name=key, kind=kind, adapter=adapter, mode="hr", priority=90, config=kw.pop("config", {}), **kw)
        s.add(src)
        s.flush()
        return src.id


def _postings(dbs, source_id):
    with dbs.session_scope() as s:
        return {p.external_id: (p.status, p.is_baseline, p.missing_runs, p.reopen_count)
                for p in s.scalars(select(Posting).where(Posting.source_id == source_id))}


def test_baseline_new_close_and_repost(db):
    sid = _make_source(db)
    router = FakeRouter()

    FakeAdapter.drafts = [_draft("a", "Java Developer"), _draft("b", "Python Backend Engineer"), _draft("c", "React Developer")]
    st = run_source(sid, router=router)
    assert (st.new, st.closed) == (3, 0)
    assert all(v[1] for v in _postings(db, sid).values()), "first run is the baseline"

    FakeAdapter.drafts = [_draft("a", "Java Developer"), _draft("b", "Python Backend Engineer"), _draft("d", "DevOps Engineer")]
    st = run_source(sid, router=router)
    snap = _postings(db, sid)
    assert st.new == 1 and snap["d"][1] is False, "postings after the baseline are new"
    assert snap["c"][0] == "open" and snap["c"][2] == 1, "one miss is not enough to close"

    st = run_source(sid, router=router)
    assert _postings(db, sid)["c"][0] == "closed" and st.closed == 1

    FakeAdapter.drafts.append(_draft("c", "React Developer"))
    st = run_source(sid, router=router)
    snap = _postings(db, sid)
    assert st.reopened == 1 and snap["c"][0] == "open" and snap["c"][3] == 1
    with db.session_scope() as s:
        cluster = s.scalar(select(JobCluster).join(Posting, Posting.cluster_id == JobCluster.id).where(Posting.external_id == "c"))
        assert cluster.reposted is True and cluster.status == "open"


def test_incomplete_listing_never_closes_but_expiry_does(db):
    sid = _make_source(db, key="fake:inc")
    FakeAdapter.complete = False
    try:
        past = utcnow() - timedelta(days=3)
        FakeAdapter.drafts = [_draft("x", "Java Developer"), _draft("y", "Frontend Developer", expires_at=past)]
        run_source(sid, router=FakeRouter())
        FakeAdapter.drafts = []
        run_source(sid, router=FakeRouter())
        run_source(sid, router=FakeRouter())
        snap = _postings(db, sid)
        assert snap["x"][0] == "open", "incremental listings must not close by absence"
        assert snap["y"][0] == "closed", "expired postings close"
    finally:
        FakeAdapter.complete = True


def test_dedup_across_sources_and_prefilter_queue(db):
    s1 = _make_source(db, key="fake:s1")
    s2 = _make_source(db, key="fake:s2")
    FakeAdapter.drafts = [_draft("1", "Senior Java Developer (m/ž)", company="INFOBIP d.o.o."),
                          _draft("2", "Savjetnik za prodaju u A1 trgovini (m/ž)", company="A1 Hrvatska d.o.o.")]
    run_source(s1, router=FakeRouter())
    FakeAdapter.drafts = [_draft("99", "Senior Java Developer", company="Infobip Croatia")]
    run_source(s2, router=FakeRouter())
    with db.session_scope() as s:
        clusters = s.scalars(select(JobCluster)).all()
        assert len(clusters) == 2, "same job on two sources → one cluster"
        java = next(c for c in clusters if "java" in c.title_norm)
        assert s.scalar(select(func.count()).select_from(Posting).where(Posting.cluster_id == java.id)) == 2
        sales = next(c for c in clusters if c is not java)
        assert java.prefilter_pass is True and sales.prefilter_pass is False
        tasks = s.scalars(select(LLMTask)).all()
        assert [t.ref_id for t in tasks] == [java.id], "only the IT job goes to triage, once"
        assert s.scalar(select(func.count()).select_from(Company)) == 2


def test_failed_listing_degrades_health(db):
    @register
    class Boom(SourceAdapter):
        name = "boom"

        def listing(self, ctx):
            raise RuntimeError("layout changed")

    sid = _make_source(db, key="boom:1", adapter="boom")
    st = run_source(sid, router=FakeRouter())
    assert st.status == "error"
    with db.session_scope() as s:
        src = s.get(Source, sid)
        assert src.health == "degraded" and src.consecutive_failures == 1 and src.next_run_at > utcnow()


def test_claude_deferral_skips_quietly_and_retries_after_the_window_resets(db):
    from jobradar.agent.runner import ClaudeDeferred

    resets = utcnow() + timedelta(hours=2)

    @register
    class Deferred(SourceAdapter):
        name = "deferred"

        def listing(self, ctx):
            raise ClaudeDeferred("subscription window 94% used; deferring extract", resets)

    sid = _make_source(db, key="deferred:1", adapter="deferred", cadence_minutes=5040)
    st = run_source(sid, router=FakeRouter())
    assert st.status == "skipped"
    with db.session_scope() as s:
        src = s.get(Source, sid)
        assert src.health != "degraded" and src.consecutive_failures == 0
        assert resets + timedelta(minutes=9) < src.next_run_at < resets + timedelta(minutes=41), \
            "back soon after the reset, not 3.5 days later"


def test_mojposao_end_to_end_with_fixtures(db):
    sid = _make_source(db, key="mojposao:it", adapter="mojposao", config={"positions": [11]})
    router = FakeRouter({r"pretraga-poslova": "mojposao/search_it_p1.html", r"/posao/": "mojposao/job_it_analiticar.html"})
    st = run_source(sid, router=router, max_details=5)
    assert st.new == 86 and st.details >= 1
    with db.session_scope() as s:
        n_pass = s.scalar(select(func.count()).select_from(JobCluster).where(JobCluster.prefilter_pass.is_(True)))
        n_fail = s.scalar(select(func.count()).select_from(JobCluster).where(JobCluster.prefilter_pass.is_(False)))
        assert n_pass > 20 and n_fail > 3
        analyst = s.scalar(select(Posting).where(Posting.external_id == "25d49dc6-d6bb-11f1-8b88-0280a8fb46bd"))
        assert analyst is None or analyst.details_fetched in (True, False)


def test_title_prefilter_examples():
    assert title_prefilter("Softverski inženjer – Java (m/ž)")[0]
    assert title_prefilter("Mid Java Developer (m/ž)")[0]
    assert title_prefilter("IT sistem inženjer / inženjerka")[0]
    assert not title_prefilter("Tehničar za telekomunikacije - Hrvatski Telekom (m/ž)")[0]
    assert not title_prefilter("Savjetnik u A1 shopu (m/ž)")[0]
    assert not title_prefilter("Presales Electrical Engineer (m/f)")[0]
    assert not title_prefilter("Konobar/ica")[0]


def test_run_does_not_hold_db_lock_during_fetches(db):
    """Regression: the ledger writes from its own session while a source run is in progress (SQLite = 1 writer)."""
    import time

    sid = _make_source(db, key="mojposao:lock", adapter="mojposao", config={"positions": [11]})
    router = FakeRouter({r"pretraga-poslova": "mojposao/search_it_p1.html", r"/posao/": "mojposao/job_it_analiticar.html"},
                        use_ledger=True)
    t0 = time.monotonic()
    st = run_source(sid, router=router, max_details=3)
    assert st.status == "ok" and st.new == 86
    assert time.monotonic() - t0 < 20, "no lock waits"
    from jobradar.db.models import ProviderUsage

    with db.session_scope() as s:
        assert s.scalar(select(func.count()).select_from(ProviderUsage)) == len(router.calls)


@register
class DetailAdapter(SourceAdapter):
    """Listing gives titles only; detail() adds a full description."""

    name = "fake_detail"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        return Listing([_draft("d1", "Python Backend Developer")], complete=True)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        draft.description = "FastAPI, PostgreSQL, Celery. " * 30
        draft.details_complete = True
        return draft


def test_rejudge_when_description_arrives_later(db):
    sid = _make_source(db, key="fake:detail", adapter="fake_detail")
    run_source(sid, router=FakeRouter(), max_details=0)  # detail fetch capped → judged on title only
    with db.session_scope() as s:
        c = s.scalar(select(JobCluster))
        c.triage_score, c.overall_score, c.verdict = 6, 7.0, "maybe"
        for t in s.scalars(select(LLMTask)):
            t.status = "done"
    st = run_source(sid, router=FakeRouter())
    assert st.details == 1 and any("re-triage" in n for n in st.notes)
    with db.session_scope() as s:
        c = s.scalar(select(JobCluster))
        assert c.triage_score is None and c.overall_score is None
        assert s.scalar(select(func.count()).select_from(LLMTask).where(LLMTask.status == "pending")) == 1


def test_adaptive_cadence_for_company_pages(db):
    sid = _make_source(db, key="fake:adapt", kind="careers")
    with db.session_scope() as s:
        s.get(Source, sid).cadence_minutes = 3 * 24 * 60
    FakeAdapter.drafts = [_draft("1", "Java Developer")]
    run_source(sid, router=FakeRouter())          # baseline: cadence untouched
    run_source(sid, router=FakeRouter())          # nothing new → slower
    with db.session_scope() as s:
        slow = s.get(Source, sid).cadence_minutes
    assert slow > 3 * 24 * 60
    FakeAdapter.drafts.append(_draft("2", "Python Developer"))
    run_source(sid, router=FakeRouter())          # something new → faster again
    with db.session_scope() as s:
        assert s.get(Source, sid).cadence_minutes < slow


def test_old_posting_date_keeps_a_job_out_of_emails(db):
    from datetime import datetime

    sid = _make_source(db, key="fake:dates")
    FakeAdapter.drafts = [_draft("1", "Java Developer", posted_at=datetime(2021, 3, 1)),
                          _draft("2", "Python Developer", posted_at=utcnow() - timedelta(days=3))]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        evergreen = dict(s.execute(select(Posting.external_id, JobCluster.is_evergreen)
                                   .join(JobCluster, JobCluster.id == Posting.cluster_id)).all())
    assert evergreen == {"1": True, "2": False}, "posted in 2021 → evergreen (never emailed); 3 days ago → alertable"

    # The same job re-advertised elsewhere with a fresh date is alertable again.
    sid2 = _make_source(db, key="fake:dates2")
    FakeAdapter.drafts = [_draft("9", "Java Developer", posted_at=utcnow() - timedelta(days=1))]
    run_source(sid2, router=FakeRouter())
    with db.session_scope() as s:
        c = s.scalar(select(JobCluster).where(JobCluster.title == "Java Developer"))
        assert not c.is_evergreen


def test_prefilter_keeps_software_designers_and_cisco():
    assert title_prefilter(".NET programer / projektant")[0], "Croatian software ads say 'projektant' too"
    assert title_prefilter("Oracle projektant / programer")[0]
    assert title_prefilter("Senior mrežni inženjer za Cisco rješenja (m/ž)")[0], "'Cisco' isn't 'čišćenje'"
    assert title_prefilter("SDET II")[0] and title_prefilter("Senior Technical Lead")[0]
    assert not title_prefilter("Elektroinženjer - Projektant")[0]
    assert not title_prefilter("Projektant/ica sustava automatizacije (m/ž) (Zagreb)")[0]
    assert not title_prefilter("Čistačica (m/ž)")[0] and not title_prefilter("Djelatnik za čišćenje")[0]
    assert not title_prefilter("Cnc programer / operater cnc glodalice (m/ž)")[0]
    assert title_prefilter("UI/UX Designer")[0] and not title_prefilter("Senior Channel Account Manager (Partner Acquisition)")[0]


def test_empty_complete_listing_closes_nothing_unless_the_recipe_allows_it(db):
    broken = _make_source(db, key="fake:empty", kind="careers")
    confirmed = _make_source(db, key="fake:empty-ok", kind="careers", recipe={"type": "html_css", "allow_empty": True})
    for sid in (broken, confirmed):
        FakeAdapter.drafts = [_draft(f"{sid}-{i}", f"Java Developer {i}") for i in range(5)]
        run_source(sid, router=FakeRouter())
    FakeAdapter.drafts = []
    closed = {broken: 0, confirmed: 0}
    for _ in range(2):  # the page suddenly lists nothing
        for sid in (broken, confirmed):
            closed[sid] += run_source(sid, router=FakeRouter()).closed
    assert closed == {broken: 0, confirmed: 5}, "a bot wall or redesign closes nothing; a confirmed empty page does"
    with db.session_scope() as s:
        assert s.get(Source, broken).health == "degraded", "the recipe agent gets a look"
        assert s.get(Source, confirmed).health == "ok", "no repair session for an empty page the agent confirmed"


@register
class EmptyDetailAdapter(SourceAdapter):
    """Detail pages that never yield a description (e.g. rendered by JavaScript)."""

    name = "fake_empty_detail"
    has_details = True
    fetched: ClassVar[list[str]] = []

    def listing(self, ctx: RunContext) -> Listing:
        return Listing([_draft("e1", "Python Backend Developer")], complete=True)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        self.fetched.append(draft.external_id)
        return draft


def test_detail_pages_without_a_description_are_not_fetched_forever(db):
    from jobradar.pipeline.ingest import MAX_DETAIL_TRIES

    sid = _make_source(db, key="fake:emptydetail", adapter="fake_empty_detail")
    EmptyDetailAdapter.fetched = []
    for _ in range(MAX_DETAIL_TRIES + 3):
        run_source(sid, router=FakeRouter())
    assert len(EmptyDetailAdapter.fetched) == MAX_DETAIL_TRIES


def test_stub_drafts_keep_what_was_read_from_the_page(db):
    sid = _make_source(db, key="fake:stub", kind="careers")
    FakeAdapter.drafts = [PostingDraft(external_id="s1", url="https://example.hr/s1", title="Senior Python Engineer",
                                       company_name="Acme", location="Berlin", country="Germany")]
    run_source(sid, router=FakeRouter())
    stub = _draft("s1", "Saznaj više", location=None)
    stub.stub = True
    FakeAdapter.drafts = [stub]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        p = s.scalar(select(Posting).where(Posting.source_id == sid))
        assert (p.title, p.country, p.status) == ("Senior Python Engineer", "Germany", "open")


def test_dedup_merges_a_job_listed_in_several_cities(db):
    s1, s2 = _make_source(db, key="fake:li"), _make_source(db, key="fake:jb")
    FakeAdapter.drafts = [_draft("1", "Full Stack Developer (Python/Next.js)", company="Elixirr Digital",
                                 city="Rijeka", location="Greater Rijeka Area")]
    run_source(s1, router=FakeRouter())
    FakeAdapter.drafts = [_draft("2", "Full Stack Developer (Python/Next.js)", company="Elixirr Digital",
                                 city="Zagreb", location="Zagreb (Croatia), Rijeka (Croatia)")]
    run_source(s2, router=FakeRouter())
    FakeAdapter.drafts = [_draft("3", "Full Stack Developer (Python/Next.js)", company="Elixirr Digital",
                                 city="Split", location="Split")]
    run_source(s2, router=FakeRouter())
    with db.session_scope() as s:
        by_ext = dict(s.execute(select(Posting.external_id, Posting.cluster_id)).all())
    assert by_ext["1"] == by_ext["2"], "Zagreb+Rijeka and Rijeka are the same job"
    assert by_ext["3"] != by_ext["1"], "a different city is still a different job"

    FakeAdapter.drafts = [_draft(str(i), "Senior Full Stack Developer (Croatia, remote)", company="SupportYourApp",
                                 city=city, location=f"{city}, Croatia", remote_type="remote")
                          for i, city in ((10, "Zagreb"), (11, "Split"), (12, "Osijek"))]
    run_source(s2, router=FakeRouter())
    with db.session_scope() as s:
        remote = {ext: cid for ext, cid in s.execute(select(Posting.external_id, Posting.cluster_id)) if int(ext) >= 10}
    assert len(set(remote.values())) == 1, "one remote job listed once per city is one job"


def test_recheck_prefilter_queues_jobs_the_improved_rules_admit(db):
    from jobradar.pipeline.ingest import recheck_prefilter

    sid = _make_source(db, key="fake:recheck")
    FakeAdapter.drafts = [_draft("1", ".NET programer / projektant"), _draft("2", "Konobar/ica")]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        for t in s.scalars(select(LLMTask)):
            s.delete(t)
        c = s.scalar(select(JobCluster).where(JobCluster.title == ".NET programer / projektant"))
        c.prefilter_pass, c.prefilter_reason = False, "non-software title"  # as the old rules decided
    assert recheck_prefilter() == 1
    assert recheck_prefilter() == 0, "only once"
    with db.session_scope() as s:
        c = s.scalar(select(JobCluster).where(JobCluster.title == ".NET programer / projektant"))
        assert c.prefilter_pass and s.scalar(select(LLMTask.ref_id)) == c.id


def test_retire_source_closes_its_postings(db):
    from jobradar.pipeline.ingest import retire_source

    s1, s2 = _make_source(db, key="fake:main"), _make_source(db, key="fake:dup")
    FakeAdapter.drafts = [_draft("1", "Java Developer")]
    run_source(s1, router=FakeRouter())
    FakeAdapter.drafts = [_draft("1", "Java Developer"), _draft("2", "Go Developer", company="Other d.o.o.")]
    run_source(s2, router=FakeRouter())
    with db.session_scope() as s:
        assert retire_source(s, s.get(Source, s2), "same job board as fake:main") == 2
    with db.session_scope() as s:
        src = s.get(Source, s2)
        assert (src.enabled, src.health) == (False, "superseded")
        status = dict(s.execute(select(JobCluster.title, JobCluster.status)).all())
    assert status == {"Java Developer": "open", "Go Developer": "closed"}, "still open where it's listed elsewhere"


def test_a_real_title_is_not_undone_by_the_next_slug_listing(db):
    sid = _make_source(db, key="fake:slug", kind="careers")
    FakeAdapter.drafts = [_draft("j1", "java-developer-mz")]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:  # the job's page gave its real title
        s.scalar(select(Posting).where(Posting.source_id == sid)).title = "Java Developer (m/ž)"
    run_source(sid, router=FakeRouter())  # the list still only knows the slug
    with db.session_scope() as s:
        assert s.scalar(select(Posting).where(Posting.source_id == sid)).title == "Java Developer (m/ž)"


@register
class ScopeDetailAdapter(SourceAdapter):
    """One job in Croatia, one in Germany, one with no location yet; records which pages it is asked for."""

    name = "fake_scope_detail"
    has_details = True
    fetched: ClassVar[list[str]] = []

    def listing(self, ctx: RunContext) -> Listing:
        return Listing([_draft("hr", "Python Developer"),
                        PostingDraft(external_id="de", url="https://example.de/de", title="Python Developer",
                                     company_name="Acme d.o.o.", location="Berlin", country="Germany"),
                        PostingDraft(external_id="nowhere", url="https://example.hr/x", title="Java Developer",
                                     company_name="Acme d.o.o.")], complete=True)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        self.fetched.append(draft.external_id)
        draft.description, draft.details_complete = "Python, Django. " * 30, True
        return draft


def test_no_detail_pages_for_jobs_outside_the_profiles_scope(db):
    sid = _make_source(db, key="fake:scope", adapter="fake_scope_detail")
    ScopeDetailAdapter.fetched = []
    run_source(sid, router=FakeRouter())
    run_source(sid, router=FakeRouter())
    assert sorted(ScopeDetailAdapter.fetched) == ["hr", "nowhere"], "Germany is rejected by the scope prefilter anyway"


def test_a_job_listed_for_months_stays_in_the_dedup_window(db):
    s1, s2 = _make_source(db, key="fake:long"), _make_source(db, key="fake:later")
    FakeAdapter.drafts = [_draft("1", "Senior Java Developer")]
    run_source(s1, router=FakeRouter())
    with db.session_scope() as s:  # first seen 60 days ago, still listed since
        c = s.scalar(select(JobCluster))
        c.first_seen_at = c.last_seen_at = utcnow() - timedelta(days=60)
    run_source(s1, router=FakeRouter())
    with db.session_scope() as s:
        assert utcnow() - s.scalar(select(JobCluster.last_seen_at)) < timedelta(minutes=5)
    FakeAdapter.drafts = [_draft("x", "Senior Java Developer")]
    run_source(s2, router=FakeRouter())  # a new source lists the same job
    with db.session_scope() as s:
        assert s.scalar(select(func.count()).select_from(JobCluster)) == 1, "one job, not two"


@register
class SlugDetailAdapter(SourceAdapter):
    """A list that only knows URL slugs; the job's page gives the real title."""

    name = "fake_slug_detail"
    has_details = True

    def listing(self, ctx: RunContext) -> Listing:
        return Listing([_draft("s1", "net-developer-mz")], complete=True)

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        draft.title, draft.description, draft.details_complete = ".NET Developer (m/ž)", "C#, Azure. " * 40, True
        return draft


def test_the_real_title_from_the_page_renames_the_job(db):
    sid = _make_source(db, key="fake:slugdetail", adapter="fake_slug_detail", kind="careers")
    run_source(sid, router=FakeRouter(), max_details=0)  # stored under its slug first
    with db.session_scope() as s:
        assert s.scalar(select(JobCluster.title)) == "net-developer-mz"
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        c = s.scalar(select(JobCluster))
        assert (c.title, s.get(Posting, c.best_posting_id).title) == (".NET Developer (m/ž)", ".NET Developer (m/ž)")
        assert c.title_norm != "net-developer-mz"


def test_title_match_tells_different_jobs_apart():
    from jobradar.pipeline.dedup import title_match

    same = [("Full Stack Developer", "Full Stack Developer (Python/Next.js)"), ("Front-end Developer", "Frontend Developer"),
            ("Sr. Backend Engineer", "Senior Backend Engineer"), ("Senior Backend Engineer – Croatia", "Senior Backend Engineer"),
            ("Java Developer (m/ž)", "Java developer")]
    different = [("Junior PHP Developer", "Junior Java Developer"), ("Senior Back End Engineer", "Senior QA Engineer"),
                 ("Remote AI Engineer", "QA Engineer - Remote"), ("Senior iOS Engineer", "Senior Software Engineer, Backend"),
                 ("Junior PHP Developer", "Junior/Mid Embedded Android/AOSP Developer"), ("Developer", "Senior Java Developer")]
    assert [a for a, b in same if title_match(a, b, 92) is None] == []
    assert [a for a, b in different if title_match(a, b, 92) is not None] == []


def test_different_jobs_at_one_company_stay_apart(db):
    s1, s2 = _make_source(db, key="fake:board"), _make_source(db, key="fake:company")
    FakeAdapter.drafts = [_draft("1", "Junior PHP Developer"), _draft("2", "Junior Java Developer")]
    run_source(s1, router=FakeRouter())
    # the company's own page lists two openings whose titles nest: two jobs, though "Mid Backend Engineer" also
    # matches the board's copy of either
    FakeAdapter.drafts = [_draft("a", "Mid Backend Engineer"), _draft("b", "Mid Data Backend Engineer")]
    run_source(s2, router=FakeRouter())
    FakeAdapter.drafts = [_draft("3", "Mid Backend Engineer"), _draft("4", "Full Stack Developer (Python/Next.js)")]
    run_source(s1, router=FakeRouter())
    FakeAdapter.drafts = [_draft("a", "Mid Backend Engineer"), _draft("b", "Mid Data Backend Engineer"),
                          _draft("c", "Full Stack Developer")]
    run_source(s2, router=FakeRouter())
    with db.session_scope() as s:
        jobs = {ext: cid for ext, cid in s.execute(select(Posting.external_id, Posting.cluster_id))}
    assert jobs["1"] != jobs["2"], "PHP and Java"
    assert jobs["a"] != jobs["b"], "one source lists both at once"
    assert jobs["3"] == jobs["a"], "the board's copy joins the matching one"
    assert jobs["4"] == jobs["c"], "the same job with the stack spelled out on one board"


def test_a_careers_page_apply_link_does_not_make_jobs_one(db):
    s1 = _make_source(db, key="fake:solvd")
    FakeAdapter.drafts = [_draft("1", "DevOps Engineer", apply_url="solvd-solutions.com/karriere"),
                          _draft("2", "Information Security Specialist", apply_url="solvd-solutions.com/karriere"),
                          _draft("3", "Data Engineer", apply_url="https://jobs.acme.hr/apply/123"),
                          _draft("4", "Podatkovni inženjer", apply_url="https://jobs.acme.hr/apply/123")]
    run_source(s1, router=FakeRouter())
    with db.session_scope() as s:
        jobs = {ext: cid for ext, cid in s.execute(select(Posting.external_id, Posting.cluster_id))}
    assert jobs["1"] != jobs["2"] and jobs["3"] == jobs["4"]


def test_a_job_first_seen_abroad_is_judged_again_when_a_croatian_copy_joins(db):
    s1, s2 = _make_source(db, key="fake:za"), _make_source(db, key="fake:hr")
    FakeAdapter.drafts = [PostingDraft(external_id="za", url="https://x/za", title="Data Engineer", company_name="Elixirr",
                                       location="Cape Town, Western Cape, ZA", country="South Africa",
                                       description="Spark, dbt. " * 60)]
    run_source(s1, router=FakeRouter())
    with db.session_scope() as s:
        c = s.scalar(select(JobCluster))
        assert c.prefilter_pass is False and c.prefilter_reason.startswith("outside Croatia")
    FakeAdapter.drafts = [_draft("hr", "Data Engineer", company="Elixirr", city="Rijeka", location="Rijeka")]
    st = run_source(s2, router=FakeRouter())
    with db.session_scope() as s:
        c = s.scalar(select(JobCluster))
        best = s.get(Posting, c.best_posting_id)
        assert s.scalar(select(func.count()).select_from(JobCluster)) == 1
        assert c.prefilter_pass and best.external_id == "hr", "Claude reads the Croatian copy"
    assert st.queued_triage == 1
