# Job Radar — notes for Claude Code

Personal job-post radar for the Croatian IT market (boards, LinkedIn, company careers pages), rated against the
user's CV by Claude. Python 3.13 + uv, SQLAlchemy/Alembic (SQLite default), FastAPI + HTMX UI, claude-agent-sdk.

## Ground rules
- **All scraping goes through `jobradar.fetch.router.FetchRouter`** (BrightData / Firecrawl, budgeted, cached,
  ledgered). Never fetch job sites with plain httpx/curl/WebFetch — not in code, not while debugging.
  Use `uv run jobradar dev fetch <url> --out tests/fixtures/...` to capture a page.
- **Never execute LLM-generated code.** Careers pages are scraped by declarative recipes interpreted in
  `careers/executor.py`.
- No network I/O inside a DB transaction (SQLite has one writer; the ledger writes from its own session).
  See the phased structure of `pipeline/ingest.run_source`.
- Adapters are pure: fetch via `RunContext.fetch`, parse, return `PostingDraft`s. DB work is the pipeline's job.
- Secrets live in `.env` (gitignored): never print or commit it. The user's CV/preferences are in `profile.yaml`,
  settings in `config.yaml` and their own letters in `cover_letter_examples/`, all gitignored: never commit them
  or paste them anywhere.
- Provider budgets are real money. Check `uv run jobradar usage` before bulk operations.

## Map
- `sources/boards.py` LinkedIn guest API, MojPosao (Nuxt payload via `sources/nuxt.py`), Posao.hr (RSS + HTML), Joberty API,
  itjobscroatia, Workable's job search, cybersecurityjobsite (a Madgex board of copied ads, deduped by their original-ad link)
- `sources/remote.py` remote-EU boards · `ats/` ATS detection + adapters · `careers/` recipe executor, cleaner, recipe agent
- `pipeline/` ingest (diff: baseline/new/closed/repost), dedup (clusters), prefilter, llm_queue (Haiku triage → Opus rating), notify.
  Triage also names the job's role (`ROLES` in `agent/prompts.py`); jobs triaged before that get one from
  `jobradar dev label-roles`
- `cover_letters.py` Opus cover letters for jobs ≥ 8 (email + PDF versions), fact-checked against the CV; examples in `cover_letter_examples/`
- `discovery/` seed list, careers finder, monthly discovery, Joberty directory + court register imports
  (`joberty.py`, `sudreg.py`, the register re-imported by the tick every 3 weeks) triaged by Haiku and looked up a little each tick (`triage.py`) · `market.py` nightly snapshots + the Market page's charts (`dashboard()`) · `ops.py` the
  Usage and Sources pages' charts (live queries) · `scheduler.py` the tick
- `web/` dashboard (Jinja + HTMX; design tokens and light/dark themes in `web/static/app.css`, templates in
  `templates/web/`; dropdowns use the `select` macro in `_macros.html`, not a native `<select>`; charts are Chart.js
  through `web/static/charts.js` (`JRCharts`), in cards from `_charts.html`, each with a table view) · `mcp_server.py`
  tools for interactive sessions (see `.mcp.json`)

## Commands
- Tests (offline, fixtures only): `uv run pytest -q`
- `uv run jobradar doctor | run [-s key] [--dry-run] | claude | rescore | sources | jobs | usage | discover | learn | serve`

## Workflows
- Broken careers-page recipe → skill `learn-careers-page` (MCP tools: source_memory → fetch_page → test_recipe → save_recipe).
- Broken built-in board/ATS adapter → skill `fix-adapter` (fixture first, then parser, then test).
- New companies to track → skill `discover-companies`. Reviewing matches → skill `review-matches`.
- A change that adds or retires many sources at once → add it to `market_events` in `config.yaml`: the market page
  marks it on the "Open IT jobs" chart, so the jump in the count isn't read as hiring.
