"""Local dashboard (FastAPI + Jinja2 + HTMX). Binds to 127.0.0.1 by default; it has no login, so expose it only on a
private network such as your tailnet (see deploy/windows/install-web-task.ps1), never to the internet."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import zlib
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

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
from jobradar.pipeline.notify import get_state, job_card
from jobradar.settings import config, env, load_profile
from jobradar.util import parse_dt, utcnow

WEB = Path(__file__).resolve().parent
STATIC = WEB / "static"
TEMPLATES = Jinja2Templates(directory=str(WEB.parent / "templates" / "web"))
STATUSES = ["new", "seen", "interested", "applied", "interview", "offer", "rejected", "hidden"]
# Bundles in the jobs list's status filter: key -> (label, statuses). Keys never clash with a status name, so
# ?status= takes a bundle key or a comma list of statuses.
STATUS_PRESETS = {
    "active": ("Not hidden or rejected", ("new", "seen", "interested", "applied", "interview", "offer")),
    "todo": ("Can still apply", ("new", "seen", "interested")),
    "undecided": ("Not decided yet", ("new", "seen")),
    "shortlist": ("Interested or further", ("interested", "applied", "interview", "offer")),
    "progress": ("Applied or further", ("applied", "interview", "offer")),
    "closed": ("Rejected or hidden", ("rejected", "hidden")),
    "all": ("All statuses", tuple(STATUSES)),
}
DEFAULT_STATUS = "todo"
ATTENTION = ("degraded", "broken", "needs_learning")  # source health that wants a look (badge in the sidebar)
HEALTH_GROUP = {"ok": "ok", "degraded": "attention", "broken": "attention", "needs_learning": "attention",
                "learning": "attention", "no_jobs_page": "nojobs", "disabled": "off", "superseded": "off", "new": "new"}
log = logging.getLogger(__name__)


def _status_choice(raw: str) -> tuple[str, list[str]]:
    """The jobs list's ?status= (a bundle key or a comma list of statuses) -> (canonical value, statuses).
    A list that equals a bundle becomes its key; an empty value (old "All statuses" links) means all."""
    if raw in STATUS_PRESETS:
        return raw, list(STATUS_PRESETS[raw][1])
    if not raw.strip():
        return "all", list(STATUSES)
    picked = [st for st in STATUSES if st in raw.split(",")]
    if not picked:
        return DEFAULT_STATUS, list(STATUS_PRESETS[DEFAULT_STATUS][1])
    for key, (_, sts) in STATUS_PRESETS.items():
        if set(sts) == set(picked):
            return key, picked
    return ",".join(picked), picked


def _status_label(key: str, picked: list[str]) -> str:
    """What the status filter's button says (app.js says the same after a change)."""
    if key in STATUS_PRESETS:
        return STATUS_PRESETS[key][0]
    return " or ".join(st.capitalize() for st in picked) if len(picked) <= 2 else f"{len(picked)} statuses"


# ------------------------------------------------------------------ template filters
def _hue(name: str | None) -> int:
    """A stable hue per company name, for its monogram."""
    return zlib.crc32((name or "").strip().lower().encode()) % 360


def _initials(name: str | None) -> str:
    words = [w for w in re.split(r"[\s\-_/&(),.]+", name or "") if w and w[0].isalnum()]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][0].upper()
    return (words[0][0] + words[1][0]).upper()


def _local(dt: datetime | None, fmt: str = "%d.%m.%Y %H:%M") -> str:
    """Naive UTC from the DB → the configured timezone."""
    if dt is None:
        return "–"
    return dt.replace(tzinfo=UTC).astimezone(ZoneInfo(config().schedule.timezone)).strftime(fmt)


def _ago(dt: datetime | None) -> str:
    """'today', 'yesterday', '3 days ago', then the date."""
    if dt is None:
        return "–"
    tz = ZoneInfo(config().schedule.timezone)
    day = dt.replace(tzinfo=UTC).astimezone(tz).date()
    days = (datetime.now(tz).date() - day).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 14:
        return f"{days} days ago"
    return day.strftime("%d.%m.%Y")


TEMPLATES.env.filters.update(hue=_hue, initials=_initials, local=_local, ago=_ago)


def _asset_version() -> str:
    """Cache-buster for /static: changes whenever a static file does (checked per page, like Jinja's template
    reloading, so a CSS edit reaches the running dashboard without a restart)."""
    h = hashlib.sha1()
    for f in sorted(STATIC.glob("*")):
        st = f.stat()
        h.update(f"{f.name}:{st.st_mtime_ns}:{st.st_size};".encode())
    return h.hexdigest()[:10]


def _health_group(health: str, enabled: bool) -> str:
    """Which tile on /sources a source counts under. A switched-off source counts as off unless its health says why
    (no jobs page, superseded)."""
    group = HEALTH_GROUP.get(health, "new")
    return "off" if not enabled and group in ("ok", "attention", "new") else group


def _triage_note(notes: str | None) -> str | None:
    """What Claude's triage of a list-imported company said ("keep: …" / "drop: …"), or that its website is dead."""
    if not notes or not notes.startswith("{"):
        return None
    try:
        data = json.loads(notes)
    except ValueError:
        return None
    return f"dead: {data['dead']}" if data.get("dead") else data.get("triage")


COMPANY_STATUSES = ("active", "candidate", "harvested", "ignored")
COMPANIES_PER_PAGE = 100


def _page_window(page: int, pages: int, around: int = 2) -> list[int | None]:
    """Page numbers to link: the first, the last and a few around the current one; None marks a gap (…)."""
    keep = sorted({1, pages, *range(max(1, page - around), min(pages, page + around) + 1)})
    out: list[int | None] = []
    for n in keep:
        if out and n - out[-1] > 1:
            out.append(None)
        out.append(n)
    return out


def _note(text: str, kind: str = "") -> HTMLResponse:
    """The short reply HTMX swaps in after an action."""
    icon = {"ok": "check", "err": "alert", "busy": "loader"}.get(kind, "clock")
    spin = " spin" if kind == "busy" else ""
    return HTMLResponse(f'<span class="note {kind}"><svg class="icon{spin}" aria-hidden="true"><use href="#i-{icon}"/></svg>'
                        f"{text}</span>")


def _bg(fn, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True).start()


def create_app() -> FastAPI:
    app = FastAPI(title="Job Radar", docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    writing: dict[int, str] = {}  # job id → "writing" | "failed: …" for letters started from the dashboard

    def nav_counts() -> dict[str, int]:
        with session_scope() as s:
            review = s.scalar(select(func.count()).select_from(JobCluster).where(
                JobCluster.status == "open", JobCluster.prefilter_pass.is_(True), JobCluster.overall_score >= 8,
                JobCluster.user_status == "new"))
            attention = s.scalar(select(func.count()).select_from(Source).where(
                Source.enabled.is_(True), Source.health.in_(ATTENTION)))
        return {"review": review or 0, "attention": attention or 0}

    def page(request: Request, name: str, **ctx):
        return TEMPLATES.TemplateResponse(request, name, {"nav": name.split(".")[0], "profile": load_profile(),
                                                          "asset_v": _asset_version(), "nav_counts": nav_counts(), **ctx})

    @app.get("/")
    def root():
        return RedirectResponse("/jobs")

    # ------------------------------------------------------------ jobs
    @app.get("/jobs", response_class=HTMLResponse)
    def jobs(request: Request, q: str = "", min: float = 0.0, status: str = DEFAULT_STATUS, verdict: str = "",
             mode: str = "", baseline: str = "yes", unrated: str = "", sort: str = "score"):
        with session_scope() as s:
            qry = select(JobCluster).where(JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))
            if unrated:
                qry = qry.where(JobCluster.overall_score.is_(None))
            elif min:
                qry = qry.where(JobCluster.overall_score >= min)
            if verdict:
                qry = qry.where(JobCluster.verdict == verdict)
            if mode:
                qry = qry.where(JobCluster.mode == mode)
            if baseline == "no":
                qry = qry.where(JobCluster.is_baseline.is_(False))
            if q:
                like = f"%{q.lower()}%"
                qry = qry.where(or_(func.lower(JobCluster.title).like(like), JobCluster.company_norm.like(like)))
            # how many jobs each status holds under the other filters (shown in the status menu)
            sub = qry.subquery()
            status_counts = dict(s.execute(select(sub.c.user_status, func.count()).group_by(sub.c.user_status)).all())
            status, picked = _status_choice(status)
            if len(picked) < len(STATUSES):
                qry = qry.where(JobCluster.user_status.in_(picked))
            order = {"score": (JobCluster.overall_score.desc().nulls_last(), JobCluster.triage_score.desc().nulls_last()),
                     "new": (JobCluster.first_seen_at.desc(),)}.get(sort, (JobCluster.overall_score.desc(),))
            total = s.scalar(select(func.count()).select_from(qry.subquery()))
            clusters = s.scalars(qry.order_by(*order).limit(200)).all()
            cards = [{**job_card(s, c), "user_status": c.user_status, "triage": c.triage_score,
                      "baseline": c.is_baseline, "evergreen": c.is_evergreen, "first_seen": c.first_seen_at} for c in clusters]
            counts = {"open": s.scalar(select(func.count()).select_from(JobCluster).where(
                JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))),
                "rated": s.scalar(select(func.count()).select_from(JobCluster).where(JobCluster.overall_score.is_not(None))),
                "queue": s.scalar(select(func.count()).select_from(LLMTask).where(LLMTask.status == "pending")),
                "strong": s.scalar(select(func.count()).select_from(JobCluster).where(
                    JobCluster.status == "open", JobCluster.prefilter_pass.is_(True), JobCluster.overall_score >= 8,
                    JobCluster.user_status.in_(STATUS_PRESETS[DEFAULT_STATUS][1])))}  # what the tile's link shows
        f = {"q": q, "min": min, "status": status, "picked": picked, "status_label": _status_label(status, picked),
             "verdict": verdict, "mode": mode, "baseline": baseline, "unrated": unrated, "sort": sort}
        filtered = bool(q or min or status != DEFAULT_STATUS or verdict or mode or baseline == "no" or unrated)
        return page(request, "jobs.html", cards=cards, f=f, filtered=filtered, total=total, statuses=STATUSES,
                    presets=STATUS_PRESETS, default_status=DEFAULT_STATUS, status_counts=status_counts, counts=counts,
                    preset_counts={k: sum(status_counts.get(st, 0) for st in sts) for k, (_, sts) in STATUS_PRESETS.items()})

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
            return _note("Already writing…", "busy")

        def run() -> None:
            writing[cid] = "writing"
            try:
                write_letter(cid, origin="dashboard")
                writing.pop(cid, None)
            except Exception as e:  # noqa: BLE001 - shown on the job page
                log.exception("cover letter for job %s failed", cid)
                writing[cid] = f"failed: {type(e).__name__}: {e}"[:300]

        _bg(run)
        return _note("Writing and fact-checking; this takes a few minutes. Refresh the page later.", "busy")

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
                r = _note("No cover letter to edit", "err")
                r.status_code = 404
                return r
            cl.email_subject = subject.strip()[:300] or cl.email_subject
            cl.email_text = clean(email_text) or cl.email_text
            cl.letter_text = clean(letter_text) or cl.letter_text
            cl.edited_at = utcnow()
        return _note("Saved: the PDF and the text download now use your version", "ok")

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
        return _note("Saved", "ok")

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
                             "group": _health_group(src.health, src.enabled),
                             "open": counts.get(src.id, 0), "last_ok": src.last_ok_at, "next": src.next_run_at,
                             "recipe": json.dumps(src.recipe, indent=1, ensure_ascii=False) if src.recipe else None,
                             "notes": src.memory_notes, "last": last})
        return page(request, "sources.html", rows=rows, groups=Counter(r["group"] for r in rows),
                    kinds=Counter(r["kind"] for r in rows))

    @app.post("/sources/{sid}/run", response_class=HTMLResponse)
    def run_now(sid: int):
        from jobradar.pipeline.ingest import run_source

        _bg(run_source, sid)
        return _note("Running… refresh in a minute", "busy")

    @app.post("/sources/{sid}/learn", response_class=HTMLResponse)
    def relearn(sid: int):
        from jobradar.pipeline.ingest import enqueue

        with session_scope() as s:
            src = s.get(Source, sid)
            if src is not None and src.kind in ("careers", "ats"):
                src.health = "needs_learning" if not src.recipe else "degraded"
                enqueue(s, "learn", sid, priority=80)
        return _note("Queued for the recipe agent")

    @app.post("/sources/{sid}/toggle", response_class=HTMLResponse)
    def toggle(request: Request, sid: int):
        with session_scope() as s:
            src = s.get(Source, sid)
            src.enabled = not src.enabled
            on = src.enabled
        return TEMPLATES.TemplateResponse(request, "_toggle.html", {"sid": sid, "on": on})

    @app.get("/companies", response_class=HTMLResponse)
    def companies(request: Request, q: str = "", status: str = "", page_no: int = Query(1, alias="page")):
        """Companies, searched, filtered and paged on the server (thousands of them since the list imports).
        Search covers the name, website, city, Claude's triage note and which list it came from."""
        status = status if status in COMPANY_STATUSES else ""
        needle = q.strip().casefold()
        with session_scope() as s:
            open_by_company = dict(s.execute(select(JobCluster.company_id, func.count()).where(
                JobCluster.status == "open", JobCluster.prefilter_pass.is_(True)).group_by(JobCluster.company_id)).all())
            matched = []  # light columns for every company; the page's rows get the rest below
            for r in s.execute(select(Company.id, Company.name, Company.status, Company.website, Company.city,
                                      Company.notes, Company.discovered_via)):
                triage, found = _triage_note(r.notes), (r.discovered_via or "").removeprefix("list:")
                if needle and needle not in " ".join(filter(None, (r.name, r.website, r.city, triage, found))).casefold():
                    continue
                matched.append((r, triage, found))
            statuses = Counter(r.status for r, _, _ in matched)
            shown = sorted((m for m in matched if not status or m[0].status == status),
                           key=lambda m: (-open_by_company.get(m[0].id, 0), m[0].name.lower()))
            pages = max(1, -(-len(shown) // COMPANIES_PER_PAGE))
            page_no = min(max(page_no, 1), pages)
            start = (page_no - 1) * COMPANIES_PER_PAGE
            chunk = shown[start:start + COMPANIES_PER_PAGE]
            ids = [r.id for r, _, _ in chunk]
            full = {c.id: c for c in s.scalars(select(Company).where(Company.id.in_(ids))
                                                 .options(selectinload(Company.channels)))}
            srcs_by_company: dict[int, list[Source]] = defaultdict(list)
            for src in s.scalars(select(Source).where(Source.company_id.in_(ids))):
                srcs_by_company[src.company_id].append(src)
            rows = []
            for r, triage, found in chunk:
                c = full[r.id]
                rows.append({"name": c.name, "status": c.status, "website": c.website, "careers": c.careers_url,
                             "via": [{"adapter": x.adapter, "health": x.health} for x in srcs_by_company.get(c.id, [])],
                             "channels": sorted({ch.channel for ch in c.channels}), "open": open_by_company.get(c.id, 0),
                             "triage": triage, "found": found})
            reg = get_state(s, "register_import")
        every = config().discovery.register_every_days
        reg_at, reg_failed = parse_dt(reg.get("at")), parse_dt(reg.get("failed_at"))
        register = {"at": reg_at, "new": (reg.get("result") or {}).get("new_candidates"),
                    "next": reg_at + timedelta(days=every) if reg_at and every else None,
                    "error": reg.get("error") if reg_failed and (not reg_at or reg_failed > reg_at) else None}             if reg and env().sudreg_client_id else None

        def url(**change) -> str:
            params = {"q": q.strip(), "status": status, "page": page_no, **change}
            return "/companies" + (f"?{urlencode(p)}" if (p := {k: v for k, v in params.items()
                                                                if v and not (k == "page" and v == 1)}) else "")

        return page(request, "companies.html", rows=rows, q=q, status=status, statuses=statuses, matched=len(matched),
                    register=register,
                    total=len(shown), first=start + 1, page_no=page_no, pages=pages,
                    pager=[(n, url(page=n)) if n else (None, None) for n in _page_window(page_no, pages)],
                    prev_url=url(page=page_no - 1) if page_no > 1 else None,
                    next_url=url(page=page_no + 1) if page_no < pages else None,
                    status_urls={st: url(status=st, page=1) for st in ("", *COMPANY_STATUSES)})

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
        with session_scope() as s:  # snapshots keep normalised names ("globallogic"); show the company's own
            names = dict(s.execute(select(Company.norm_name, Company.name).where(
                Company.norm_name.in_([k for k, _ in data["companies"]]))).all())
        data["companies"] = [(names.get(k) or k.title(), v) for k, v in data["companies"]]
        opened, new = [v for _, v in data["open"]], [v for _, v in data["new"]]
        kpi = {"open": opened[-1] if opened else None,
               "open_delta": opened[-1] - opened[-8] if len(opened) >= 8 else None,
               "new7": sum(new[-7:]) if new else None,
               "new_delta": sum(new[-7:]) - sum(new[-14:-7]) if len(new) >= 14 else None,
               "tech": data["tech"][0] if data["tech"] else None,
               "company": data["companies"][0] if data["companies"] else None}
        return page(request, "market.html", data=data, kpi=kpi, data_json=json.dumps(data, default=str))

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

        order = ["pending", "running", "done", "failed"]
        qstatuses = sorted({st for _, st, _ in queue}, key=lambda x: (order.index(x) if x in order else 9, x))
        qmatrix: dict[str, dict[str, int]] = defaultdict(dict)
        for kind, st, n in queue:
            qmatrix[kind][st] = n
        return page(request, "usage.html", providers=Ledger(config()).summary(), agent=agent, queue=queue,
                    qstatuses=qstatuses, qmatrix=dict(sorted(qmatrix.items())), accounts=accounts(),
                    rate=last_rate_limit(), zone=env().brightdata_zone, claude_auth="API key" if env().anthropic_api_key else "Claude Code login")

    return app
