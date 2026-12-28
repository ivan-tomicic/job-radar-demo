# Job Radar

A personal job-post radar for software developers in Croatia (and, optionally, remote roles open to EU residents).

It watches the job boards, LinkedIn and individual companies' careers pages, keeps everything in a local
database, notices which postings are *actually new* (not the evergreen ads that sit on careers pages for months),
has Claude rate each new match against your CV, and emails you the good ones. It also writes a cover letter for
every strong match and tracks the market: how many IT jobs are open, which technologies and employers are hiring,
where, at what level, and how well the jobs fit you.

> This is a public copy of a tool I run every day for my own job search, built with Claude Code. Your CV, settings,
> database and cover letters stay on your machine: they are gitignored and never part of the repo.

**AI learns, code executes.** Claude is used where judgment is needed: rating jobs against your CV, and
figuring out *how* to scrape an unfamiliar careers page. The scraping itself is plain code. When a page is new or
its scraper breaks, a Claude agent explores it (through the same budgeted fetch layer), writes a declarative
recipe plus notes for its future self, and the recipe then runs daily with zero LLM calls.

## Contents

- [What it covers](#what-it-covers) · [How it works](#how-it-works)
- [What you need](#what-you-need) · [What it costs](#what-it-costs)
- [Setup, step by step](#setup-step-by-step)
- [Keeping it running](#keeping-it-running) · [Using it day to day](#using-it-day-to-day)
- [Configuration](#configuration) · [Commands](#commands) · [Troubleshooting](#troubleshooting)
- [Docker](#docker) · [Outside Croatia](#outside-croatia) · [Development](#development)

## What it covers

| Source | How |
|---|---|
| LinkedIn (Croatia) | public guest job-search endpoints, 3 boolean queries, past-24h incremental |
| MojPosao | IT category search page (Nuxt payload decoding); the whole category is ~1 request |
| Posao.hr | IT category RSS each run + a daily full listing |
| Joberty | its public JSON API (Croatia) |
| Workable job search | jobs.workable.com, Croatia: every company hiring through Workable, including ones nobody added |
| CyberSecurityJobsite | cybersecurityjobsite.com's Croatia page: security jobs, nearly all copies of ads posted elsewhere, joined to the original by the link they carry |
| Company careers pages | ~70 seeded Croatian employers, ~480 from public lists (itjobscroatia.com companies, ICTbusiness top 100, WHOISWHOINIT top 1000), companies harvested from the boards, and optionally Joberty's company directory and small IT firms from the court register (Claude keeps the relevant ones). ATS boards (Greenhouse, Lever, Workable, BambooHR, Teamtailor, Recruitee, SmartRecruiters, Personio, Ashby, Workday, Breezy, Pinpoint, TalentLyft) via their public feeds; everything else via a cheap Haiku reader, upgraded to an agent-learned recipe when needed |
| Remote EU (optional mode) | LinkedIn remote, Remote OK, We Work Remotely, Himalayas, Jobicy, Remotive, HN "Who is hiring" |

## How it works

```
sources ─► adapters/recipes ─► diff vs DB ─► dedup ─► rule prefilter ─► Haiku triage ─► Opus rating ─► email + dashboard
                                   │                                                        ▲
              baseline / new / closed / reposted                    your profile.yaml (CV, preferences, weights)
fetch: everything goes through BrightData / Firecrawl (budgeted, cached, ledgered) — never your own IP
```

- **First run = baseline.** Everything already open is stored, triaged and rated, and you get one *baseline
  digest* of the best currently-open matches. After that, only postings that newly appear trigger alerts.
- **Closing & reposts.** Complete listings close postings that disappear; a posting that comes back is flagged as a
  repost (an "actively hiring" signal). Postings open for more than 75 days, or titled "open application", are
  evergreen and never alert.
- **Dedup.** The same job on MojPosao, Posao.hr and LinkedIn becomes one job showing every place it's posted. A
  board's copy that links to the original ad joins that ad's job, however it names the employer.
- **Rating.** Haiku 5.5 screens every new IT posting cheaply. Opus 5.5 rates the shortlist from 1 to 10 on tech
  fit, role, seniority, location, remote, salary, company, growth and languages. It also gives a verdict, a short
  "why", highlights and red flags. The overall score is a weighted average using your weights, bounded by the
  verdict: a job Opus says to skip stays out of the digest, and a "maybe" gets no instant alert or cover letter.
- **Alerts.** Instant email at ≥ 8, a daily 18:00 digest at ≥ 6.5, and a weekly market report on Monday. Without
  email configured, emails are saved to `data/outbox/`.
- **Cover letters.** Every open job rated ≥ 8 gets one from Opus, in English and in two versions: the body of an
  application email, and a one-page PDF letter. Your own letters in `cover_letter_examples/` set the voice; every
  fact comes from your CV, and a second Opus pass checks each claim against the CV and the posting before the
  letter reaches you. Edit them, or write one for any job, on the dashboard.
- **Provider limits.** An email when the BrightData balance will last only 7 more days at the last 7 days' pace,
  counting other apps that use the same account if you list them (`budgets.brightdata_shared_with`), and another when a
  different BrightData or Firecrawl limit will be reached within 5 days: the free requests, the app's monthly caps or
  the Firecrawl reserve.

## What you need

- **A computer that's on most of the day**: Windows, macOS or Linux. Job Radar runs locally; a small always-on
  machine or server is ideal, but a laptop works (it catches up after sleep).
- **[uv](https://docs.astral.sh/uv/)**, the Python package manager. It installs the right Python by itself.
- **Claude**, in one of two ways:
  - **[Claude Code](https://code.claude.com), logged in** with your Claude subscription (Pro or Max). Job Radar
    uses that login, and its usage counts against your plan. Fine for running it for yourself, on your own machine.
  - **Or an Anthropic API key** (`ANTHROPIC_API_KEY`, pay per use). Required for Docker/servers or if other people
    use your instance. See [Claude: subscription vs API key](#claude-subscription-vs-api-key).
- **[BrightData](https://brightdata.com) account** with a **Web Unlocker** zone. Every page is fetched through it,
  never from your own IP. You need its API key and the zone's name. The free tier (5,000 requests a month at the
  time of writing) covers normal use.
- **[Firecrawl](https://firecrawl.dev) account** (the free plan is enough): JavaScript-heavy careers pages, site
  maps and company discovery. Without it those parts are skipped.
- **Email, optional**: a Gmail address with an [app password](https://myaccount.google.com/apppasswords), or any
  SMTP server. Without it, alerts are saved as files in `data/outbox/` and you use the dashboard.
- **Optional**: free credentials for the Croatian court register's [open-data API](https://sudreg-data.gov.hr/),
  only if you want to import small IT companies from it (`discover --import-register`).

## What it costs

Typical month, Croatia only:

| | per month |
|---|---|
| BrightData | ~3–6K requests: inside the free tier, or a few dollars pay-as-you-go above it |
| Firecrawl | ≤ 900 credits (free plan: 1,000) |
| Claude, at API prices | Haiku triage ≈ $1, Opus ratings ≈ $5–15, recipe agent ≈ $0.05–0.20 per careers page learned |

With a Claude subscription there's no extra bill: the work counts against your plan's usage limits instead. Job
Radar pauses Claude work when your plan's usage window is 85% full, and caps Opus ratings (40) and agent sessions
(12) a day, so your own use of Claude isn't starved. The first days cost the most: the baseline rates everything
that is already open.

Monthly caps live in `config.yaml` (`budgets`). Every paid call is recorded; `uv run jobradar usage` and the
dashboard's Usage page show the totals and the live account balances.

## Setup, step by step

Plan about 30 minutes, plus a few days for the first backlog to be rated. Run every command from a terminal in the
project folder (on Windows: PowerShell). The `uv run jobradar …` commands are the same on every system.

### 1. Install uv, Git and Claude Code

**macOS / Linux:**

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
curl -fsSL https://claude.ai/install.sh | bash
```

**Windows (PowerShell):** use Claude Code's native installer, not npm (the Claude library Job Radar uses refuses
the npm version on Windows).

```powershell
winget install --id Git.Git -e
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
irm https://claude.ai/install.ps1 | iex
```

Open a new terminal so `git`, `uv` and `claude` are found. If you use a Claude subscription, run `claude` once,
log in in the browser, then type `/exit`. Skip the login if you'll use an API key.

### 2. Get the code and install the dependencies

```sh
git clone https://github.com/ivan-tomicic/job-radar-demo.git job-radar
cd job-radar
uv sync
```

### 3. Create your settings files

```sh
cp .env.example .env
cp config.example.yaml config.yaml
```

(`cp` works in PowerShell too.) Open `.env` and fill in at least:

```ini
BRIGHTDATA_API_KEY=...       # your BrightData API key
BRIGHTDATA_ZONE=...          # the name of your Web Unlocker zone, e.g. web_unlocker1
FIRECRAWL_API_KEY=fc-...     # your Firecrawl API key
GMAIL_ADDRESS=you@gmail.com  # optional: alerts are emailed here
GMAIL_APP_PASSWORD=...       # optional: a Gmail app password (needs 2-step verification)
# ANTHROPIC_API_KEY=...      # only if you don't use a Claude Code login
```

`config.yaml` works as it is: every value in it is the default. Change it later for budgets, thresholds or the
schedule (see [Configuration](#configuration)).

### 4. Create your profile from your CV

Claude reads your CV and drafts `profile.yaml`. The CV must be a text file: `.tex`, `.md` or `.txt`. For a PDF or
Word CV, copy its text into a `.txt` file first.

```sh
uv run jobradar profile import path/to/your-cv.txt
```

Then open `profile.yaml` and review it. This is what every job is rated against, so it's worth 10 minutes:

- `full_name`: add it; it signs your cover letters.
- `mode`: `hr_only` (jobs in Croatia) or `hr_plus_remote_eu` (also remote roles open to people living in Croatia).
- `preferences`: target roles, seniority, stack you want and want to avoid, cities you'd commute to, work modes,
  minimum and current net salary, and **dealbreakers** in plain words. `notes` is free text for Claude.
- `weights`: how much each metric counts in the overall score.

No Claude login yet? Copy `profile.example.yaml` to `profile.yaml` and fill it in by hand, pasting your CV as
Markdown under `cv_markdown`.

**Optional:** put 1–4 cover letters you wrote yourself (`.tex`, `.md` or `.txt`) in `cover_letter_examples/`.
They set the tone and length of the letters Job Radar writes for you.

### 5. Create the database and check everything

```sh
uv run jobradar init
uv run jobradar doctor --email
```

`init` creates `data/jobradar.db` and loads the built-in sources and seed companies. `doctor` makes one small
BrightData request, reads your Firecrawl credits, makes a tiny Claude call and sends a test email. Fix anything
marked ✗ before going on (yellow `!` lines are hints).

### 6. First run: the baseline

```sh
uv run jobradar run
uv run jobradar claude
```

`run` scrapes the boards and LinkedIn: everything open today becomes the baseline. `claude` triages and rates it;
Opus rates at most 40 jobs a day, so the backlog takes a few days. The background job (next section) continues
it, and you get one "already open jobs" email with the best baseline matches.

### 7. Track company careers pages

```sh
uv run jobradar discover --limit 30
uv run jobradar learn --limit 5
```

`discover` finds the careers pages and ATS boards of the next 30 seeded companies (about 2–3 BrightData requests
per company); run it again until its list comes back empty (~70 companies). `learn` lets the Opus recipe agent
write scrapers for custom careers pages (about $0.05–0.20 each at API prices). Both also happen gradually in the
background. For more companies:

```sh
uv run jobradar discover --import-lists     # ~480 companies from public lists (~2–3 requests each)
uv run jobradar discover --import-joberty   # Joberty's company directory (~77 requests), triaged by Claude
```

### 8. Start it

Pick one way to keep it running (next section), then open the dashboard at http://127.0.0.1:8765.

## Keeping it running

Two options:

- **A, recommended: a background job.** The OS runs `jobradar tick` every 20 minutes, even with no terminal
  open: due sources, the Claude queue, alerts, cover letters, nightly market snapshots, weekly backups and the
  monthly discovery. You open the dashboard only when you want to look:
  `uv run jobradar serve --no-scheduler --open`.
  - **macOS:** a LaunchAgent, see *Setup* in [COMMANDS.md](COMMANDS.md).
  - **Windows:** Task Scheduler, see [COMMANDS-windows.md](COMMANDS-windows.md). It also has an optional
    always-on dashboard you can reach from your phone over Tailscale.
  - **Linux:** a systemd user timer or cron, see [COMMANDS-linux.md](COMMANDS-linux.md).
- **B: dashboard + scheduler in one process.** `uv run jobradar serve --open` does the same work every 10
  minutes, but only while it runs.

Run the background job on one machine only: each machine has its own database and would email you the same jobs.

**Updating** to a newer version: `git pull`, then `uv sync` and `uv run jobradar init` (upgrades the database;
your data stays). Your `.env`, `profile.yaml`, `config.yaml` and letters are untouched by `git pull`.

## Using it day to day

- **Email** brings strong matches (≥ 8) right away, with a cover letter attached, a digest of good ones (≥ 6.5) at
  18:00, and a market report on Mondays.
- **The dashboard** (http://127.0.0.1:8765) has every job with its score, Claude's reasoning and red flags, every
  place it's posted, and its cover letter (edit it, or write one for any job). Mark jobs interested, applied,
  interview, offer, rejected or hidden to track your applications. Other pages show companies, source health,
  market charts and spend. Light and dark themes.
- **The terminal**: `uv run jobradar jobs` lists the best open matches. [COMMANDS.md](COMMANDS.md) has every
  everyday command with what it does and how often to run it.
- **Changed your mind** about weights or preferences? Edit `profile.yaml`, then `uv run jobradar rescore` re-scores
  stored jobs with the new weights at no cost. After changing `mode`, run `uv run jobradar init`.

### With Claude Code

The repo ships a `CLAUDE.md`, an MCP server (`.mcp.json` → `jobradar mcp`) and skills in `.claude/skills/`:
`learn-careers-page`, `fix-adapter`, `discover-companies` and `review-matches`. Open the folder in Claude Code and
ask things like *"the Mireo careers source is broken, fix it"*, *"track Infinum's careers page"* or *"what are my
best matches this week?"*. Claude uses the same budgeted fetch tools and the same per-source memory as the
background agent.

## Configuration

| File | What | In git? |
|---|---|---|
| `.env` | provider keys, email, optional `ANTHROPIC_API_KEY`, `DATABASE_URL`, `BASE_URL` (see `.env.example`) | no |
| `profile.yaml` | your CV (Markdown), preferences, dealbreakers, metric weights and mode (see `profile.example.yaml`) | no |
| `config.yaml` | budgets, models, score thresholds, schedule, cover letters, backups, per-source overrides (see `config.example.yaml`) | no |
| `cover_letter_examples/` | cover letters you wrote yourself, the model for yours | no |
| `data/` | the database, cache, logs, backups, saved emails | no |

All of them are gitignored, so a fork never publishes your CV or keys. The database is backed up weekly to
`data/backups` (newest 8 kept); point `backup.dir` in `config.yaml` at a synced folder (Google Drive, Dropbox,
iCloud, OneDrive) for off-machine copies. `uv run jobradar backup` / `restore` do it by hand. The backup folder also
keeps a copy of `.env`, updated when it changes, since its keys aren't in the database: a synced folder then holds
your keys too.

**Moving to another machine:** take `uv run jobradar backup` on the old one, set up the new one (steps 1–4), copy
over `.env`, `profile.yaml`, `config.yaml` and your letters, run `uv run jobradar restore <backup file>`, then
`uv run jobradar init`. Remove the old machine's background job.

### Claude: subscription vs API key

With no `ANTHROPIC_API_KEY`, Claude calls run on your local **Claude Code login**. That's fine for running this
tool for yourself on your own machine. The app watches your plan's usage window: it pauses Claude work when the
window is ≥ 85% used and resumes after the reset, and it caps daily Opus ratings and agent sessions so your
interactive use isn't starved.

**If you deploy it or let others use it, set `ANTHROPIC_API_KEY`.** Anthropic requires API-key
authentication for agents offered to others. The app's sessions never load your Claude Code settings, hooks,
plugins or claude.ai connectors, and Claude gets no built-in tools: only the app's own fetch/recipe tools.

## Commands

All are `uv run jobradar <command>`; add `--help` to any of them. [COMMANDS.md](COMMANDS.md) explains the everyday
ones (with one-click ▶ buttons in PyCharm).

| Command | What it does |
|---|---|
| `init` | create/upgrade the database, sync built-in sources, load seed companies |
| `doctor [--email]` | verify configuration, providers, Claude and email |
| `profile import CV` / `profile show` | draft `profile.yaml` from your CV / show the profile as Claude sees it |
| `run [-s key] [--dry-run]` | scrape due (or given) sources, then triage/rate and alert |
| `claude` | process the Claude queue |
| `rescore` | apply the current prefilter and scoring rules (and your edited weights) to the jobs already stored |
| `letters [--job ID] [--out DIR]` | cover letters for strong matches (or the given jobs), then email them |
| `tick` | one scheduler tick (what the background job runs) |
| `discover [--company X] [--monthly]` | find careers pages / ATS for companies |
| `discover --import-lists \| --import-joberty \| --import-register` | add companies from public lists, Joberty's directory or the court register |
| `discover --backlog` / `--triage N` | imported companies waiting for Claude's triage / triage N batches now |
| `learn [-s key] [--limit N]` | run the recipe agent on careers pages that need a scraper |
| `serve [--no-scheduler] [--open]` | dashboard (+ scheduler) at http://127.0.0.1:8765 |
| `jobs`, `sources`, `companies`, `status`, `usage` | inspect from the terminal |
| `notify instant\|digest\|baseline\|limits\|test` | send alerts now |
| `backup` / `restore FILE` | back up / restore the database |
| `dev fetch URL --out FILE` | capture a page through the router (for test fixtures) |
| `mcp` | MCP server for Claude Code |

## Troubleshooting

- **Start with `uv run jobradar doctor`.** It checks every key, the database, the profile, Claude and email, and
  says what to fix.
- **A source shows `degraded` or `broken`** in `uv run jobradar sources`: a site changed. Careers pages repair
  themselves (the recipe agent runs on them); to do it now, `uv run jobradar learn -s <key>`. For a board, ask
  Claude Code to fix it (skill `fix-adapter`).
- **Claude errors in the background job** (Windows: in `data\tick.log`): the job can't use your Claude login. On
  Windows, reinstall the task with `-Interactive` (see [COMMANDS-windows.md](COMMANDS-windows.md)), or set
  `ANTHROPIC_API_KEY`.
- **`Control request timeout: initialize`, or ticks take many minutes**: the machine is short on memory and the
  Claude CLI can't start in time. Close memory-hungry apps.
- **`uv sync` fails with "file in use"** (Windows): a running Job Radar process (the dashboard, or Claude Code's
  MCP server) holds a file. Stop it, then run `uv sync` again.
- **No emails**: run `uv run jobradar notify test`; without email settings they're saved in `data/outbox/`.
- **Running low on BrightData/Firecrawl**: `uv run jobradar usage`. Lower the caps in `config.yaml` (`budgets`),
  or slow sources down with per-source overrides (`sources:` in `config.example.yaml`).

## Docker

`docker compose up -d` runs the dashboard and scheduler with SQLite in `./data`. Create `.env`, `config.yaml` and
`profile.yaml` first (steps 3–4): the container reads them from the project folder, and Docker would create empty
folders in place of missing ones. Set `ANTHROPIC_API_KEY` in `.env`, since a container has no Claude Code login
(write `profile.yaml` by hand from `profile.example.yaml`, or run `profile import` outside Docker). Use `docker compose --profile postgres up -d` with
`DATABASE_URL=postgresql+psycopg://…` for Postgres (install the `postgres` extra). The port is bound to localhost;
put an authenticating reverse proxy in front before exposing it.

## Outside Croatia

Job Radar is built for the Croatian market: the boards (MojPosao, Posao.hr, Joberty), the seed companies, the
company lists, the court register import, the location rules and the net-to-gross salary estimate are Croatian.
The rest is country-neutral: the fetch layer, careers-page recipes, ATS adapters, dedup, rating and cover letters.
Adapting it means new adapters in `src/jobradar/sources/`, your own `data/seed_companies.yaml` and different
LinkedIn queries. Claude Code with the `fix-adapter` skill is a good way to write them.

## Development

Run the tests (offline: parsers, diff logic, dedup, queue, executor, web, all against saved fixtures):

```sh
uv run pytest -q
```

Adapters are pure functions of fetched pages. Capture new fixtures with `jobradar dev fetch`. All network access
goes through `fetch/router.py`. `CLAUDE.md` has the ground rules.

## Notes

- LinkedIn's terms forbid scraping. Job Radar uses only public guest endpoints at low volume through a proxy, for
  personal use, and it may break.
- Be a good citizen: keep cadences modest (the defaults poll boards every 6–12 hours and careers pages every 1–2
  days).
- Licensed under the [MIT License](LICENSE).
