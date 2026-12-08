# Job Radar

> A public snapshot of a tool I run every day for my own job search. My profile (CV), database and cover
> letters are not included. It is built with Claude Code: `CLAUDE.md`, `.claude/skills/` and the MCP server
> are the setup I work with.

A personal job-post radar for software developers in Croatia (and, optionally, remote roles open to EU residents).

It watches the job boards, LinkedIn and individual companies' careers pages, keeps everything in a local
database, notices which postings are *actually new* (not the evergreen ads that sit on careers pages for months),
has Claude rate each new match against your CV, and emails you the good ones. It also tracks the market: how many
IT jobs are open, which technologies and employers are hiring, where.

**AI learns, code executes.** Claude is used where judgment is needed: rating jobs against your CV, and
figuring out *how* to scrape an unfamiliar careers page. The scraping itself is plain code. When a page is new or
its scraper breaks, a Claude agent explores it (through the same budgeted fetch layer), writes a declarative
recipe plus notes for its future self, and the recipe then runs daily with zero LLM calls.

## What it covers

| Source | How |
|---|---|
| LinkedIn (Croatia) | public guest job-search endpoints, 3 boolean queries, past-24h incremental |
| MojPosao | IT category search page (Nuxt payload decoding); the whole category is ~1 request |
| Posao.hr | IT category RSS each run + a daily full listing |
| Joberty | its public JSON API (Croatia) |
| Workable job search | jobs.workable.com, Croatia: every company hiring through Workable, including ones nobody added |
| Company careers pages | ~70 seeded Croatian employers, ~480 from public lists (itjobscroatia.com companies, ICTbusiness top 100, WHOISWHOINIT top 1000) + companies harvested from the boards; ATS boards (Greenhouse, Lever, Workable, BambooHR, Teamtailor, Recruitee, SmartRecruiters, Personio, Ashby, Workday, Breezy, Pinpoint, TalentLyft) via their public feeds, everything else via a cheap Haiku reader, upgraded to an agent-learned recipe when needed |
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
  repost (an "actively hiring" signal). Postings open for more than 75 days, or titled "open application", are evergreen and never alert.
- **Dedup.** The same job on MojPosao, Posao.hr and LinkedIn becomes one job showing every place it's posted.
- **Rating.** Haiku 5.5 screens every new IT posting cheaply. Opus 5.5 rates the shortlist from 1 to 10 on tech
  fit, role, seniority, location, remote, salary, company, growth and languages. It also gives a verdict, a short
  "why", highlights and red flags. The overall score is a weighted average using your weights, bounded by the
  verdict: a job Opus says to skip stays out of the digest, and a "maybe" gets no instant alert or cover letter.
- **Alerts.** Instant email at ≥ 8, a daily 18:00 digest at ≥ 6.5, and a weekly market report on Monday. Without
  SMTP configured, emails are saved to `data/outbox/`.
- **Provider limits.** An email when, at the last 3 days' pace, a BrightData or Firecrawl limit is reached within 5
  days (`budgets.runout_alert_days`): the free requests, the balance, the app's monthly caps or the Firecrawl reserve.
  Once per limit and period; `jobradar notify limits --force` checks now.
- **Cover letters.** Every open job rated ≥ 8 gets one from Opus, in English and in two versions: the body of an
  application email, and a one-page PDF letter. Your own letters in `cover_letter_examples/` set the voice; every
  fact comes from your CV, and a second Opus pass checks each claim against the CV and the posting before the
  letter reaches you (with the job's alert, or in its own email). Edit them, or write one for any job, on the
  dashboard.

## Quick start

Requires [uv](https://docs.astral.sh/uv/) and accounts with [BrightData](https://brightdata.com) (Web Unlocker
zone) and [Firecrawl](https://firecrawl.dev). For Claude, use either a local [Claude Code](https://code.claude.com)
login or an Anthropic API key (see the note below).

```sh
git clone <this repo> job-radar && cd job-radar
uv sync
cp .env.example .env                      # BrightData / Firecrawl keys; GMAIL_ADDRESS + GMAIL_APP_PASSWORD for email
uv run jobradar profile import ~/cv.tex   # Claude drafts profile.yaml from your CV (.tex/.md/.txt) — then edit it
uv run jobradar init                      # database, built-in sources, seed companies
uv run jobradar doctor --email            # checks keys, Claude access, sends a test email
uv run jobradar run                       # first scrape of the boards (the baseline)
uv run jobradar claude                    # triage + rate (repeat until the queue is empty)
uv run jobradar discover --limit 30       # find careers pages / ATS boards for seed companies
uv run jobradar learn --limit 5           # let the recipe agent learn custom careers pages
uv run jobradar serve                     # dashboard at http://127.0.0.1:8765 + background scheduler
```

**Keeping it running.** `jobradar serve` runs the scheduler (a tick every 10 minutes). It works through due
sources, the Claude queue, alerts, nightly market snapshots and the monthly discovery. On a Mac you can instead
install `deploy/com.jobradar.tick.plist` (instructions inside): it runs `jobradar tick` every 20 minutes and
catches up after sleep. On Windows (Task Scheduler) and Linux (systemd timer or cron), see
[COMMANDS-windows.md](COMMANDS-windows.md) and [COMMANDS-linux.md](COMMANDS-linux.md). Moving an existing setup
from a Mac to Windows: [MIGRATION-windows.md](MIGRATION-windows.md). For always-on use, run the Docker image on a
small server.

## Modes

Set `mode` in `profile.yaml`:

- `hr_only`: jobs in Croatia.
- `hr_plus_remote_eu`: also remote roles open to people living in Croatia. Roles restricted to the US etc. are filtered out, and Claude checks each posting's eligibility.

Re-run `uv run jobradar init` after changing the mode.

## Claude: subscription vs API key

With no `ANTHROPIC_API_KEY`, Claude calls run on your local **Claude Code login**. That's fine for running this
tool for yourself on your own machine. The app watches your plan's usage window: it pauses Claude work when the
window is ≥ 85% used and resumes after the reset, and it caps daily Opus ratings and agent sessions so your
interactive use isn't starved.

**If you deploy it or let others use it, set `ANTHROPIC_API_KEY`.** Anthropic requires API-key
authentication for agents offered to others. The app's sessions never load your Claude Code settings, hooks,
plugins or claude.ai connectors, and Claude gets no built-in tools: only the app's own fetch/recipe tools.

## Cost (typical, Croatia-only)

| | per month |
|---|---|
| BrightData | ~3-6K requests → $5–9 pay-as-you-go (5K/month free tier) |
| Firecrawl | ≤ 900 credits (JS rendering, site maps, discovery) |
| Claude (API-equivalent) | Haiku triage ≈ $1, Opus ratings ≈ $5–15, recipe agent ≈ $0.05–0.20 per page learned |

Monthly caps live in `config.yaml` (`budgets`). Every paid call is recorded, and `jobradar usage` plus the Usage
page show the totals.

## Commands

For one-click use in PyCharm, see [COMMANDS.md](COMMANDS.md).


| Command | What it does |
|---|---|
| `init` | create/upgrade the DB, sync built-in sources, load seed companies |
| `doctor [--email]` | verify configuration, providers, Claude and email |
| `run [-s key] [--dry-run]` | scrape due (or given) sources, then triage/rate and alert |
| `claude` | process the Claude queue |
| `rescore` | apply the current prefilter and scoring rules (and your edited weights) to the jobs already stored |
| `letters [--job ID] [--out DIR]` | cover letters for strong matches (or the given jobs), then email them |
| `tick` | one scheduler tick (for cron/launchd) |
| `discover [--company X] [--monthly]` | find careers pages / ATS for companies |
| `learn [-s key] [--limit N]` | run the recipe agent on pages that need a scraper |
| `serve` | dashboard + scheduler |
| `jobs`, `sources`, `companies`, `status`, `usage` | inspect from the terminal |
| `notify instant\|digest\|baseline\|test` | send alerts now |
| `dev fetch URL --out FILE` | capture a page through the router (for test fixtures) |
| `mcp` | MCP server for Claude Code (see below) |

## Working on it with Claude Code

The repo ships a `CLAUDE.md`, an MCP server (`.mcp.json` → `jobradar mcp`) and skills in `.claude/skills/`:
`learn-careers-page`, `fix-adapter`, `discover-companies` and `review-matches`. Open the repo in Claude Code and
ask things like *"the Mireo careers source is broken, fix it"* or *"what are my best matches this week?"*. Claude
uses the same budgeted fetch tools and the same per-source memory as the background agent.

## Configuration files

- `.env`: provider keys, SMTP, optional `ANTHROPIC_API_KEY` and `DATABASE_URL`.
- `profile.yaml`: your CV (Markdown), preferences, dealbreakers, metric weights and mode.
- `cover_letter_examples/`: cover letters you wrote yourself (`.tex`, `.md` or `.txt`), the model for yours.
- `config.yaml`: budgets, models, thresholds, schedule, and per-source overrides (see `config.example.yaml`).

`config.yaml` is tracked in git; `profile.yaml` holds your CV and is gitignored. `.env` and
`data/` are gitignored. The database is backed up weekly to `data/backups` (`backup` in `config.yaml`;
`jobradar backup` / `jobradar restore`).

## Deploying

`docker compose up -d` runs the dashboard and scheduler with SQLite in `./data`. Use
`docker compose --profile postgres up -d` with `DATABASE_URL=postgresql+psycopg://…` for Postgres (install the
`postgres` extra). Set `ANTHROPIC_API_KEY` in containers. The port is bound to localhost; put an authenticating
reverse proxy in front before exposing it.

## Development

Run the tests (offline: parsers, diff logic, dedup, queue, executor, web, all against saved fixtures):

```sh
uv run pytest -q
```

Adapters are pure functions of fetched pages. Capture new fixtures with `jobradar dev fetch`. All network access
goes through `fetch/router.py`.

## Notes

- LinkedIn's terms forbid scraping. Job Radar uses only public guest endpoints at low volume through a proxy, for
  personal use, and it may break.
- Be a good citizen: keep cadences modest (the defaults poll boards every 6–12 hours and careers pages every 1–2 days).
