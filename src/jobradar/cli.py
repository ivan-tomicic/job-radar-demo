"""Command-line interface: `jobradar --help`."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

app = typer.Typer(help="Job Radar — personal job-post radar for the Croatian IT market.", no_args_is_help=True)
dev_app = typer.Typer(help="Developer utilities (fixtures, raw fetches, one-off backfills).", no_args_is_help=True)
profile_app = typer.Typer(help="Your candidate profile (CV + preferences).", no_args_is_help=True)
app.add_typer(dev_app, name="dev")
app.add_typer(profile_app, name="profile")
console = Console()


def utf8_stdio(*streams) -> None:
    """Make stdout/stderr UTF-8. On Windows, output redirected to a file (the scheduled task's data\\tick.log) uses
    the ANSI code page, which can't encode characters like č, ć, đ or →, so one log line could crash a run."""
    for stream in streams or (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


@app.callback()
def _main(verbose: bool = typer.Option(False, "--verbose", "-v", help="Debug logging")) -> None:
    _cd_project_root()
    if sys.platform == "win32":
        utf8_stdio()
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_path=False, rich_tracebacks=True)],
    )
    for noisy in ("httpx", "httpcore", "apscheduler", "claude_agent_sdk", "alembic", "fontTools"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _cd_project_root() -> None:
    """Run from the repo root (where .env, profile.yaml and data/ live), whatever directory we were started in."""
    import os

    here = Path.cwd().resolve()
    for d in (here, *here.parents):
        pp = d / "pyproject.toml"
        if pp.exists() and 'name = "jobradar"' in pp.read_text(encoding="utf-8", errors="ignore"):
            if d != here:
                os.chdir(d)
            return


# ------------------------------------------------------------------ setup


@app.command()
def init() -> None:
    """Create/upgrade the database and seed the built-in sources (and seed companies, if present)."""
    from jobradar.db.session import migrate
    from jobradar.sources.registry import sync_builtin_sources

    migrate()
    n = sync_builtin_sources()
    console.print(f"[green]Database ready.[/] Built-in sources synced: {n}")
    try:
        from jobradar.discovery.seed import load_seed_companies

        added = load_seed_companies()
        console.print(f"Seed companies loaded: {added}")
    except ImportError:
        pass


@app.command()
def doctor(
    email: bool = typer.Option(False, help="Also send a test email"),
    claude: bool = typer.Option(True, help="Make a 1-turn Haiku call to verify Claude access"),
    live: bool = typer.Option(True, help="Make one BrightData test request"),
) -> None:
    """Check configuration, providers, Claude access and (optionally) email."""
    from jobradar.doctor import run_doctor

    ok = run_doctor(console, send_email=email, check_claude=claude, live_fetch=live)
    raise typer.Exit(0 if ok else 1)


# ------------------------------------------------------------------ running


def _source_ids(keys: list[str] | None) -> list[int]:
    from sqlalchemy import select

    from jobradar.db.models import Source
    from jobradar.db.session import session_scope
    from jobradar.pipeline.ingest import due_sources

    if not keys:
        return due_sources()
    with session_scope() as s:
        ids = []
        for k in keys:
            sid = s.scalar(select(Source.id).where((Source.key == k) | (Source.key.like(f"{k}%"))))
            if sid is None:
                raise typer.BadParameter(f"no source matches {k!r} (see `jobradar sources`)")
            ids.append(sid)
        return ids


@app.command()
def run(
    source: list[str] = typer.Option(None, "--source", "-s", help="Source key(s) or prefix; default: all due sources"),
    dry_run: bool = typer.Option(False, help="Fetch and parse only; store nothing"),
    max_details: int = typer.Option(None, help="Cap detail-page fetches per source this run"),
    claude: bool = typer.Option(True, help="Drain the Claude queue afterwards"),
    notify: bool = typer.Option(True, help="Send instant alerts afterwards"),
) -> None:
    """Scrape sources now (all due ones, or the given ones), then triage/rate and alert."""
    from jobradar.pipeline.ingest import run_source

    for sid in _source_ids(source):
        st = run_source(sid, max_details=max_details, dry_run=dry_run)
        color = "green" if st.status == "ok" else "red"
        console.print(f"[{color}]{st.source_key}[/] {st.status}: seen {st.seen}, new {st.new}, reopened {st.reopened}, "
                      f"closed {st.closed}, details {st.details}, requests {st.requests}, queued for triage {st.queued_triage}"
                      + (f" — {st.error}" if st.error else ""))
        for note in st.notes[:5]:
            console.print(f"   · {note[:160]}")
    if dry_run:
        return
    if claude:
        from jobradar.cover_letters import process_queue
        from jobradar.pipeline.llm_queue import drain

        console.print(f"Claude: {drain()}")
        console.print(f"Cover letters: {process_queue()}")
    if notify:
        from jobradar.pipeline.notify import send_baseline_digest, send_instant_alerts

        console.print(f"Instant alerts: {send_instant_alerts()} · baseline digest: {send_baseline_digest()}")


@app.command()
def tick(no_claude: bool = typer.Option(False), no_notify: bool = typer.Option(False)) -> None:
    """One scheduler tick (for cron/launchd): due sources → Claude → alerts → housekeeping."""
    from jobradar.scheduler import tick as do_tick

    console.print(do_tick(use_claude=not no_claude, notify=not no_notify))


@app.command("claude")
def claude_cmd(
    triage_batches: int = typer.Option(20, help="Max Haiku triage batches"),
    rating_batches: int = typer.Option(10, help="Max Opus rating batches"),
) -> None:
    """Process the Claude queue (Haiku triage, then Opus rating of the shortlist)."""
    from jobradar.pipeline.llm_queue import drain, pending_count

    console.print(drain(max_triage_batches=triage_batches, max_rating_batches=rating_batches))
    console.print(f"pending: triage {pending_count('triage')}, re-triage {pending_count('retriage')}, "
                  f"rating {pending_count('rating')}")


@app.command()
def rescore() -> None:
    """Apply the current rules to the jobs already stored: the title prefilter (jobs it now admits are queued for
    triage) and the overall score (your current weights in profile.yaml, and the verdict caps). No Claude calls."""
    from jobradar.pipeline.ingest import recheck_prefilter
    from jobradar.pipeline.llm_queue import rescore as do_rescore

    console.print(f"prefilter: {recheck_prefilter()} more jobs queued for triage")
    out = do_rescore()
    console.print(f"scores: {out['rescored']} changed ({out['up']} up, {out['down']} down)")


@app.command()
def letters(
    job: list[int] = typer.Option(None, "--job", "-j", help="Write a new letter for this job id (repeatable)"),
    limit: int = typer.Option(10, help="Max letters for strong matches that don't have one yet"),
    out: Path = typer.Option(None, help="Also save each new letter here (PDF + email version as .txt)"),
    send: bool = typer.Option(True, help="Email letters whose job was already emailed (needs cover_letters.enabled)"),
) -> None:
    """Cover letters (Opus, fact-checked against your CV): for every strong match without one, or for given jobs."""
    from sqlalchemy import select

    from jobradar.cover_letters import email_txt, letter_card, process_queue, render_pdf, write_letter
    from jobradar.db.models import CoverLetter, JobCluster
    from jobradar.db.session import session_scope
    from jobradar.pipeline.notify import job_card, send_letter_emails
    from jobradar.settings import load_profile

    if job:
        done = []
        for cid in job:
            w = write_letter(cid, origin="cli")
            done.append((cid, len(w.issues)))
        result = {"written": done, "stopped": None}
    else:
        result = process_queue(max_letters=limit, force=True)
    t = Table("job", "title", "company", "score", "fact-check")
    with session_scope() as s:
        for cid, n_issues in result["written"]:
            jc = job_card(s, s.get(JobCluster, cid))
            cl = s.scalar(select(CoverLetter).where(CoverLetter.cluster_id == cid).order_by(CoverLetter.id.desc()))
            t.add_row(str(cid), jc["title"][:45], (jc["company"] or "")[:25], f"{jc['overall'] or 0:.1f}",
                      f"[green]ok[/] ({cl.checks} pass{'es' if cl.checks != 1 else ''})" if not n_issues
                      else f"[yellow]{n_issues} to check[/]")
            if out:
                card = letter_card(s, jc)
                out.mkdir(parents=True, exist_ok=True)
                (out / card["pdf_name"]).write_bytes(render_pdf(card["letter_text"], author=load_profile().signature))
                (out / card["txt_name"]).write_text(email_txt(card), encoding="utf-8")
    console.print(t)
    if result["stopped"]:
        console.print(f"[yellow]stopped: {result['stopped']}[/]")
    if out and result["written"]:
        console.print(f"saved to {out}")
    if send:
        console.print(f"cover-letter emails sent: {send_letter_emails()}")


@app.command()
def notify(kind: str = typer.Argument("instant", help="instant | digest | baseline | limits | test"),
           force: bool = typer.Option(False, help="Send even if empty / already sent")) -> None:
    """Send alerts now. `limits`: BrightData/Firecrawl limits reached within budgets.runout_alert_days."""
    from jobradar.pipeline import notify as n

    fn = {"instant": n.send_instant_alerts, "digest": lambda: n.send_daily_digest(force=force),
          "baseline": lambda: n.send_baseline_digest(force=force), "test": n.send_test_email,
          "limits": lambda: n.send_provider_alerts(force=force)}.get(kind)
    if fn is None:
        raise typer.BadParameter("kind must be instant | digest | baseline | limits | test")
    console.print(fn())


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8765),
    scheduler: bool = typer.Option(True, help="Run the background scheduler in this process"),
    open_browser: bool = typer.Option(False, "--open", help="Open the dashboard in your browser"),
) -> None:
    """Web dashboard + background scheduler."""
    import uvicorn

    if open_browser:
        import threading
        import webbrowser

        threading.Timer(1.5, lambda: webbrowser.open(f"http://{host}:{port}/jobs")).start()

    if scheduler:
        from jobradar.scheduler import start_background_scheduler

        start_background_scheduler()
        console.print("[green]scheduler started[/]")
    try:
        from jobradar.web.app import create_app
    except ImportError:
        console.print("[yellow]web UI not built yet; running scheduler only (Ctrl+C to stop)[/]")
        import time

        while True:
            time.sleep(3600)
    uvicorn.run(create_app(), host=host, port=port, log_level="warning")


# ------------------------------------------------------------------ companies & discovery


@app.command()
def discover(
    limit: int = typer.Option(30, help="Max companies to check this run"),
    seed_only: bool = typer.Option(False, help="Only companies from data/seed_companies.yaml"),
    monthly: bool = typer.Option(False, help="Full monthly discovery (promote harvested companies first)"),
    company: str = typer.Option(None, help="Check one company by name"),
    import_lists: bool = typer.Option(False, "--import-lists", help="Import companies from the built-in public lists "
                                      "(itjobscroatia, ICTbusiness top 100, WHOISWHOINIT top 1000) and discover them"),
    min_employees: int = typer.Option(15, help="WHOISWHOINIT list (2017 data): minimum employees to import"),
    workers: int = typer.Option(6, help="Companies checked in parallel"),
    import_joberty: bool = typer.Option(False, "--import-joberty", help="Import Joberty's IT company directory "
                                        "(search 'croatia', ~77 requests) as candidates for Claude's triage"),
    import_register: bool = typer.Option(False, "--import-register", help="Import active IT companies from the court "
                                         "register's open-data API (needs SUDREG_CLIENT_ID/SECRET) as candidates"),
    triage: int = typer.Option(0, help="Triage this many batches of ~30 candidates now (Haiku)"),
    backlog: bool = typer.Option(False, help="Show the candidate / lookup backlog"),
) -> None:
    """Find careers pages / ATS boards for tracked companies (cheap: ~2-3 requests per company)."""
    from jobradar.discovery.seed import discover_companies

    if import_joberty or import_register or triage or backlog:
        from jobradar.discovery import triage as tr

        if import_register:
            from jobradar.discovery.sudreg import collect_register, register_relevance
            from jobradar.fetch.router import default_router

            console.print(tr.import_candidates(collect_register(default_router()), relevance=register_relevance))

        if import_joberty:
            from jobradar.discovery.joberty import collect_joberty, joberty_relevance
            from jobradar.fetch.router import default_router

            console.print(tr.import_candidates(collect_joberty(default_router()), relevance=joberty_relevance))
        for _ in range(triage):
            r = tr.triage_batch()
            console.print(r)
            if not r.get("triaged"):
                break
        console.print(tr.backlog_counts())
        return

    if import_lists:
        from jobradar.discovery.finder import start_pending_with_starter_recipes
        from jobradar.discovery.lists import import_lists as do_import
        from jobradar.fetch.router import default_router

        console.print(f"Pending careers pages moved to starter recipes: {start_pending_with_starter_recipes()}")
        stats = do_import(default_router(), min_employees=min_employees)
        ids = stats.pop("to_discover")
        console.print(stats)
        results = discover_companies(company_ids=ids, limit=len(ids), workers=workers)
        from collections import Counter

        console.print(Counter(w.split(" (")[0] for _, w in results))
        return

    if monthly:
        from jobradar.discovery.monthly import run_monthly_discovery

        console.print(run_monthly_discovery(limit=limit))
        return
    if company:
        from sqlalchemy import select

        from jobradar.db.models import Company
        from jobradar.db.session import session_scope
        from jobradar.discovery.finder import apply_finder_result, find_careers
        from jobradar.fetch.router import default_router
        from jobradar.util import norm_company

        with session_scope() as s:
            c = s.scalar(select(Company).where(Company.norm_name == norm_company(company)))
            if c is None or not c.website:
                raise typer.BadParameter(f"unknown company or no website: {company}")
            cid, site = c.id, c.website
        res = find_careers(site, default_router())
        console.print(f"{company}: {apply_finder_result(cid, res)} · {res.careers_url} · ats={res.ats} · {res.note}")
        return
    t = Table("company", "result")
    for name, what in discover_companies(limit=limit, only_seed=seed_only, workers=workers):
        t.add_row(name, what)
    console.print(t)


@app.command()
def learn(
    source: str = typer.Option(None, "--source", "-s", help="Learn/repair one careers source (key)"),
    limit: int = typer.Option(1, help="Max agent sessions from the queue"),
    max_fetches: int = typer.Option(25, help="Fetch budget per session"),
) -> None:
    """Run the recipe agent (Opus 5.5) on careers pages that need a scraper."""
    from jobradar.careers.learn import learn_source, process_learning_queue

    if source:
        (sid,) = _source_ids([source])
        console.print(learn_source(sid, max_fetches=max_fetches))
    else:
        console.print(process_learning_queue(max_sessions=limit))


@app.command()
def companies(status: str = typer.Option(None), limit: int = typer.Option(60)) -> None:
    """Companies and how each one is tracked."""
    from sqlalchemy import select

    from jobradar.db.models import Company, Source
    from jobradar.db.session import session_scope

    t = Table("company", "status", "website", "tracked via", "health")
    with session_scope() as s:
        q = select(Company).order_by(Company.status, Company.name).limit(limit)
        if status:
            q = q.where(Company.status == status)
        for c in s.scalars(q):
            srcs = s.scalars(select(Source).where(Source.company_id == c.id)).all()
            t.add_row(c.name[:30], c.status, (c.website or "")[:35], ", ".join(x.adapter for x in srcs) or "-",
                      ", ".join(x.health for x in srcs) or "-")
    console.print(t)


@app.command()
def mcp() -> None:
    """Stdio MCP server for interactive Claude Code sessions (registered in .mcp.json)."""
    import logging as _l

    _l.getLogger().handlers.clear()  # stdout belongs to the MCP protocol
    from jobradar.mcp_server import main

    main()


# ------------------------------------------------------------------ inspection


@app.command()
def sources() -> None:
    """List sources with health and schedule."""
    from sqlalchemy import func, select

    from jobradar.db.models import Posting, Source
    from jobradar.db.session import session_scope

    t = Table("key", "adapter", "mode", "on", "health", "open", "last ok", "next run", "reason")
    with session_scope() as s:
        counts = dict(s.execute(select(Posting.source_id, func.count()).where(Posting.status == "open")
                                .group_by(Posting.source_id)).all())
        for src in s.scalars(select(Source).order_by(Source.priority.desc(), Source.key)):
            t.add_row(src.key, src.adapter, src.mode, "✓" if src.enabled else "·", src.health, str(counts.get(src.id, 0)),
                      f"{src.last_ok_at:%m-%d %H:%M}" if src.last_ok_at else "-",
                      f"{src.next_run_at:%m-%d %H:%M}" if src.next_run_at else "-", (src.health_reason or "")[:50])
    console.print(t)


@app.command()
def jobs(min_score: float = typer.Option(6.5), limit: int = typer.Option(25), include_baseline: bool = typer.Option(True)) -> None:
    """Top rated open jobs."""
    from sqlalchemy import select

    from jobradar.db.models import JobCluster
    from jobradar.db.session import session_scope
    from jobradar.pipeline.notify import job_card

    t = Table("score", "verdict", "title", "company", "where", "status", "id")
    with session_scope() as s:
        q = select(JobCluster).where(JobCluster.status == "open", JobCluster.overall_score >= min_score)
        if not include_baseline:
            q = q.where(JobCluster.is_baseline.is_(False))
        for c in s.scalars(q.order_by(JobCluster.overall_score.desc()).limit(limit)):
            card = job_card(s, c)
            t.add_row(f"{c.overall_score:.1f}", c.verdict or "", card["title"][:50], (card["company"] or "")[:25],
                      (card["location"] or "")[:20], c.user_status, str(c.id))
    console.print(t)


@app.command()
def status() -> None:
    """Overview: postings, jobs, queue, provider usage."""
    from sqlalchemy import func, select

    from jobradar.db.models import JobCluster, LLMTask, Posting
    from jobradar.db.session import session_scope

    with session_scope() as s:
        open_p = s.scalar(select(func.count()).select_from(Posting).where(Posting.status == "open"))
        jobs_open = s.scalar(select(func.count()).select_from(JobCluster).where(JobCluster.status == "open"))
        passed = s.scalar(select(func.count()).select_from(JobCluster).where(JobCluster.prefilter_pass.is_(True)))
        rated = s.scalar(select(func.count()).select_from(JobCluster).where(JobCluster.overall_score.is_not(None)))
        q = dict(s.execute(select(LLMTask.kind + ":" + LLMTask.status, func.count()).group_by(LLMTask.kind, LLMTask.status)).all())
    console.print(f"open postings {open_p} · open jobs {jobs_open} · IT-prefiltered {passed} · rated {rated}")
    console.print(f"queue {q}")
    usage()


@app.command()
def usage() -> None:
    """This month's provider usage against the caps."""
    from jobradar.fetch.ledger import Ledger
    from jobradar.settings import config

    from jobradar.fetch.accounts import accounts, describe

    t = Table("provider", "units", "cap", "calls", "list price $")
    for prov, row in sorted(Ledger(config()).summary().items()):
        t.add_row(prov, f"{row['units']:.0f}", f"{row['cap']:.0f}" if row["cap"] else "-", f"{row['calls']:.0f}", f"{row['cost_usd']:.3f}")
    console.print(t)
    console.print("[dim]List price ignores free tiers; the expected bill below accounts for them.[/]")
    for acc in accounts():
        lines = describe(acc)
        console.print(("[red]✗[/] " if acc.error else "• ") + lines[0])
        for line in lines[1:]:
            console.print(f"  {line}")
        for w in acc.warnings:
            console.print(f"  [yellow]! {w}[/]")


@app.command()
def backup(to: Path = typer.Option(None, "--to", help="Folder to write to (default: backup.dir in config.yaml).")) -> None:
    """Back up the database. Safe while the app runs; keeps the newest `backup.keep` backups in the folder."""
    from jobradar.backup import backup_db

    path = backup_db(to)
    console.print(f"[green]Backed up[/] → {path} ({path.stat().st_size / 1e6:.1f} MB)")


@app.command()
def restore(file: Path = typer.Argument(..., exists=True, dir_okay=False, help="A backup file (.db.gz or .db).")) -> None:
    """Replace the database with a backup. Stop `jobradar serve` first; the background job waits for it."""
    from jobradar.backup import restore_db
    from jobradar.scheduler import tick_lock

    from jobradar.backup import sqlite_path

    question = (f"Replace the current database with {file.name}? The current one is saved first."
                if sqlite_path().exists() else f"Create the database from {file.name}?")
    if not typer.confirm(question):
        raise typer.Abort()
    with tick_lock() as got:
        if not got:
            console.print("[red]The background job is running a tick right now. Try again in a few minutes.[/]")
            raise typer.Exit(1)
        saved = restore_db(file)
    console.print("[green]Restored.[/]" + (f" The previous database was saved as {saved}." if saved else ""))
    console.print("If the backup is from an older version of Job Radar, run `uv run jobradar init` to upgrade it.")


# ------------------------------------------------------------------ profile


@profile_app.command("import")
def profile_import(
    cv: Path = typer.Argument(..., exists=True, readable=True, help="Your CV (.tex, .md, .txt)"),
    out: Path = typer.Option(Path("profile.yaml"), help="Where to write the profile"),
    force: bool = typer.Option(False, help="Overwrite an existing profile"),
) -> None:
    """Let Claude turn your CV into profile.yaml (review and edit the preferences afterwards)."""
    from jobradar.agent.profile_import import import_profile

    if out.exists() and not force:
        raise typer.BadParameter(f"{out} exists — pass --force to overwrite")
    import_profile(cv, out)
    console.print(f"[green]wrote {out}[/] — review the preferences and dealbreakers, then run `jobradar doctor`.")


@profile_app.command("show")
def profile_show() -> None:
    from jobradar.settings import load_profile

    p = load_profile()
    console.print(p.summary_for_prompt())
    console.print(f"\nCV: {len(p.cv_markdown)} chars · weights {p.weights} · version {p.version}")


# ------------------------------------------------------------------ dev utilities


@dev_app.command("fetch")
def dev_fetch(
    url: str,
    out: Path = typer.Option(None, help="Write the body to this file"),
    provider: str = typer.Option(None, help="brightdata | firecrawl | direct (default: router decides)"),
    render: bool = typer.Option(False, help="Needs JS rendering (Firecrawl)"),
    method: str = typer.Option("GET"),
    body: str = typer.Option(None, help="Request body (JSON string for POST APIs)"),
    cache_minutes: float = typer.Option(0, help="Allow a cached copy this fresh"),
) -> None:
    """Fetch one URL through the router (counted in the ledger) — used to capture test fixtures."""
    from jobradar.fetch.router import default_router

    parsed_body = json.loads(body) if body and body.strip().startswith("{") else body
    res = default_router().get(url, purpose="dev", provider=provider, render=render, method=method,
                               body=parsed_body, cache_ttl_minutes=cache_minutes, priority=90)
    console.print(f"{res.provider} status={res.status} bytes={len(res.text)} cached={res.from_cache} {res.elapsed_ms}ms")
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(res.text, encoding="utf-8")
        console.print(f"saved → {out}")


def _duration(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    return f"{m // 60}h{m % 60:02d}m" if m >= 60 else f"{m}m{s:02d}s"


@dev_app.command("label-roles")
def dev_label_roles(
    batch: int = typer.Option(40, help="Jobs per Haiku call"),
    limit: int = typer.Option(None, help="Label at most this many jobs"),
) -> None:
    """Name the kind of work (backend, data, DevOps, ...) of open IT jobs triaged before triage named it, for the
    market page's role mix. Haiku, a few cents per hundred jobs; prints a progress line per call. Re-run to continue."""
    import time
    from datetime import datetime

    from jobradar.pipeline.llm_queue import label_roles

    t0 = time.monotonic()

    def progress(done: int, total: int, labelled: int) -> None:
        elapsed = time.monotonic() - t0
        rate = done / elapsed if elapsed else 0.0
        eta = (total - done) / rate if rate else 0.0
        print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  [{done}/{total}] {100 * done / total:.1f}%  elapsed "
              f"{_duration(elapsed)}  {rate:.2f} jobs/s  ETA {_duration(eta)}  labelled {labelled}", flush=True)

    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  labelling roles, {batch} jobs a call", flush=True)
    out = label_roles(batch_size=batch, limit=limit, progress=progress)
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  done in {_duration(time.monotonic() - t0)}: {out}", flush=True)


@dev_app.command("retriage")
def dev_retriage(
    longer_than: int = typer.Option(0, help="Only jobs whose ad is longer than this many characters"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Count them, queue nothing"),
) -> None:
    """Triage again the open IT jobs last triaged with an older triage prompt, e.g. after it was changed to read
    more of the ad. Queues them only: the tick's triage takes them after new jobs, keeping part of the day's
    allowance for those. Jobs already rated keep their rating. Run it again with --dry-run to see how many are
    still waiting ("already queued")."""
    from jobradar.pipeline.llm_queue import TRIAGE_PROMPT_VERSION, queue_retriage

    out = queue_retriage(longer_than=longer_than, dry_run=dry_run)
    verb = "would queue" if dry_run else "queued"
    console.print(f"{verb} {out['queued']} jobs to triage again with prompt {TRIAGE_PROMPT_VERSION}; "
                  f"{out['short_ad']} with an ad of {longer_than} characters or less left as they are, "
                  f"{out['already_queued']} already queued")


if __name__ == "__main__":  # pragma: no cover
    app()
