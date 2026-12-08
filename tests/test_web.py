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
    assert r.status_code == 200 and 'value="applied" selected' in r.text
    with db.session_scope() as s:
        assert s.get(JobCluster, cid).user_status == "applied"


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
