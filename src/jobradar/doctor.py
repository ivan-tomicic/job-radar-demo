"""`jobradar doctor`: verify configuration and connectivity, with actionable hints."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from rich.console import Console
from sqlalchemy import func, select

from jobradar.settings import config, env, load_profile


def _mask(v: str | None) -> str:
    if not v:
        return "[red]missing[/]"
    return v[:4] + "…" + v[-3:] if len(v) > 10 else "set"


def run_doctor(console: Console, *, send_email: bool = False, check_claude: bool = True, live_fetch: bool = True) -> bool:
    ok = True
    e, cfg = env(), config()
    console.rule("Job Radar doctor")

    # ---- database
    try:
        from jobradar.db.models import JobCluster, Posting, Source
        from jobradar.db.session import migrate, session_scope

        migrate()
        with session_scope() as s:
            n_src = s.scalar(select(func.count()).select_from(Source)) or 0
            n_post = s.scalar(select(func.count()).select_from(Posting)) or 0
            n_jobs = s.scalar(select(func.count()).select_from(JobCluster)) or 0
        console.print(f"[green]✓[/] database {e.database_url} — {n_src} sources, {n_post} postings, {n_jobs} jobs")
        if n_src == 0:
            console.print("  [yellow]run `jobradar init` to seed the built-in sources[/]")
    except Exception as ex:  # noqa: BLE001
        ok = False
        console.print(f"[red]✗[/] database: {ex}")

    # ---- profile
    p = load_profile()
    if not Path(e.jobradar_profile).exists():
        ok = False
        console.print(f"[red]✗[/] profile: no {e.jobradar_profile} yet, so jobs would be rated against the placeholder "
                      "in profile.example.yaml — run `jobradar profile import <your CV file>` (or copy the example "
                      "and fill it in)")
    elif not p.cv_markdown.strip():
        ok = False
        console.print("[red]✗[/] profile: no CV text — run `jobradar profile import <your CV file>` or edit profile.yaml")
    else:
        console.print(f"[green]✓[/] profile '{p.name}' (mode {p.mode}, CV {len(p.cv_markdown)} chars, version {p.version})")

    # ---- cover letters
    if cfg.cover_letters.enabled:
        from jobradar.cover_letters import example_letters, pdf_font

        n_examples = len(example_letters())
        try:
            font = pdf_font().name
            mark = "[green]✓[/]"
        except RuntimeError as ex:
            font, mark = f"[red]{ex}[/]", "[red]✗[/]"
            ok = False
        console.print(f"{mark} cover letters for jobs ≥ {cfg.cover_letters.min_score:g}: {n_examples} example letter(s), "
                      f"PDF font {font}, signed '{p.signature}'")
        if not n_examples:
            console.print(f"  [yellow]add letters you wrote to {cfg.cover_letters.examples_dir}/ so they sound like you[/]")
        if not p.full_name:
            console.print("  [yellow]set full_name in profile.yaml: it signs your cover letters[/]")

    # ---- BrightData
    console.print(f"  BrightData key {_mask(e.brightdata_api_key)} zone [bold]{e.brightdata_zone or '-'}[/]")
    if e.brightdata_api_key and e.brightdata_zone and live_fetch:
        try:
            from jobradar.fetch.router import default_router

            res = default_router().get("https://geo.brdtest.com/welcome.txt", purpose="doctor", provider="brightdata",
                                       cache_ttl_minutes=60, priority=90)
            console.print(f"[green]✓[/] BrightData request ok ({res.status}, {len(res.text)} bytes{', cached' if res.from_cache else ''})")
        except Exception as ex:  # noqa: BLE001
            ok = False
            console.print(f"[red]✗[/] BrightData: {ex}")
    elif not e.brightdata_api_key:
        ok = False
        console.print("[red]✗[/] BrightData not configured (BRIGHTDATA_API_KEY / BRIGHTDATA_ZONE)")

    # ---- Firecrawl
    if e.firecrawl_api_key:
        try:
            from jobradar.fetch.providers import FirecrawlClient

            usage = FirecrawlClient(e.firecrawl_api_key).credit_usage()
            limit = (f"the app stops at {cfg.budgets.firecrawl_reserve_credits} left" if cfg.budgets.firecrawl_reserve_credits
                     else f"app cap {cfg.budgets.firecrawl_monthly_credits}/month")
            console.print(f"[green]✓[/] Firecrawl: {usage.get('remainingCredits')} of {usage.get('planCredits')} plan credits left "
                          f"({limit})")
        except Exception as ex:  # noqa: BLE001
            ok = False
            console.print(f"[red]✗[/] Firecrawl: {ex}")
    else:
        console.print("[yellow]![/] Firecrawl not configured — JS-rendered pages and discovery won't work")

    # ---- provider accounts (balance, free tier, this month's outlook)
    try:
        from jobradar.fetch.accounts import accounts, describe

        for acc in accounts(max_age_s=0):
            mark = "[yellow]![/]" if acc.error or acc.warnings else "[green]✓[/]"
            console.print(f"{mark} " + " · ".join(describe(acc)))
            for w in acc.warnings:
                console.print(f"  [yellow]{w}[/]")
    except Exception as ex:  # noqa: BLE001
        console.print(f"[yellow]![/] provider accounts: {ex}")

    # ---- Claude
    auth = "ANTHROPIC_API_KEY" if e.anthropic_api_key else "local Claude Code login"
    if check_claude:
        try:
            from jobradar.agent.runner import last_rate_limit, run_claude

            res = run_claude(
                "Reply with ok=true.", kind="doctor", model=cfg.claude.triage_model,
                system="Health check. Answer via the JSON schema only.",
                schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"], "additionalProperties": False},
                effort="low", max_turns=2,
            )
            lim = last_rate_limit()
            extra = ""
            if lim.get("value") is not None:
                resets = lim.get("resets_at")
                when = datetime.fromtimestamp(resets, UTC).astimezone().strftime("%H:%M") if resets else "?"
                extra = f"; plan window {lim['value']:.0%} used (resets {when})"
            console.print(f"[green]✓[/] Claude via {auth}: {res.data} ({res.num_turns} turns, ~${res.cost_usd or 0:.4f}{extra})")
        except Exception as ex:  # noqa: BLE001
            ok = False
            console.print(f"[red]✗[/] Claude via {auth}: {ex}\n  Is Claude Code installed and logged in (`claude`), or ANTHROPIC_API_KEY set?")
    else:
        console.print(f"  Claude: {auth} (not checked)")

    # ---- email
    if e.smtp_host and e.smtp_from and e.alert_email_to:
        console.print(f"[green]✓[/] SMTP {e.smtp_host}:{e.smtp_port} → {e.alert_email_to}")
        if send_email:
            from jobradar.pipeline.notify import send_test_email

            st = send_test_email()
            console.print(("[green]✓[/] test email sent" if st == "sent" else f"[red]✗[/] test email: {st}"))
            ok = ok and st == "sent"
    else:
        console.print("[yellow]![/] SMTP not configured — alerts are saved to data/outbox/ instead of emailed")
    return ok
