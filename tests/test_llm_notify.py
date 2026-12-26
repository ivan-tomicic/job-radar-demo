from __future__ import annotations

from datetime import timedelta

from conftest import FakeRouter
from sqlalchemy import select
from test_ingest import FakeAdapter, _draft, _make_source

from jobradar.agent.prompts import METRICS, RATING_SCHEMA, TRIAGE_SCHEMA
from jobradar.agent.runner import ClaudeDeferred, ClaudeUnavailable
from jobradar.db.models import Evaluation, JobCluster, LLMTask, Notification, Posting, Source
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
                                 "salary_eur_month_min": None, "salary_eur_month_max": None, "role": "backend"}
                                for k in keys]}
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


def test_emails_mark_jobs_on_the_company_website(db):
    with db.session_scope() as s:
        linkedin = Source(key="li", name="LinkedIn — Croatia", kind="board", adapter="linkedin")
        careers = Source(key="acme", name="Acme (careers page)", kind="careers", adapter="careers")
        ats = Source(key="beta", name="Beta (greenhouse)", kind="ats", adapter="greenhouse")
        s.add_all([linkedin, careers, ats])
        s.flush()

        def job(title: str, score: float, *where: tuple[Source, str]) -> JobCluster:
            c = JobCluster(company_norm="acme", title=title, title_norm=title.lower(), overall_score=score)
            s.add(c)
            s.flush()
            for src, status in where:
                s.add(Posting(source_id=src.id, external_id=f"{c.id}-{src.key}", title=title, status=status,
                              url=f"https://{src.key}.example/{c.id}", cluster_id=c.id))
            s.flush()
            return c

        cards = [notify.job_card(s, c) for c in (
            job("Python Developer", 8.5, (careers, "open"), (linkedin, "closed")),  # gone from LinkedIn: site only
            job("Go Developer", 7.0, (ats, "open"), (linkedin, "open")),
            job("Java Developer", 7.0, (linkedin, "open")),
        )]
    only, also, none = (c["company_site"] for c in cards)
    assert only["only"] and only["url"].startswith("https://acme.example/")
    assert not also["only"] and also["also_on"] == ["LinkedIn"] and also["url"].startswith("https://beta.example/")
    assert none is None
    html = notify.render("email/jobs.html", heading="Daily digest", intro="", cards=cards)
    assert html.count("🏢") == 2 and html.count("background:#6d28d9") == 1, "a solid banner only for the site-only job"
    assert "not seen on LinkedIn or job boards" in html and "also on LinkedIn" in html
    text = notify.to_text(cards, "Daily digest")
    assert "🏢 ONLY ON THE COMPANY'S WEBSITE (not seen on LinkedIn or job boards): https://acme.example/" in text
    assert "🏢 On the company's website (also on LinkedIn): https://beta.example/" in text
    assert notify.send_instant_alerts() == 1
    with db.session_scope() as s:
        assert s.scalar(select(Notification.subject)).startswith("[Job Radar] 🏢 Python Developer @ acme (8.5)")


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


def test_claude_being_down_keeps_tasks_like_a_usage_limit(db):
    """An expired login or an API outage is no fault of the jobs: until 2026-12-25 three in a row would have marked
    their task failed for good."""
    _ingest_three(db)

    def down(**kw):
        raise ClaudeUnavailable("Claude unavailable (triage): Failed to authenticate", utcnow() + timedelta(minutes=30))

    for _ in range(4):
        assert "authenticate" in llm_queue.drain(claude=down)["stopped"]
        with db.session_scope() as s:  # due again right away, as if the half hour had passed
            for t in s.scalars(select(LLMTask)):
                t.not_before = None
    with db.session_scope() as s:
        assert {(t.status, t.attempts) for t in s.scalars(select(LLMTask))} == {("pending", 0)}


def test_a_title_with_a_line_break_is_mailed_on_one_line(db, monkeypatch):
    """A careers page titled a job "Job Title: \n\n Engineering Intern". A mail header can't hold a line break, and
    until 2026-12-25 the alert raised outside the SMTP try, which stopped every tick. Half an emoji (a lone surrogate,
    as a job's text can hold) made a body unsendable."""
    from jobradar import settings

    sent = []

    class FakeSMTP:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, *a):
            pass

        def send_message(self, msg):
            sent.append(msg)

    monkeypatch.setattr("smtplib.SMTP_SSL", FakeSMTP)
    for k, v in (("SMTP_HOST", "smtp.example.com"), ("SMTP_FROM", "radar@example.com"),
                 ("ALERT_EMAIL_TO", "me@example.com")):
        monkeypatch.setenv(k, v)
    settings.reset_caches()
    sid = _make_source(db, key="fake:nl")
    FakeAdapter.drafts = []
    run_source(sid, router=FakeRouter())
    FakeAdapter.drafts = [_draft("1", "Job Title: \n\n Python Backend Developer")]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        cid = s.scalar(select(JobCluster.id))
    llm_queue.drain(claude=fake_claude_factory({cid: 9}, {cid: 9}, []))
    assert notify.send_instant_alerts() == 1
    assert len(sent) == 1 and sent[0]["Subject"].startswith("[Job Radar] Job Title: Python Backend Developer @ ")
    assert notify.send_email("Feedback", "<p>Nice \ud83d</p>", "Nice \ud83d", kind="feedback") == "sent"
    assert "Nice ?" in sent[1].get_body(("plain",)).get_content()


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


def test_triage_names_the_role_and_older_jobs_get_one_from_label_roles(db):
    import re

    from jobradar.agent.prompts import ROLE_SCHEMA, TRIAGE_PROMPT_VERSION
    from jobradar.db.models import TriageResult

    ids = _ingest_three(db)
    llm_queue.drain(claude=fake_claude_factory({ids[0]: 9, ids[1]: 6, ids[2]: 3}, {ids[0]: 9, ids[1]: 6}, []))
    with db.session_scope() as s:
        tri = s.scalars(select(TriageResult)).all()
        assert {t.extracted["role"] for t in tri} == {"backend"}, "triage stores the role it names"
        assert {t.prompt_version for t in tri} == {TRIAGE_PROMPT_VERSION}
        for t in tri:  # two of them triaged before triage named the role
            if t.cluster_id != ids[2]:
                t.extracted = {k: v for k, v in t.extracted.items() if k != "role"}
    calls: list[dict] = []

    def fake(**kw):
        calls.append(kw)
        keys = re.findall(r'"key": "(j\d+)"', kw["prompt"])
        return {"results": [{"key": k, "role": "data" if k == f"j{ids[0]}" else "astrology"} for k in keys]}

    seen: list[tuple] = []
    out = llm_queue.label_roles(claude=fake, batch_size=1, progress=lambda *a: seen.append(a))
    assert [c["kind"] for c in calls] == ["label", "label"] and calls[0]["schema"] is ROLE_SCHEMA
    assert '"title": "Python Backend Developer"' in calls[0]["prompt"] + calls[1]["prompt"]
    assert out == {"labelled": 1, "failed": 1, "left": 0, "stopped": None}, "a role outside the list is dropped"
    assert len(seen) == 2 and seen[-1] == (2, 2, 1)
    with db.session_scope() as s:
        roles = {t.cluster_id: t.extracted.get("role") for t in s.scalars(select(TriageResult))}
    assert roles == {ids[0]: "data", ids[1]: None, ids[2]: "backend"}
    calls.clear()
    llm_queue.label_roles(claude=fake)
    assert len(calls) == 1 and f'"key": "j{ids[1]}"' in calls[0]["prompt"], "a re-run asks only for the one left"

    def deferring(**kw):
        raise ClaudeDeferred("limit", utcnow() + timedelta(hours=1))

    assert llm_queue.label_roles(claude=deferring)["left"] == 1, "a usage limit stops the run; the next continues"


def test_rescore_leaves_jobs_waiting_for_a_fresh_rating_alone(db):
    ids = _ingest_three(db)
    llm_queue.drain(claude=fake_claude_factory({ids[0]: 9, ids[1]: 9, ids[2]: 3}, {ids[0]: 9, ids[1]: 9}, []))
    with db.session_scope() as s:  # the full description arrived: triage and score were cleared for a re-run
        c = s.get(JobCluster, ids[0])
        c.triage_score, c.overall_score, c.verdict = None, None, None
    assert llm_queue.rescore()["rescored"] == 0
    with db.session_scope() as s:
        assert s.get(JobCluster, ids[0]).overall_score is None


def test_retriage_refreshes_jobs_triaged_with_an_older_prompt_after_new_jobs(db, monkeypatch):
    import re

    from jobradar.agent.prompts import TRIAGE_PROMPT_VERSION
    from jobradar.db.models import TriageResult

    ids = _ingest_three(db)
    llm_queue.drain(claude=fake_claude_factory({ids[0]: 9, ids[1]: 3, ids[2]: 3}, {ids[0]: 9}, []))
    with db.session_scope() as s:
        for t in s.scalars(select(TriageResult)):
            t.prompt_version = "t2"
        for cid in ids[:2]:  # two long ads; the third fit in what the old prompt read
            s.get(Posting, s.get(JobCluster, cid).best_posting_id).description = "Python backend work. " * 200
    assert llm_queue.queue_retriage(longer_than=1500, dry_run=True) == {"queued": 2, "short_ad": 1, "already_queued": 0}
    assert llm_queue.queue_retriage(longer_than=1500) == {"queued": 2, "short_ad": 1, "already_queued": 0}
    assert llm_queue.queue_retriage(longer_than=1500)["already_queued"] == 2, "queued once"

    with db.session_scope() as s:
        sid = s.scalar(select(Source.id).where(Source.key == "fake:q"))
    FakeAdapter.drafts = [*FakeAdapter.drafts, _draft("4", "Python Developer")]  # a new job arrives meanwhile
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        new_id = s.scalar(select(JobCluster.id).where(JobCluster.id.notin_(ids)))
    scores = {ids[0]: 4, ids[1]: 9, new_id: 3}
    prompts: list[str] = []

    def fake(**kw):
        prompts.append(kw["prompt"])
        return fake_claude_factory(scores, {k: 8 for k in scores}, [])(**kw)

    cfg = llm_queue.config().claude
    monkeypatch.setattr(cfg, "triage_batch_size", 1)
    monkeypatch.setattr(cfg, "max_triage_calls_per_day", llm_queue.RETRIAGE_RESERVE)  # no room left for re-triage
    monkeypatch.setattr(llm_queue, "items_today", lambda kind: 0)
    assert llm_queue.triage_batch(profile=PROFILE, claude=fake)["done"] == 1
    assert re.findall(r'"key": "(j\d+)"', prompts[0]) == [f"j{new_id}"], "the new job goes first"
    assert llm_queue.triage_batch(profile=PROFILE, claude=fake)["done"] == 0, "the reserve is kept for new jobs"

    monkeypatch.setattr(cfg, "max_triage_calls_per_day", llm_queue.RETRIAGE_RESERVE + 10)
    out = llm_queue.drain(claude=fake)
    assert out["triaged"] == 2 and out["rated"] == 1
    assert "Python backend work. " * 60 in "".join(prompts), "triage now reads well past 1,500 characters"
    with db.session_scope() as s:
        latest = {t.cluster_id: t for t in s.scalars(select(TriageResult).order_by(TriageResult.id))}
        assert latest[ids[0]].prompt_version == latest[ids[1]].prompt_version == TRIAGE_PROMPT_VERSION
        assert latest[ids[2]].prompt_version == "t2"
        c0, c1 = s.get(JobCluster, ids[0]), s.get(JobCluster, ids[1])
        assert c0.triage_score == 4 and c0.overall_score == 9.0, "a rated job keeps its rating"
        assert c1.triage_score == 9 and c1.overall_score == 8.0, "one that now makes the shortlist is rated"
        assert sorted(s.scalars(select(Evaluation.cluster_id))) == sorted(ids[:2]), "no second rating for the first"
