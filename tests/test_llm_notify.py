from __future__ import annotations

from datetime import timedelta

from conftest import FakeRouter
from sqlalchemy import select
from test_ingest import FakeAdapter, _draft, _make_source

from jobradar.agent.prompts import METRICS, RATING_SCHEMA, TRIAGE_SCHEMA
from jobradar.agent.runner import ClaudeDeferred
from jobradar.db.models import Evaluation, JobCluster, LLMTask, Notification
from jobradar.pipeline import llm_queue, notify
from jobradar.pipeline.ingest import run_source
from jobradar.settings import Profile
from jobradar.util import utcnow

PROFILE = Profile(name="Test", cv_markdown="Python/FastAPI developer, 2 years.")


def _ingest_three(db, *, baseline_first=True) -> list[int]:
    sid = _make_source(db, key="fake:q")
    if baseline_first:
        FakeAdapter.drafts = []
        run_source(sid, router=FakeRouter())  # empty baseline run, so the next postings are "new"
    FakeAdapter.drafts = [_draft("1", "Python Backend Developer"), _draft("2", "Java Developer"), _draft("3", "QA Engineer")]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        return [c.id for c in s.scalars(select(JobCluster).order_by(JobCluster.id))]


def fake_claude_factory(triage_scores: dict[int, int], rating_scores: dict[int, int], calls: list):
    def fake(**kw):
        calls.append(kw["kind"])
        import json
        import re

        keys = re.findall(r'"key": "(j\d+)"', kw["prompt"])
        if kw["kind"] == "triage":
            assert kw["schema"] is TRIAGE_SCHEMA and kw["model"] == "claude-haiku-5-5"
            return {"results": [{"key": k, "triage_score": triage_scores[int(k[1:])], "relevant": True, "reason": "x",
                                 "is_software_role": True, "stack": ["python"], "seniority": "medior", "years_required": 2,
                                 "remote_policy": "hybrid", "eligible_from_croatia": "yes", "languages_required": [],
                                 "salary_eur_month_min": None, "salary_eur_month_max": None} for k in keys]}
        assert kw["schema"] is RATING_SCHEMA and kw["model"] == "claude-opus-5-5"
        out = []
        for k in keys:
            v = rating_scores[int(k[1:])]
            out.append({"key": k, "scores": {m: (None if m == "compensation" else v) for m in METRICS},
                        "dealbreaker_hit": False, "dealbreaker_reason": None, "verdict": "apply" if v >= 8 else "maybe",
                        "summary": "You'd fit.", "highlights": ["FastAPI"], "red_flags": [], "is_software_role": True,
                        "stack": ["python"], "seniority": "medior", "years_required": 2, "remote_policy": "hybrid",
                        "eligible_from_croatia": "yes", "languages_required": [], "salary_eur_month_min": None,
                        "salary_eur_month_max": None})
        json.dumps(out)
        return {"results": out}

    return fake


def test_triage_shortlist_rate_and_instant_alert(db):
    ids = _ingest_three(db)
    calls: list[str] = []
    fake = fake_claude_factory({ids[0]: 9, ids[1]: 6, ids[2]: 3}, {ids[0]: 9, ids[1]: 6}, calls)
    out = llm_queue.drain(claude=fake)
    assert out["triaged"] == 3 and out["shortlisted"] == 2 and out["rated"] == 2
    assert calls == ["triage", "rating"], "one batched call each"
    with db.session_scope() as s:
        c0 = s.get(JobCluster, ids[0])
        assert c0.overall_score == 9.0 and c0.verdict == "apply"  # compensation=None renormalised away
        assert s.get(JobCluster, ids[2]).overall_score is None, "low triage score never reaches Opus"
        assert len(s.scalars(select(Evaluation)).all()) == 2
    assert notify.send_instant_alerts() == 1
    assert notify.send_instant_alerts() == 0, "never alert twice"
    with db.session_scope() as s:
        n = s.scalar(select(Notification).where(Notification.kind == "instant"))
        assert n.status == "skipped" and "outbox" in n.error  # no SMTP in tests → saved to outbox
    assert list(notify.outbox_dir().glob("*-instant.html"))


def test_baseline_jobs_dont_trigger_instant_alerts(db):
    sid = _make_source(db, key="fake:b")
    FakeAdapter.drafts = [_draft("1", "Python Backend Developer")]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        cid = s.scalar(select(JobCluster.id))
    llm_queue.drain(claude=fake_claude_factory({cid: 9}, {cid: 9}, []))
    assert notify.send_instant_alerts() == 0
    assert notify.send_baseline_digest() == 1
    assert notify.send_baseline_digest() == 0, "baseline digest is one-time"


def test_already_open_jobs_after_the_baseline_digest_go_in_the_daily_digest(db):
    sid = _make_source(db, key="fake:b")
    FakeAdapter.drafts = [_draft("1", "Python Backend Developer")]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        first = s.scalar(select(JobCluster.id))
    llm_queue.drain(claude=fake_claude_factory({first: 9}, {first: 9}, []))
    assert notify.send_daily_digest() == 0, "already-open jobs wait for the baseline digest"
    assert notify.send_baseline_digest() == 1
    # A company tracked later: its first scrape is a baseline too, so its open jobs are never "new".
    sid2 = _make_source(db, key="fake:c")
    FakeAdapter.drafts = [_draft("7", "Python Developer", company="Beta d.o.o.")]
    run_source(sid2, router=FakeRouter())
    with db.session_scope() as s:
        late = s.scalar(select(JobCluster.id).where(JobCluster.id != first))
        assert s.get(JobCluster, late).is_baseline
    llm_queue.drain(claude=fake_claude_factory({late: 8}, {late: 8}, []))
    assert notify.send_instant_alerts() == 0, "not a new posting, so no instant alert"
    assert notify.send_daily_digest() == 1
    with db.session_scope() as s:
        n = s.scalars(select(Notification).where(Notification.kind == "digest")).all()[-1]
        assert n.cluster_ids == [late], "the job already in the baseline digest isn't repeated"
    assert list(notify.outbox_dir().glob("*-digest.html"))[-1].read_text(encoding="utf-8").count("already open") == 2


def test_market_snapshot_and_weekly_report_catch_up_after_sleep(db):
    from datetime import datetime

    from jobradar import market

    tuesday_morning = datetime(2026, 11, 17, 7, 5)  # the laptop slept through Monday's 08:00 slot
    out = market.maybe_snapshot_and_report(tuesday_morning)
    assert "snapshot_rows" in out, "the first tick of the day takes the snapshot"
    assert "report" in out, "a missed Monday report goes out on the next tick that week"
    assert market.maybe_snapshot_and_report(tuesday_morning) is None, "once a day / once a week"


def test_deferred_claude_keeps_tasks(db):
    _ingest_three(db)

    def deferring(**kw):
        raise ClaudeDeferred("limit", utcnow() + timedelta(hours=2))

    out = llm_queue.drain(claude=deferring)
    assert "limit" in out["stopped"]
    with db.session_scope() as s:
        tasks = s.scalars(select(LLMTask)).all()
        assert all(t.status == "pending" and t.not_before > utcnow() for t in tasks)
        assert all(t.attempts == 0 for t in tasks), "deferral doesn't burn retry attempts"


def test_weighted_overall_renormalises_and_dealbreaker():
    w = {"a": 0.5, "b": 0.5}
    assert llm_queue.weighted_overall({"a": 8, "b": None}, w) == 8.0
    assert llm_queue.weighted_overall({"a": 8, "b": 6}, w) == 7.0


def test_the_verdict_bounds_the_score():
    w = {"tech_fit": 0.5, "seniority_fit": 0.2, "location_fit": 0.3}
    great_but_senior = {"tech_fit": 10, "seniority_fit": 2, "location_fit": 10}  # weighted 8.4
    assert llm_queue.final_score(great_but_senior, w, verdict="apply", dealbreaker=False) == 8.4
    assert llm_queue.final_score(great_but_senior, w, verdict="maybe", dealbreaker=False) == 7.9, "no instant alert"
    assert llm_queue.final_score(great_but_senior, w, verdict="skip", dealbreaker=False) == 5.9, "not even the digest"
    assert llm_queue.final_score(great_but_senior, w, verdict="apply", dealbreaker=True) == 4.0
    assert llm_queue.final_score({"tech_fit": 3, "seniority_fit": 3, "location_fit": 3}, w, verdict="skip",
                                 dealbreaker=False) == 3.0, "a cap never raises a score"


def test_rescore_applies_current_weights_and_caps_to_stored_ratings(db):
    ids = _ingest_three(db)
    fake = fake_claude_factory({ids[0]: 9, ids[1]: 9, ids[2]: 3}, {ids[0]: 9, ids[1]: 9}, [])
    llm_queue.drain(claude=fake)
    with db.session_scope() as s:  # an old rating: stored before the verdict bounded the score
        c = s.get(JobCluster, ids[1])
        ev = s.scalar(select(Evaluation).where(Evaluation.cluster_id == c.id))
        ev.verdict, c.verdict, c.overall_score = "skip", "skip", 9.0
    out = llm_queue.rescore()
    assert out == {"rescored": 1, "up": 0, "down": 1}
    with db.session_scope() as s:
        assert s.get(JobCluster, ids[1]).overall_score == 5.9 and s.get(JobCluster, ids[0]).overall_score == 9.0
    assert llm_queue.rescore()["rescored"] == 0


def test_market_counts_flows_over_complete_days(db):
    from jobradar import market
    from jobradar.db.models import MarketSnapshot

    ids = _ingest_three(db)  # three new IT jobs, first seen today
    with db.session_scope() as s:
        yesterday = utcnow() - timedelta(days=1)
        for cid in ids:
            s.get(JobCluster, cid).first_seen_at = yesterday
    market.snapshot()
    with db.session_scope() as s:
        rows = {(r.day, r.metric): r.value for r in s.scalars(select(MarketSnapshot))}
    today = utcnow().date()
    assert rows[(yesterday.date(), "new_it_jobs")] == 3.0, "yesterday's new jobs are counted once the day is over"
    assert (today, "new_it_jobs") not in rows, "a day that has just started isn't counted as 0"
    assert rows[(today, "open_it_jobs")] == 3.0
    market.snapshot()  # idempotent: no unique-constraint clash, same numbers
    assert sum(v for _, v in market.series("new_it_jobs", days=7)) == 3.0


def test_market_snapshot_describes_the_ads_and_how_they_fit_you(db):
    from fastapi.testclient import TestClient

    from jobradar import market
    from jobradar.db.models import MarketSnapshot
    from jobradar.settings import load_profile
    from jobradar.web.app import create_app

    ids = _ingest_three(db)  # all three triaged as a hybrid, medior Python job asking for 2 years; two rated, 9 and 6
    llm_queue.drain(claude=fake_claude_factory({ids[0]: 9, ids[1]: 6, ids[2]: 3}, {ids[0]: 9, ids[1]: 6}, []))
    market.snapshot()
    with db.session_scope() as s:
        snap = {(r.metric, r.dimension): r.value for r in s.scalars(
            select(MarketSnapshot).where(MarketSnapshot.day == utcnow().date(), MarketSnapshot.scope == "all"))}
    assert snap[("by_work_mode", "hybrid")] == 3 and snap[("by_years_required", "2")] == 3
    assert snap[("by_tech_seniority", "Python|mid")] == 3 and snap[("by_tech", "Python")] == 3
    assert snap[("channel_only", "Fake")] == 3 and snap[("jobs_on_several_channels", "")] == 0, "one board only"
    assert snap[("ads_with_salary", "")] == 0
    assert [snap[("fit_funnel", k)] for k in ("open", "rated", "maybe", "apply", "strong")] == [3, 2, 2, 1, 1]
    assert snap[("fit_factor_avg", "tech_fit")] == 7.5 and snap[("fit_factor_n", "tech_fit")] == 2
    assert snap[("fit_factor_low", "tech_fit")] == 0
    assert ("fit_factor_avg", "compensation") not in snap, "no salary stated: left out, not averaged as 0"

    assert market._levels([("unknown", 5), ("senior", 9), ("junior", 2), ("principal", 1)]) == [
        ("Junior", 2), ("Senior", 9), ("Principal", 1), ("Not stated", 5)], "levels in order, then the rest"
    assert market._cities([("Zagreb", 9), ("unknown", 4), ("Split", 2)], n=2) == [("Zagreb", 9), ("Not stated", 4)]
    view = market.dashboard()
    mine = load_profile().preferences.years_experience
    assert view["sub"]["funnel"] == "Claude says apply to 1 of the 3 open IT jobs; 1 is rated 8 or more"
    assert view["sub"]["work_mode"] == "Of the 3 ads that say: 0% remote, 100% hybrid, 0% on-site"
    assert view["sub"]["channels"].startswith("0% of open IT jobs were found only on the companies' own")
    assert view["sub"]["experience"].startswith(f"{3 if mine >= 2 else 0} of the 3 ads that state it")
    assert view["data"]["tech"]["rows"] == [["Python", [0, 3, 0, 0]]]
    assert view["kpi"]["salary"] == (0, 0) and view["kpi"]["tech"] == ("Python", 3)

    html = TestClient(create_app()).get("/market").text
    for text in ("Where the open jobs were found", "What holds your matches back", "From the market to your shortlist",
                 "Experience asked for", "Ads with a salary", "Intern or junior", "Verdict maybe or apply"):
        assert text in html, text
    assert '<td>Tech stack</td><td class="num">7.5</td>' in html, "the factors' table view"


def test_rescore_leaves_jobs_waiting_for_a_fresh_rating_alone(db):
    ids = _ingest_three(db)
    llm_queue.drain(claude=fake_claude_factory({ids[0]: 9, ids[1]: 9, ids[2]: 3}, {ids[0]: 9, ids[1]: 9}, []))
    with db.session_scope() as s:  # the full description arrived: triage and score were cleared for a re-run
        c = s.get(JobCluster, ids[0])
        c.triage_score, c.overall_score, c.verdict = None, None, None
    assert llm_queue.rescore()["rescored"] == 0
    with db.session_scope() as s:
        assert s.get(JobCluster, ids[0]).overall_score is None
