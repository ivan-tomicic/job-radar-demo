"""`jobradar mcp`: a stdio MCP server so an interactive Claude Code session in this repo can use the same tools
(and memory) as the headless recipe agent, plus read/update your job database.

Registered for Claude Code in .mcp.json. Every fetch goes through the FetchRouter (budgeted, cached, ledgered).
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from sqlalchemy import func, or_, select

from jobradar.db.models import JobCluster, Playbook, Source, SourceRun
from jobradar.db.session import session_scope
from jobradar.util import utcnow

server = MCPServer(
    "jobradar",
    instructions="Job Radar: Croatian IT job tracker. Use search_jobs/job_details to answer questions about matches; "
    "source_memory + fetch_page + test_recipe + save_recipe to repair or learn careers-page scrapers "
    "(always read source_memory first — it holds what was learned before).",
)

STATUSES = ("new", "seen", "interested", "applied", "interview", "offer", "rejected", "hidden")


def _source_id(key: str) -> int:
    with session_scope() as s:
        sid = s.scalar(select(Source.id).where(Source.key == key))
    if sid is None:
        raise ValueError(f"no source {key!r}")
    return sid


@server.tool()
def search_jobs(query: str = "", min_score: float = 0.0, status: str = "", limit: int = 20) -> list[dict[str, Any]]:
    """Open IT jobs, best first. query matches title/company; status filters your tracking status."""
    from jobradar.pipeline.notify import job_card

    with session_scope() as s:
        q = select(JobCluster).where(JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))
        if min_score:
            q = q.where(JobCluster.overall_score >= min_score)
        if status:
            q = q.where(JobCluster.user_status == status)
        if query:
            like = f"%{query.lower()}%"
            q = q.where(or_(func.lower(JobCluster.title).like(like), JobCluster.company_norm.like(like)))
        out = []
        for c in s.scalars(q.order_by(JobCluster.overall_score.desc().nulls_last()).limit(limit)):
            card = job_card(s, c)
            out.append({k: card[k] for k in ("id", "title", "company", "location", "work_mode", "salary", "overall",
                                             "verdict", "summary", "url")} | {"status": c.user_status})
        return out


@server.tool()
def job_details(job_id: int) -> dict[str, Any]:
    """Full card for one job: scores, reasoning, red flags, every place it is posted, description."""
    from jobradar.pipeline.notify import job_card

    with session_scope() as s:
        c = s.get(JobCluster, job_id)
        if c is None:
            return {"error": "not found"}
        card = job_card(s, c)
        from jobradar.db.models import Posting

        best = s.get(Posting, c.best_posting_id) if c.best_posting_id else None
        return {**card, "status": c.user_status, "notes": c.user_notes, "description": (best.description or "")[:8000] if best else ""}


@server.tool()
def set_job_status(job_id: int, status: str, notes: str | None = None) -> dict[str, Any]:
    """Update your tracking status (new|seen|interested|applied|interview|offer|rejected|hidden) and notes."""
    if status not in STATUSES:
        return {"error": f"status must be one of {STATUSES}"}
    with session_scope() as s:
        c = s.get(JobCluster, job_id)
        if c is None:
            return {"error": "not found"}
        c.user_status, c.user_status_at = status, utcnow()
        if notes is not None:
            c.user_notes = notes
    return {"ok": True}


@server.tool()
def list_sources(health: str = "") -> list[dict[str, Any]]:
    """Sources with health (ok|degraded|broken|needs_learning|...) and open-posting counts."""
    from jobradar.db.models import Posting

    with session_scope() as s:
        counts = dict(s.execute(select(Posting.source_id, func.count()).where(Posting.status == "open").group_by(Posting.source_id)).all())
        q = select(Source).order_by(Source.key)
        if health:
            q = q.where(Source.health == health)
        return [{"key": x.key, "adapter": x.adapter, "health": x.health, "reason": x.health_reason,
                 "enabled": x.enabled, "open": counts.get(x.id, 0)} for x in s.scalars(q)]


@server.tool()
def source_memory(source_key: str) -> dict[str, Any]:
    """Everything learned about a source: recipe, the agent's notes, recent runs, and the cross-site playbook."""
    with session_scope() as s:
        src = s.scalar(select(Source).where(Source.key == source_key))
        if src is None:
            return {"error": "no such source"}
        runs = s.scalars(select(SourceRun).where(SourceRun.source_id == src.id).order_by(SourceRun.id.desc()).limit(5)).all()
        return {
            "key": src.key, "company": src.company.name if src.company else None, "config": src.config,
            "recipe": src.recipe, "notes": src.memory_notes, "health": src.health, "reason": src.health_reason,
            "runs": [{"at": r.started_at.isoformat(), "status": r.status, "seen": r.items_seen, "error": r.error} for r in runs],
            "playbook": [f"[{p.topic}] {p.content}" for p in s.scalars(select(Playbook).order_by(Playbook.id.desc()).limit(30))],
        }


@server.tool()
def fetch_page(url: str, render: bool = False, offset: int = 0, source_key: str = "") -> dict[str, Any]:
    """Fetch a page through the paid scraping proxy; returns cleaned HTML, detected ATS, JSON-LD count, API hints."""
    from jobradar.careers.learn import _Session
    from jobradar.fetch.router import default_router

    sid = _source_id(source_key) if source_key else _any_source()
    return _Session(sid, default_router(), 50).fetch_page(url, render, offset)


@server.tool()
def test_recipe(source_key: str, recipe: dict[str, Any]) -> dict[str, Any]:
    """Run a recipe with the real executor and return what it finds (doesn't save)."""
    from jobradar.careers.learn import _Session
    from jobradar.fetch.router import default_router

    return _Session(_source_id(source_key), default_router(), 50).test_recipe(recipe)


@server.tool()
def save_recipe(source_key: str, recipe: dict[str, Any], notes: str, careers_url: str = "") -> dict[str, Any]:
    """Validate and save a recipe + memory notes for a source (it's re-tested before saving)."""
    from jobradar.careers.learn import _Session
    from jobradar.fetch.router import default_router

    return _Session(_source_id(source_key), default_router(), 50).save_recipe(recipe, notes, careers_url or None)


def _any_source() -> int:
    with session_scope() as s:
        sid = s.scalar(select(Source.id).order_by(Source.id))
    if sid is None:
        raise ValueError("no sources yet — run `jobradar init`")
    return sid


def main() -> None:
    server.run("stdio")
