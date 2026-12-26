from __future__ import annotations

from fastapi.testclient import TestClient
from test_ingest import FakeAdapter, _draft, _make_source

from jobradar.pipeline.ingest import run_source
from conftest import FakeRouter


def test_pages_render_and_status_update(db):
    from jobradar.web.app import create_app

    sid = _make_source(db, key="fake:web")
    FakeAdapter.drafts = [_draft("1", "Python Backend Developer")]
    run_source(sid, router=FakeRouter())
    c = TestClient(create_app())
    for path in ("/jobs", "/jobs?unrated=1", "/sources", "/companies", "/market", "/usage"):
        r = c.get(path)
        assert r.status_code == 200, path
    assert "Python Backend Developer" in c.get("/jobs?unrated=1").text
    from sqlalchemy import select

    from jobradar.db.models import JobCluster

    with db.session_scope() as s:
        cid = s.scalar(select(JobCluster.id))
    assert c.get(f"/jobs/{cid}").status_code == 200
    r = c.post(f"/jobs/{cid}/status", data={"status": "applied"})
    assert r.status_code == 200 and '<input type="hidden" name="status" value="applied"' in r.text
    assert 'class="select status" data-select data-status="applied"' in r.text, "the pill's colour follows its state"
    assert '<span data-select-label>Applied</span>' in r.text
    assert f'hx-post="/jobs/{cid}/status"' in r.text, "a pick posts the status"
    assert 'hx-target="closest .select"' in r.text, "and the reply replaces the whole pill"
    with db.session_scope() as s:
        assert s.get(JobCluster, cid).user_status == "applied"
    r = c.post(f"/jobs/{cid}/status", data={"status": "nonsense"})
    assert 'name="status" value="applied"' in r.text, "an unknown status keeps the stored one, and the pill shows it"


def test_jobs_on_the_company_website_are_marked(db):
    from sqlalchemy import select

    from jobradar.db.models import JobCluster
    from jobradar.web.app import create_app

    careers, board = _make_source(db, key="fake:careers", kind="careers"), _make_source(db, key="fake:board")
    FakeAdapter.drafts = [_draft("1", "Python Backend Developer"), _draft("4", "Go Developer")]
    run_source(careers, router=FakeRouter())
    # the same Python job on a board, with the longer ad: the job page's "Open posting" goes there
    FakeAdapter.drafts = [_draft("2", "Python Backend Developer", description="Python " * 40),
                          _draft("3", "Java Developer")]
    run_source(board, router=FakeRouter())
    c = TestClient(create_app())
    html = c.get("/jobs?unrated=1").text
    assert html.count('class="site-line"') == 2, "the Python and Go jobs, not the Java one"
    assert html.count("badge violet solid") == 1 and "not seen on LinkedIn or job boards" in html, "Go: site only"
    assert "also on Fake" in html, "Python: on the board too"
    with db.session_scope() as s:
        ids = {c.title: c.id for c in s.scalars(select(JobCluster))}
    python = c.get(f"/jobs/{ids['Python Backend Developer']}").text
    assert 'href="https://example.hr/1" target="_blank" rel="noopener">Open their ad' in python
    go = c.get(f"/jobs/{ids['Go Developer']}").text
    assert 'class="site-line"' in go and "Open their ad" not in go, "its posting is the company's ad"
    assert 'class="site-line"' not in c.get(f"/jobs/{ids['Java Developer']}").text


def test_jobs_filters_are_dropdowns_that_show_the_current_choice(db):
    import re

    from jobradar.web.app import create_app

    sid = _make_source(db, key="fake:dropdowns")
    FakeAdapter.drafts = [_draft("1", "Python Backend Developer")]
    run_source(sid, router=FakeRouter())
    html = TestClient(create_app()).get("/jobs?unrated=1&mode=hr&min=6.5&sort=new").text
    assert "<select" not in html, "no native selects left"

    def dropdown(name: str) -> tuple[str, str, list[str]]:
        """(the input's value, the trigger's label, the options marked selected) of one dropdown"""
        start = rf'<div class="select[^"]*" data-select[^>]*>\s*<input type="hidden" name="{name}"'
        block = re.search(start + r".*?</div>\s*</div>", html, re.S).group(0)
        value = re.search(r'value="([^"]*)"', block).group(1)
        label = re.search(r"<span data-select-label>(.*?)</span>", block).group(1)
        return value, label, re.findall(r'data-value="([^"]*)" aria-selected="true"', block)

    assert dropdown("mode") == ("hr", "Croatia", ["hr"])
    assert dropdown("min") == ("6.5", "Score ≥ 6.5", ["6.5"])
    assert dropdown("sort") == ("new", "Newest first", ["new"])
    assert dropdown("verdict") == ("", "Any verdict", [""]), "the default"
    assert dropdown("status") == ("new", "New", ["new"]), "the job's status pill"
    assert html.count('role="combobox"') == 5, "four filters and the job's pill"
    assert 'aria-controls="f-mode-list"' in html and 'id="f-mode-list" role="listbox"' in html


def test_jobs_status_filter_takes_bundles_and_any_mix(db):
    from sqlalchemy import select

    from jobradar.db.models import JobCluster
    from jobradar.web.app import STATUSES, _status_choice, _status_label, create_app

    assert _status_choice("todo") == ("todo", ["new", "seen", "interested"])
    assert _status_choice("interested,new,seen") == ("todo", ["new", "seen", "interested"]), "a mix equal to a bundle"
    assert _status_choice("offer,new") == ("new,offer", ["new", "offer"])
    assert _status_choice("applied") == ("applied", ["applied"]), "old single-status links"
    assert _status_choice("") == ("all", STATUSES), "old 'All statuses' links"
    assert _status_choice("nonsense")[0] == "todo", "falls back to the default"
    assert _status_label("todo", ["new", "seen", "interested"]) == "Can still apply"
    assert _status_label("new,offer", ["new", "offer"]) == "New or Offer"
    assert _status_label("new,seen,offer", ["new", "seen", "offer"]) == "3 statuses"

    sid = _make_source(db, key="fake:status")
    FakeAdapter.drafts = [_draft("1", "Alpha Developer"), _draft("2", "Beta Developer"), _draft("3", "Gamma Developer")]
    run_source(sid, router=FakeRouter())
    with db.session_scope() as s:
        for c in s.scalars(select(JobCluster)):
            c.user_status = {"Alpha Developer": "seen", "Beta Developer": "applied"}.get(c.title, "rejected")
    c = TestClient(create_app())

    def shown(status: str) -> set[str]:
        html = c.get(f"/jobs?unrated=1&status={status}").text
        return {t for t in ("Alpha", "Beta", "Gamma") if f"{t} Developer</a>" in html}

    assert shown("active") == {"Alpha", "Beta"}
    assert {t for t in ("Alpha", "Beta", "Gamma") if f"{t} Developer</a>" in c.get("/jobs?unrated=1").text} == {"Alpha"},         "by default the list shows the jobs you can still apply to"
    assert shown("todo") == {"Alpha"}
    assert shown("seen,rejected") == {"Alpha", "Gamma"}
    assert shown("all") == {"Alpha", "Beta", "Gamma"}
    html = c.get("/jobs?unrated=1&status=seen,rejected").text
    assert 'name="status" value="seen,rejected"' in html and "Seen or Rejected" in html
    assert '"rejected": 1' in html and '"applied": 1' in html, "the menu's per-status counts ride on #results"


def test_dashboard_assets_theme_and_source_toggle(db):
    from jobradar.db.models import Source
    from jobradar.util import utcnow
    from jobradar.web.app import _ago, _initials, create_app

    sid = _make_source(db, key="fake:toggle")
    c = TestClient(create_app())
    html = c.get("/jobs").text
    assert "/static/app.css?v=" in html and "/static/app.js?v=" in html
    assert 'data-theme-set="dark"' in html and "jr-theme" in html, "theme switch + the no-flash script in <head>"
    for path in ("/static/app.css", "/static/app.js", "/static/favicon.svg"):
        assert c.get(path).status_code == 200, path

    r = c.post(f"/sources/{sid}/toggle")
    assert r.status_code == 200 and 'role="switch"' in r.text and 'aria-checked="false"' in r.text
    with db.session_scope() as s:
        assert s.get(Source, sid).enabled is False
    assert 'aria-checked="true"' in c.post(f"/sources/{sid}/toggle").text

    assert _initials("Space Inch") == "SI" and _initials("Datatonic") == "D" and _initials("") == "?"
    assert _ago(utcnow()) == "today" and _ago(None) == "–"


def test_scheduler_tick_runs_end_to_end_without_claude(db):
    from jobradar.scheduler import tick

    _make_source(db, key="fake:tick")
    FakeAdapter.drafts = [_draft("1", "Java Developer")]
    import jobradar.fetch.router as r

    r.default_router.cache_clear()
    from unittest.mock import patch

    with patch("jobradar.fetch.router.default_router", return_value=FakeRouter()):
        rep = tick(use_claude=False, notify=True)
    assert any(k == "fake:tick" for k, *_ in rep["sources"])
    assert "skipped" not in rep


def test_a_failing_step_never_stops_the_tick(db, monkeypatch):
    """Until 2026-12-25 the emails, the market step and monthly discovery weren't guarded: one of them raising stopped
    the rest of the tick (publishing, backups), and the next tick the same way."""
    from unittest.mock import patch

    import jobradar.fetch.router as r
    from jobradar.agent.runner import ClaudeError
    from jobradar.pipeline import notify
    from jobradar.scheduler import tick

    def header_error(*a, **kw):
        raise ValueError("Header values may not contain linefeed or carriage return characters")

    def claude_error(*a, **kw):
        raise ClaudeError("Claude error (discover): error_max_turns")

    monkeypatch.setattr(notify, "send_instant_alerts", header_error)
    monkeypatch.setattr("jobradar.market.maybe_snapshot_and_report", header_error)
    monkeypatch.setattr("jobradar.discovery.monthly.maybe_run_monthly_discovery", claude_error)
    reached = []
    monkeypatch.setattr("jobradar.backup.maybe_backup", lambda: reached.append("backup") or "backup.db")
    r.default_router.cache_clear()
    with patch("jobradar.fetch.router.default_router", return_value=FakeRouter()):
        rep = tick(use_claude=False, notify=True)
    assert reached == ["backup"] and rep["backup"] == "backup.db", "the steps after the failing ones still ran"
    with db.session_scope() as s:
        assert notify.get_state(s, "last_tick").get("at")


def test_tick_lock_is_exclusive(db):
    from jobradar.scheduler import tick_lock

    with tick_lock() as first:
        assert first is True
        import subprocess
        import sys

        code = "from jobradar.scheduler import tick_lock\nwith tick_lock() as got: print(got)"
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**__import__("os").environ})
        assert out.stdout.strip() == "False", out.stderr[-500:]
    with tick_lock() as again:
        assert again is True


def test_restart_endpoint_only_from_this_machine(db):
    from fastapi.testclient import TestClient

    from jobradar.web.app import create_app

    r = TestClient(create_app()).post("/admin/restart")
    assert r.status_code == 403, "TestClient connects as 'testclient': like any address that isn't this machine"


def test_companies_page_is_searched_filtered_and_paged_on_the_server(db):
    import json

    from jobradar.db.models import Company
    from jobradar.web.app import _page_window, create_app

    assert _page_window(1, 1) == [1]
    assert _page_window(1, 4) == [1, 2, 3, 4]
    assert _page_window(10, 30) == [1, None, 8, 9, 10, 11, 12, None, 30]
    with db.session_scope() as s:
        for i in range(230):
            s.add(Company(name=f"Firma {i:03d} d.o.o.", norm_name=f"firma {i:03d}", status="candidate",
                          discovered_via="list:register", city="Zagreb"))
        s.add(Company(name="Kod Čakovec d.o.o.", norm_name="kod cakovec", status="active", city="Čakovec"))
        s.add(Company(name="Pekara d.o.o.", norm_name="pekara", status="ignored",
                      notes=json.dumps({"triage": "drop: bakery, not a software company"})))
    c = TestClient(create_app())

    def names(path: str) -> list[str]:
        html = c.get(path).text
        return [n for n in ("Kod Čakovec d.o.o.", "Pekara d.o.o.", *(f"Firma {i:03d} d.o.o." for i in range(230)))
                if f"<b>{n}</b>" in html]

    first = c.get("/companies").text
    assert "<b>1–100</b> of 232 companies" in first and 'href="/companies?page=3"' in first
    assert 'data-defaults' in first and 'id="company-status"' in first
    assert len(names("/companies")) == 100 and len(names("/companies?page=3")) == 32
    assert len(names("/companies?page=99")) == 32, "a page past the end shows the last one"
    assert names("/companies?status=ignored") == ["Pekara d.o.o."]
    assert names("/companies?q=bakery") == ["Pekara d.o.o."], "Claude's note is searchable"
    assert names("/companies?q=%C4%8Dakovec") == ["Kod Čakovec d.o.o."], "case-insensitive beyond ASCII"
    html = c.get("/companies?q=firma&status=candidate&page=2").text
    assert len(names("/companies?q=firma&status=candidate&page=2")) == 100
    assert 'href="/companies?q=firma&amp;status=candidate&amp;page=3"' in html, "pages keep the filters"
    assert 'href="/companies?q=firma" data-set="status" data-value=""' in html, "status links keep the search, page 1"
    seg = html.split('id="company-status"', 1)[1].split("</div>", 1)[0]
    # the response replaces these buttons (hx-select-oob): one sending its own request made htmx paste the whole page
    # into the results, so they only set the form's field and app.js submits the form
    assert "hx-get" not in seg and seg.count('data-set="status"') == 2
    assert ">Active <" not in html, "statuses with no match under the search are left out"
    assert "No companies match." in c.get("/companies?q=nothing-like-this").text


def test_market_chart_marks_changes_in_what_is_tracked(db, tmp_path):
    from datetime import timedelta

    from jobradar import market, settings
    from jobradar.db.models import MarketSnapshot
    from jobradar.util import utcnow
    from jobradar.web.app import create_app

    today = utcnow().date()
    days = [today - timedelta(days=n) for n in (6, 3, 2, 1)]  # no snapshots 5 and 4 days ago
    with db.session_scope() as s:
        for i, d in enumerate(days):
            s.add(MarketSnapshot(day=d, scope="all", metric="open_it_jobs", dimension="", value=100.0 + 50 * i))

    def event(ago: int, label: str) -> str:
        return f"  - day: {today - timedelta(days=ago)}\n    label: {label}\n    detail: why {label}\n"

    (tmp_path / "config.yaml").write_text("market_events:\n" + event(30, "Before the chart") + event(5, "In a gap")
                                          + event(2, "On a snapshot") + event(0, "Not snapshotted yet"), encoding="utf-8")
    settings.reset_caches()

    marks = market.coverage_events(days)
    assert [(m["n"], m["day"], m["label"]) for m in marks] == [
        (1, days[1].isoformat(), "In a gap"), (2, days[2].isoformat(), "On a snapshot")
    ], "an event shows on the next snapshot (the count changes there); ones outside the chart are left out"
    assert market.coverage_events([]) == []

    html = TestClient(create_app()).get("/market").text
    assert "Dashed lines mark changes in what Job Radar tracks" in html
    gap = today - timedelta(days=5)
    assert f'<span class="ev-day">{gap.day} {market.MONTHS[gap.month - 1]}</span>In a gap' in html, "the key"
    assert f'<span title="why In a gap">In a gap ({gap.day} {market.MONTHS[gap.month - 1]})</span>' in html, \
        "the table names it on the day it shows, with its own date"
    assert '"label": "On a snapshot"' in html and "Not snapshotted yet" not in html
