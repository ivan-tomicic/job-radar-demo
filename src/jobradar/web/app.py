"""Local dashboard (FastAPI + Jinja2 + HTMX). Binds to 127.0.0.1 by default; it has no login, so expose it only on a
private network such as your tailnet (see deploy/windows/install-web-task.ps1), never to the internet."""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import timedelta
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select

from jobradar.db.models import (
    AgentRun,
    Company,
    Evaluation,
    JobCluster,
    LLMTask,
    Posting,
    Source,
    SourceRun,
    TriageResult,
)
from jobradar.db.session import session_scope
from jobradar.pipeline.notify import job_card
from jobradar.settings import config, env, load_profile
from jobradar.util import utcnow

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).resolve().parents[1] / "templates" / "web"))
STATUSES = ["new", "seen", "interested", "applied", "interview", "offer", "rejected", "hidden"]
log = logging.getLogger(__name__)


def _bg(fn, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True).start()


def create_app() -> FastAPI:
    app = FastAPI(title="Job Radar", docs_url=None, redoc_url=None)
    writing: dict[int, str] = {}  # job id → "writing" | "failed: …" for letters started from the dashboard

    def page(request: Request, name: str, **ctx):
        return TEMPLATES.TemplateResponse(request, name, {"nav": name.split(".")[0], "profile": load_profile(), **ctx})

    @app.get("/")
    def root():
        return RedirectResponse("/jobs")

    # ------------------------------------------------------------ jobs
    @app.get("/jobs", response_class=HTMLResponse)
    def jobs(request: Request, q: str = "", min: float = 0.0, status: str = "active", verdict: str = "",
             mode: str = "", baseline: str = "yes", unrated: str = "", sort: str = "score"):
        with session_scope() as s:
            qry = select(JobCluster).where(JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))
            if unrated:
                qry = qry.where(JobCluster.overall_score.is_(None))
            elif min:
                qry = qry.where(JobCluster.overall_score >= min)
            if status == "active":
                qry = qry.where(JobCluster.user_status.notin_(("hidden", "rejected")))
            elif status:
                qry = qry.where(JobCluster.user_status == status)
            if verdict:
                qry = qry.where(JobCluster.verdict == verdict)
            if mode:
                qry = qry.where(JobCluster.mode == mode)
            if baseline == "no":
                qry = qry.where(JobCluster.is_baseline.is_(False))
            if q:
                like = f"%{q.lower()}%"
                qry = qry.where(or_(func.lower(JobCluster.title).like(like), JobCluster.company_norm.like(like)))
            order = {"score": (JobCluster.overall_score.desc().nulls_last(), JobCluster.triage_score.desc().nulls_last()),
                     "new": (JobCluster.first_seen_at.desc(),)}.get(sort, (JobCluster.overall_score.desc(),))
            clusters = s.scalars(qry.order_by(*order).limit(200)).all()
            cards = [{**job_card(s, c), "user_status": c.user_status, "triage": c.triage_score,
                      "baseline": c.is_baseline, "evergreen": c.is_evergreen, "first_seen": c.first_seen_at} for c in clusters]
            counts = {"open": s.scalar(select(func.count()).select_from(JobCluster).where(
                JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))),
                "rated": s.scalar(select(func.count()).select_from(JobCluster).where(JobCluster.overall_score.is_not(None))),
                "queue": s.scalar(select(func.count()).select_from(LLMTask).where(LLMTask.status == "pending"))}
        return page(request, "jobs.html", cards=cards, f={"q": q, "min": min, "status": status, "verdict": verdict,
                    "mode": mode, "baseline": baseline, "unrated": unrated, "sort": sort}, statuses=STATUSES, counts=counts)

    @app.get("/jobs/{cid}", response_class=HTMLResponse)
    def job(request: Request, cid: int):
        with session_scope() as s:
            c = s.get(JobCluster, cid)
            if c is None:
                return HTMLResponse("not found", 404)
            card = job_card(s, c)
            postings = s.scalars(select(Posting).where(Posting.cluster_id == cid).order_by(Posting.first_seen_at)).all()
            plist = [{"source": s.get(Source, p.source_id).name, "url": p.url, "status": p.status, "first": p.first_seen_at,
                      "last": p.last_seen_at, "closed": p.closed_at, "reopen": p.reopen_count, "apply": p.apply_url}
                     for p in postings]
            best = s.get(Posting, c.best_posting_id) if c.best_posting_id else None
            tri = s.scalar(select(TriageResult).where(TriageResult.cluster_id == cid).order_by(TriageResult.id.desc()))
            ev = s.scalar(select(Evaluation).where(Evaluation.cluster_id == cid).order_by(Evaluation.id.desc()))
            data = {"card": card, "c": {"id": c.id, "user_status": c.user_status, "user_notes": c.user_notes or "",
                                         "baseline": c.is_baseline, "evergreen": c.is_evergreen, "triage": c.triage_score},
                    "postings": plist, "description": best.description if best else "",
                    "triage": {"score": tri.score, "reason": tri.reason, "x": tri.extracted} if tri else None,
                    "extracted": ev.extracted if ev else (tri.extracted if tri else {})}
            from jobradar.cover_letters import letter_card

            data["letter"] = letter_card(s, card)
            data["letter_queued"] = s.scalar(select(LLMTask.id).where(
                LLMTask.kind == "cover_letter", LLMTask.ref_id == cid, LLMTask.status.in_(("pending", "running")))) is not None
        return page(request, "job.html", statuses=STATUSES, letter_status=writing.get(cid),
                    letter_min=config().cover_letters.min_score, **data)

    # ------------------------------------------------------------ cover letters
    def _letter(cid: int) -> dict | None:
        from jobradar.cover_letters import letter_card

        with session_scope() as s:
            c = s.get(JobCluster, cid)
            return letter_card(s, job_card(s, c)) if c is not None else None

    @app.get("/jobs/{cid}/letter.pdf")
    def letter_pdf(cid: int):
        from jobradar.cover_letters import render_pdf

        if (card := _letter(cid)) is None:
            return PlainTextResponse("no cover letter for this job", 404)
        pdf = render_pdf(card["letter_text"], author=load_profile().signature)
        return Response(pdf, media_type="application/pdf",
                        headers={"Content-Disposition": f'inline; filename="{card["pdf_name"]}"'})

    @app.get("/jobs/{cid}/letter.txt")
    def letter_txt(cid: int):
        from jobradar.cover_letters import email_txt

        if (card := _letter(cid)) is None:
            return PlainTextResponse("no cover letter for this job", 404)
        return PlainTextResponse(email_txt(card), headers={"Content-Disposition": f'inline; filename="{card["txt_name"]}"'})

    @app.post("/jobs/{cid}/letter", response_class=HTMLResponse)
    def letter_write(cid: int):
        from jobradar.cover_letters import write_letter

        if writing.get(cid) == "writing":
            return HTMLResponse('<span class="muted">already writing…</span>')

        def run() -> None:
            writing[cid] = "writing"
            try:
                write_letter(cid, origin="dashboard")
                writing.pop(cid, None)
            except Exception as e:  # noqa: BLE001 - shown on the job page
                log.exception("cover letter for job %s failed", cid)
                writing[cid] = f"failed: {type(e).__name__}: {e}"[:300]

        _bg(run)
        return HTMLResponse('<span class="muted">Writing and fact-checking; this takes a few minutes. Refresh the page '
                            'later.</span>')

    @app.post("/admin/restart", response_class=PlainTextResponse)
    def admin_restart(request: Request):
        """For deploy/windows/restart-web.ps1: exits, and the service's loop starts the dashboard again with the
        current code. Only from this machine: a normal (non-admin) PowerShell can't stop the service's process."""
        if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
            return PlainTextResponse("only from this machine", 403)
        threading.Timer(0.5, os._exit, args=(3,)).start()  # after the response is out
        return PlainTextResponse("restarting")

    @app.post("/jobs/{cid}/letter/edit", response_class=HTMLResponse)
    def letter_edit(cid: int, subject: str = Form(""), email_text: str = Form(""), letter_text: str = Form("")):
        from jobradar.cover_letters import latest_letter

        def clean(text: str) -> str:
            return text.replace("\r\n", "\n").strip()

        with session_scope() as s:
            cl = latest_letter(s, cid)
            if cl is None:
                return HTMLResponse('<span style="color:var(--bad)">no cover letter to edit</span>', 404)
            cl.email_subject = subject.strip()[:300] or cl.email_subject
            cl.email_text = clean(email_text) or cl.email_text
            cl.letter_text = clean(letter_text) or cl.letter_text
            cl.edited_at = utcnow()
        return HTMLResponse('<span class="muted">saved: the PDF and the text download now use your version</span>')

    @app.post("/jobs/{cid}/status", response_class=HTMLResponse)
    def set_status(request: Request, cid: int, status: str = Form(...)):
        with session_scope() as s:
            c = s.get(JobCluster, cid)
            if c is not None and status in STATUSES:
                c.user_status, c.user_status_at = status, utcnow()
        return TEMPLATES.TemplateResponse(request, "_status.html", {"cid": cid, "current": status, "statuses": STATUSES})

    @app.post("/jobs/{cid}/notes", response_class=HTMLResponse)
    def set_notes(cid: int, notes: str = Form("")):
        with session_scope() as s:
            c = s.get(JobCluster, cid)
            if c is not None:
                c.user_notes = notes[:5000]
        return HTMLResponse('<span class="muted">saved</span>')

    # ------------------------------------------------------------ sources & companies
    @app.get("/sources", response_class=HTMLResponse)
    def sources(request: Request):
        with session_scope() as s:
            counts = dict(s.execute(select(Posting.source_id, func.count()).where(Posting.status == "open")
                                    .group_by(Posting.source_id)).all())
            rows = []
            for src in s.scalars(select(Source).order_by(Source.kind, Source.priority.desc(), Source.key)):
                last = s.scalar(select(SourceRun).where(SourceRun.source_id == src.id).order_by(SourceRun.id.desc()))
                rows.append({"id": src.id, "key": src.key, "name": src.name, "kind": src.kind, "adapter": src.adapter,
                             "mode": src.mode, "enabled": src.enabled, "health": src.health, "reason": src.health_reason,
                             "open": counts.get(src.id, 0), "last_ok": src.last_ok_at, "next": src.next_run_at,
                             "recipe": json.dumps(src.recipe, indent=1, ensure_ascii=False) if src.recipe else None,
                             "notes": src.memory_notes, "last": last})
        return page(request, "sources.html", rows=rows)

    @app.post("/sources/{sid}/run", response_class=HTMLResponse)
    def run_now(sid: int):
        from jobradar.pipeline.ingest import run_source

        _bg(run_source, sid)
        return HTMLResponse('<span class="muted">running… refresh in a minute</span>')

    @app.post("/sources/{sid}/learn", response_class=HTMLResponse)
    def relearn(sid: int):
        from jobradar.pipeline.ingest import enqueue

        with session_scope() as s:
            src = s.get(Source, sid)
            if src is not None and src.kind in ("careers", "ats"):
                src.health = "needs_learning" if not src.recipe else "degraded"
                enqueue(s, "learn", sid, priority=80)
        return HTMLResponse('<span class="muted">queued for the recipe agent</span>')

    @app.post("/sources/{sid}/toggle", response_class=HTMLResponse)
    def toggle(sid: int):
        with session_scope() as s:
            src = s.get(Source, sid)
            src.enabled = not src.enabled
            on = src.enabled
        return HTMLResponse("on" if on else "off")

    @app.get("/companies", response_class=HTMLResponse)
    def companies(request: Request, status: str = ""):
        with session_scope() as s:
            q = select(Company).order_by(Company.status, Company.name)
            if status:
                q = q.where(Company.status == status)
            open_by_company = dict(s.execute(select(JobCluster.company_id, func.count()).where(
                JobCluster.status == "open", JobCluster.prefilter_pass.is_(True)).group_by(JobCluster.company_id)).all())
            rows = []
            for c in s.scalars(q.limit(600)):
                srcs = s.scalars(select(Source).where(Source.company_id == c.id)).all()
                rows.append({"name": c.name, "status": c.status, "website": c.website, "careers": c.careers_url,
                             "via": ", ".join(f"{x.adapter} ({x.health})" for x in srcs),
                             "channels": sorted({ch.channel for ch in c.channels}), "open": open_by_company.get(c.id, 0)})
        return page(request, "companies.html", rows=rows, status=status)

    # ------------------------------------------------------------ market & usage
    @app.get("/market", response_class=HTMLResponse)
    def market(request: Request):
        from jobradar.market import latest, series

        data = {
            "open": [(d.isoformat(), v) for d, v in series("open_it_jobs", days=120)],
            "new": [(d.isoformat(), v) for d, v in series("new_it_jobs", days=120)],
            "tech": latest("by_tech")[:15], "companies": latest("top_companies")[:12], "cities": latest("by_city")[:10],
            "seniority": latest("by_seniority"),
        }
        return page(request, "market.html", data=data, data_json=json.dumps(data, default=str))

    @app.get("/usage", response_class=HTMLResponse)
    def usage(request: Request):
        from jobradar.agent.runner import last_rate_limit
        from jobradar.fetch.ledger import Ledger

        since = utcnow() - timedelta(days=30)
        with session_scope() as s:
            agent = s.execute(select(AgentRun.kind, AgentRun.model, func.count(), func.coalesce(func.sum(AgentRun.cost_usd), 0),
                                     func.coalesce(func.sum(AgentRun.items), 0))
                              .where(AgentRun.started_at >= since).group_by(AgentRun.kind, AgentRun.model)).all()
            queue = s.execute(select(LLMTask.kind, LLMTask.status, func.count()).group_by(LLMTask.kind, LLMTask.status)).all()
        from jobradar.fetch.accounts import accounts

        return page(request, "usage.html", providers=Ledger(config()).summary(), agent=agent, queue=queue, accounts=accounts(),
                    rate=last_rate_limit(), zone=env().brightdata_zone, claude_auth="API key" if env().anthropic_api_key else "Claude Code login")

    return app
