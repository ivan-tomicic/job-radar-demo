"""The charts of the market, usage and sources pages: what the snapshot counts, what each chart and its takeaway say,
and that the pages render them."""

from __future__ import annotations

import re
from datetime import timedelta

from conftest import FakeRouter
from fastapi.testclient import TestClient
from sqlalchemy import select
from test_ingest import FakeAdapter, _draft, _make_source
from test_llm_notify import _ingest_three, fake_claude_factory

from jobradar import market, ops
from jobradar.db.models import JobCluster, MarketSnapshot, ProviderUsage, Source
from jobradar.pipeline import llm_queue
from jobradar.pipeline.ingest import run_source
from jobradar.settings import Preferences, Profile, load_profile
from jobradar.util import utcnow
from jobradar.web.app import create_app


def _rated_three(db) -> list[int]:
    """Three new jobs (a hybrid medior Python backend job asking for 2 years): rated 9 and 6, the third not rated."""
    ids = _ingest_three(db)
    llm_queue.drain(claude=fake_claude_factory({ids[0]: 9, ids[1]: 6, ids[2]: 3}, {ids[0]: 9, ids[1]: 6}, []))
    return ids


def _snapshot_rows(db, rows: list[tuple[str, str, float]]) -> None:
    with db.session_scope() as s:
        for metric, dim, value in rows:
            s.add(MarketSnapshot(day=utcnow().date(), scope="all", metric=metric, dimension=dim, value=value))


def test_snapshot_counts_roles_levels_sizes_and_near_fits(db):
    _rated_three(db)
    market.snapshot()
    with db.session_scope() as s:
        snap = {(r.metric, r.dimension): r.value for r in s.scalars(
            select(MarketSnapshot).where(MarketSnapshot.day == utcnow().date(), MarketSnapshot.scope == "all"))}
    assert snap[("by_role", "backend")] == 3 and snap[("years_by_band", "mid|2")] == 3
    assert snap[("by_company_size", "unknown")] == 3, "no size known for the employer"
    assert snap[("evergreen_jobs", "")] == 0 and ("top_companies_evergreen", "acme") not in snap
    assert snap[("near_fit_jobs", "")] == 1 and snap[("near_fit_tech", "Python")] == 1, "the job rated 6"
    assert snap[("rated_avg", "")] == 7.5 and snap[("rated_stack_avg", "")] == 7.5, "both rated jobs name Python"
    assert snap[("pair_techs", "Python")] == 3 and not any(m == "tech_pairs" for m, _ in snap), "one technology"
    assert ("fit_tech_n", "Python") not in snap, "a technology needs 5 rated jobs"

    view = market.dashboard()
    data, sub = view["data"], view["sub"]
    mine = load_profile().preferences.years_experience
    assert data["roles"] == [("Backend", 3)] and sub["roles"] == "Backend leads with 100% of the jobs"
    assert data["levels"]["rows"] == [["Medior", [3, 0] if mine >= 2 else [0, 3]]]
    assert data["companies"]["rows"][0][1] == [3, 0], "current openings, always open"
    assert sub["companies"].startswith("0 of the 3 open IT jobs (0%) are always open")
    assert data["size"] == [] and "size" not in sub
    monday = utcnow().date() - timedelta(days=utcnow().date().weekday())
    assert data["weekly"]["rows"] == [[monday.isoformat(), [0, 1]]], "found this week: one strong match"
    assert data["weekly"]["notes"] == {monday.isoformat(): "so far"} and "weekly" not in sub, "no full week yet"
    assert view["kpi"]["company"][1] == 3


def test_weekly_matches_leave_the_weeks_counted_in_part_out_of_the_average(db):
    ids = _rated_three(db)
    now = utcnow()
    with db.session_scope() as s:
        for cid, days_ago, score in ((ids[0], 14, 9.0), (ids[1], 7, 7.0), (ids[2], 0, 8.5)):
            c = s.get(JobCluster, cid)
            c.first_seen_at, c.overall_score = now - timedelta(days=days_ago), score
    monday = now.date() - timedelta(days=now.date().weekday())
    weeks = [(monday - timedelta(weeks=k)).isoformat() for k in (2, 1, 0)]
    assert market.weekly_matches() == [(weeks[0], 0, 1, "Job Radar started that week"), (weeks[1], 1, 0, ""),
                                       (weeks[2], 0, 1, "so far")]
    view = market.dashboard()
    assert view["data"]["weekly"]["notes"] == {weeks[0]: "Job Radar started that week", weeks[2]: "so far"}
    assert view["sub"]["weekly"] == ("About 1 good match a week, 0.0 of them strong, over the last 1 full week. "
                                     "This week so far: 1")
    assert view["tables"]["weekly"]["rows"][0][0].endswith("(Job Radar started that week)")


def test_fit_by_technology_skill_gaps_and_pairs_read_your_profile(db, monkeypatch):
    profile = Profile(name="T", cv_markdown="Built REST APIs on PostgreSQL. Spring semester abroad.",
                      preferences=Preferences(preferred_stack=["Java", "TypeScript/React"],
                                              open_to_learn=["Docker/Kubernetes"], avoid_stack=["SAP/ABAP"]))
    monkeypatch.setattr("jobradar.settings.load_profile", lambda *a, **k: profile)
    _snapshot_rows(db, [
        ("open_it_jobs", "", 100), ("rated_avg", "", 6.1), ("rated_stack_avg", "", 6.4),
        ("fit_tech_n", "Java", 12), ("fit_tech_avg", "Java", 7.2), ("fit_tech_good", "Java", 9),
        ("fit_tech_n", "Git", 30), ("fit_tech_avg", "Git", 6.6), ("fit_tech_good", "Git", 12),
        ("fit_tech_n", "Go", 11), ("fit_tech_avg", "Go", 5.8), ("fit_tech_good", "Go", 2),
        ("fit_tech_n", "PHP", 6), ("fit_tech_avg", "PHP", 9.0), ("fit_tech_good", "PHP", 6),
        ("near_fit_jobs", "", 20), ("near_fit_tech", "Java", 15), ("near_fit_tech", "Git", 12),
        ("near_fit_tech", "Kubernetes", 9),
        ("near_fit_tech", "SQL", 8), ("near_fit_tech", "C#/.NET", 6), ("near_fit_tech", "SAP", 3),
        ("pair_techs", "Java", 40), ("pair_techs", "React", 30), ("pair_techs", "TypeScript", 20),
        ("tech_pairs", "React|TypeScript", 15), ("tech_pairs", "Java|React", 5),
    ])
    view = market.dashboard()
    data, sub = view["data"], view["sub"]
    assert data["fit_tech"] == [("Java", 7.2, 12, 9), ("Go", 5.8, 11, 2)], "PHP has too few rated jobs, Git is generic"
    assert data["fit_mean"] == 6.4, "the rated jobs that name a technology"
    assert sub["fit_tech"].startswith("Jobs asking for Java suit you best (7.2 on average), Go least (5.8)")
    assert data["gaps"] == [("Kubernetes", 9, "ramp-2"), ("SQL", 8, "ramp-3"), ("C#/.NET", 6, "ramp-1"),
                            ("SAP", 3, "chart-context")], "Java is yours, Git generic; SQL is in the CV (PostgreSQL)"
    assert [label for label, _ in view["legend"]["gaps"]] == [
        "In your CV, not your stack", "On your learning list", "New to you", "On your avoid list"]
    assert sub["gaps"].endswith("Kubernetes would open the most: 9 of them")

    pairs = view["pairs"]
    assert pairs["techs"] == [("Java", True), ("React", True), ("TypeScript", True)]
    react = pairs["rows"][1]
    assert react["cells"][1] is None, "no cell for a technology with itself"
    assert react["cells"][2]["n"] == 15 and react["cells"][2]["v"] == 1.0
    assert react["cells"][2]["title"] == ("React and TypeScript: 15 open jobs ask for both, 50% of the 30 React jobs "
                                          "and 75% of the 20 TypeScript jobs")
    assert pairs["rows"][0]["cells"][2] == {"n": 0, "v": 0.0, "title": "No open job asks for both Java and TypeScript"}
    assert react["partners"] == "TypeScript (15), Java (5)"
    assert sub["pairs"] == ("Asked for together most: React + TypeScript (15), Java + React (5), Java + TypeScript (0)."
                            " Your Java comes most with React (5)")

    html = TestClient(create_app()).get("/market").text
    assert '<td style="--v:1.0" title="React and TypeScript: 15 open jobs ask for both' in html
    assert '<th scope="row" class="mine">React<span class="n">30</span></th>' in html
    for text in ("Kinds of IT jobs", "Employer size", "Good matches found per week", "Your experience against each level",
                 "How each technology&#39;s jobs fit you", "Skills that would widen your matches", "Skills that go together",
                 "/static/charts.js"):
        assert text in html, text
    assert "Not enough rated jobs yet" not in html and "No roles yet" in html


def test_cv_mentions_reads_spellings_and_leaves_plain_words_alone():
    cv = "Python and PostgreSQL. Services in Go; C++ and C# on .NET; REST APIs; k8s. I like to go hiking, rest well."
    assert market.cv_mentions(cv, "SQL"), "any SQL database counts"
    assert market.cv_mentions(cv, "Go") and market.cv_mentions(cv, "REST") and market.cv_mentions(cv, "Kubernetes")
    assert market.cv_mentions(cv, "C#/.NET") and market.cv_mentions(cv, "C++")
    assert not market.cv_mentions(cv, "C"), "C++ and C# don't say C"
    assert not market.cv_mentions("I like to go hiking and rest", "Go")
    assert not market.cv_mentions("I like to go hiking and rest", "REST")
    assert not market.cv_mentions(cv, "Java")
    assert {"docker", "kubernetes", "spring", "ai/llm", "sap"} <= market.profile_techs(
        ["Docker/Kubernetes", "Spring Boot", "LLM/RAG applications", "SAP/ABAP"])


def test_triage_against_rating_and_what_each_channel_costs(db):
    ids = _rated_three(db)  # triaged 9, 6 and 3; Opus rated the first two 9 and 6
    out = ops.triage_vs_rating()
    assert out["data"]["rows"] == [["5", [0, 0, 0]], ["6", [1, 0, 0]], ["7", [0, 0, 0]], ["8", [0, 0, 0]],
                                   ["9", [0, 0, 1]], ["10", [0, 0, 0]]], "from the shortlist cutoff up"
    assert [r[0] for r in out["table"]["rows"]] == ["3", "6", "9"] and out["table"]["rows"][0][5] == "1", "not rated"
    assert out["sub"] == ("Jobs Haiku triages 5 or more go to Opus. Of the 1 it triaged 6, 0% scored 6.5 or more "
                          "(0 of them 8 or more)")

    with db.session_scope() as s:  # one job at the cutoff; the one triaged 3 rated anyway (rescored by hand)
        s.get(JobCluster, ids[1]).triage_score = 5
        s.get(JobCluster, ids[2]).overall_score = 4.0
    out = ops.triage_vs_rating()
    assert out["data"]["rows"][0] == ["5", [1, 0, 0]] and len(out["data"]["rows"]) == 6, "nothing below the cutoff"
    assert out["table"]["rows"][0][:2] == ["3", "1"], "the table keeps it"
    assert out["sub"].startswith("Jobs Haiku triages 5 or more go to Opus. Of the 1 it triaged 5, 0% scored")

    with db.session_scope() as s:
        sid = s.scalar(select(Source.id).where(Source.key == "fake:q"))
        s.add(ProviderUsage(provider="brightdata", operation="request", cost_usd=0.5, source_id=sid, purpose="source"))
        s.add(ProviderUsage(provider="brightdata", operation="request", cost_usd=0.2, purpose="discovery"))
    value = ops.channel_value()
    assert value["data"]["spend"] == [["Fake", 0.5]]
    assert value["data"]["found"]["rows"] == [["Fake", [1, 2]]], "one of the three new jobs is a good match"
    assert value["table"]["rows"] == [["Fake", "$0.50", "3", "1", "$0.50"]]
    assert value["sub"] == ("Last 30 days: Fake found 1 good match first for $0.50. Not shown: $0.20 spent finding "
                            "companies and learning careers pages")
    assert len(ids) == 3


def test_coverage_and_how_soon_ads_reach_you(db):
    _ingest_three(db)  # Acme's jobs, seen on a job board only
    cov = ops.coverage()
    assert cov["data"]["rows"] == [["Employers hiring", [0, 1]], ["Open IT jobs", [0, 3]]]
    assert cov["unwatched"] == [{"name": "Acme d.o.o.", "jobs": 3, "why": "Website not known"}]
    assert cov["sub"].startswith("Job Radar reads the careers page or ATS board of 0 of the 1 employers hiring")

    sid = _make_source(db, key="fake:dated")
    FakeAdapter.drafts = []
    run_source(sid, router=FakeRouter())  # the baseline: nothing yet
    now = utcnow()
    FakeAdapter.drafts = [_draft(str(10 + h), f"Developer {h}", posted_at=now - timedelta(hours=h)) for h in range(2, 7)]
    run_source(sid, router=FakeRouter())
    lag = ops.detection_lag()
    assert [(ch, round(m), n, within) for ch, m, n, within in lag["data"]] == [("Fake", 4, 5, 5)]
    assert lag["table"]["rows"][0][1:4] == ["4.0 h", "100%", "5"]
    assert ops.hours(3.25) == "3.2 h" and ops.hours(18.4) == "18 h" and ops.hours(60) == "2.5 days"


def test_usage_and_sources_pages_draw_their_charts(db):
    _rated_three(db)
    client = TestClient(create_app())
    usage = client.get("/usage").text
    for text in ("Haiku&#39;s triage score against Opus&#39;s rating", "What each channel costs, and the jobs it finds first",
                 'id="triage"', 'id="spend"', 'id="found"', "/static/charts.js", "JRCharts.draw"):
        assert text in usage, text
    sources = client.get("/sources").text
    for text in ("How much of the hiring Job Radar watches", "The biggest employers seen only on job boards",
                 '<a href="/companies?q=Acme%20d.o.o.">Acme d.o.o.</a>', "How soon new ads reach you",
                 "Not enough dated ads yet", 'id="coverage"'):
        assert text in sources, text
    assert re.search(r'"coverage": \{"series": \[\{"label": "Careers page or ATS board watched"', sources)
