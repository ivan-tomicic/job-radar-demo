# Job Radar — common commands

First time here? Follow *Setup, step by step* in the [README](README.md) first.

On Windows or Linux? The everyday commands below work there too. For setup, the background job and the few
macOS-only lines, see [COMMANDS-windows.md](COMMANDS-windows.md) / [COMMANDS-linux.md](COMMANDS-linux.md).

Click the ▶ next to a command to run it in PyCharm's terminal. Open the `job-radar` folder as the PyCharm
project; the commands also work from any subfolder. Commands that keep running (the dashboard) stop with
**Ctrl+C** in their terminal tab.

**How it keeps running.** Pick one of these two:

- **A (recommended).** Install the background job once (see *Setup*). It checks for new jobs every 20 minutes
  while you're logged in, even with PyCharm closed. Open the dashboard with *Dashboard only* whenever you want.
- **B.** Don't install anything; use *Dashboard + scheduler*. Jobs are only checked while it's running.

---

## Every day

**Open the dashboard (if you use option A).** Jobs, your application tracking, sources, market charts and
spend at http://127.0.0.1:8765. The browser opens by itself. Run it whenever you want to look; stop it with
Ctrl+C.

```sh
uv run jobradar serve --no-scheduler --open
```

**Dashboard + scheduler (option B).** Same dashboard, but this process also scrapes, rates and emails every
10 minutes while it runs. Start it in the morning and leave it running.

```sh
uv run jobradar serve --open
```

**Best matches in the terminal.** Open jobs rated 6.5 or higher, best first. Run it whenever you're curious;
it's free.

```sh
uv run jobradar jobs
```

**Only jobs that appeared after the first scan.** Hides everything that was already open on day one. Run it
daily if you prefer the terminal to email.

```sh
uv run jobradar jobs --no-include-baseline
```

**Only strong matches.** Same list, cut at 7.5.

```sh
uv run jobradar jobs --min-score 7.5
```

## When you want results right now

The scheduler does all of this on its own. Use these when you don't want to wait.

**Check everything that's due now.** Scrapes due sources, then Claude triages and rates, then strong matches
are emailed. A few times a week at most.

```sh
uv run jobradar run
```

**Exactly what the scheduler does, once.** Adds recipe repairs, market snapshots and the monthly discovery on
top of `run`. Same frequency.

```sh
uv run jobradar tick
```

**Check LinkedIn now** (even if it isn't due). About 3–12 proxy requests.

```sh
uv run jobradar run -s linkedin:hr
```

**Check MojPosao now** (1 request for the whole IT category).

```sh
uv run jobradar run -s mojposao:it
```

**Check Posao.hr now.**

```sh
uv run jobradar run -s posaohr:it
```

**Check Joberty now.**

```sh
uv run jobradar run -s joberty:hr
```

**Let Claude finish its backlog.** Haiku screens jobs, then Opus rates the shortlist (capped at 40 ratings a
day). Run it after a big scrape, or when the dashboard shows many jobs "waiting for Claude".

```sh
uv run jobradar claude
```

## Every week

**Source health.** Is every board and careers page working? Look for `degraded` / `broken`. Weekly.

```sh
uv run jobradar sources
```

**Overview.** Postings, jobs, the Claude queue and this month's spend in one screen. Weekly.

```sh
uv run jobradar status
```

**Spend this month.** BrightData requests and Firecrawl credits used against your caps in `config.yaml`, plus the
live accounts: BrightData balance, how long it lasts and free requests left, Firecrawl plan credits left, the month's
projection and expected bill. The Usage page in the dashboard shows the same. Weekly.

```sh
uv run jobradar usage
```

**Fix careers pages that need a scraper.** The recipe agent (Opus) learns or repairs up to 5 pages, about
$0.05–0.20 each. Weekly, or when `sources` shows `needs_learning` / `broken`.

```sh
uv run jobradar learn --limit 5
```

**Send today's digest now.** The digest normally goes out at 18:00.

```sh
uv run jobradar notify digest --force
```

## Every month

**Monthly discovery.** Promotes companies seen on the boards, finds their careers pages and ATS boards, and
re-checks companies that had no jobs page. The scheduler does this on the 1st; run it by hand if you want it
sooner.

```sh
uv run jobradar discover --monthly
```

**Check more companies from the seed list.** About 2–3 proxy requests per company. Monthly, until every seed
company is covered.

```sh
uv run jobradar discover --limit 30
```

**Import companies from the public lists.** Adds new companies from itjobscroatia.com/companies, the ICTbusiness
top 100 and the WHOISWHOINIT top 1000 (firms with 15+ employees), then finds their careers pages. Already-known
companies are skipped. Monthly discovery re-checks itjobscroatia on its own, so you rarely need this.

```sh
uv run jobradar discover --import-lists
```

**Companies seen on boards but not yet tracked.** Ideas for companies to add. Monthly.

```sh
uv run jobradar companies --status harvested
```

**Back up the database now.** The background job already does this weekly (newest 8 kept, in `data/backups`
unless `backup.dir` in `config.yaml` points elsewhere). Run it by hand before risky changes. Safe while the app runs.
The folder also holds a copy of `.env` (the keys aren't in the database), refreshed within a tick of any change: on a
new machine, copy it back into the project folder.

```sh
uv run jobradar backup
```

**Restore a backup.** Stop `jobradar serve` first. Replace the file name with one from your backup folder; the
current database is saved next to it before it's replaced.

```sh
uv run jobradar restore data/backups/jobradar-2026-11-16_120049.db.gz
```

## Now and then

**Track one specific company.** Finds its careers page or ATS. Replace the name; it must be in the
companies list or `data/seed_companies.yaml`.

```sh
uv run jobradar discover --company "Infinum"
```

**All companies and how each one is tracked.**

```sh
uv run jobradar companies
```

**Repair one careers page.** Replace the key with one from `jobradar sources`.

```sh
uv run jobradar learn -s careers:rimac-technology.com
```

**Test a board without saving anything.** Fetches and parses only; useful when a source looks broken.

```sh
uv run jobradar run -s mojposao:it --dry-run
```

**Check that everything is configured.** Keys, Claude login, SMTP. Run it when something seems off.

```sh
uv run jobradar doctor
```

**Same, plus a test email.**

```sh
uv run jobradar doctor --email
```

**Show what Claude knows about you.** Your profile as Claude sees it.

```sh
uv run jobradar profile show
```

**Re-send the "already open jobs" email.** The one-time baseline digest.

```sh
uv run jobradar notify baseline --force
```

**See what the background job did** (option A). The last lines of its log.

```sh
tail -n 60 data/launchd.log
```

## After you change something

**After editing `profile.yaml` `mode`** (switching between Croatia-only and remote EU): enables or disables
the remote sources.

```sh
uv run jobradar init
```

**After pulling new code.** Installs dependencies, upgrades the database and syncs sources.

```sh
git pull && uv sync && uv run jobradar init
```

**Run the tests.** Offline, free. After changing code.

```sh
uv run pytest -q
```

## Setup (once)

**Install the background job (option A, macOS).** A LaunchAgent that runs one tick every 20 minutes while
you're logged in and catches up after sleep. It's a one-time setup: it survives reboots and code updates. Redo it
only on a new machine or if you move the `job-radar` folder.

```sh
sed "s#__REPO__#$PWD#g; s#__UV__#$(which uv)#g" deploy/com.jobradar.tick.plist > ~/Library/LaunchAgents/com.jobradar.tick.plist && launchctl load ~/Library/LaunchAgents/com.jobradar.tick.plist
```

**Uninstall the background job.**

```sh
launchctl unload ~/Library/LaunchAgents/com.jobradar.tick.plist && rm ~/Library/LaunchAgents/com.jobradar.tick.plist
```

**Install dependencies** (fresh clone).

```sh
uv sync
```

**Create your settings files** (fresh clone), then fill in `.env`.

```sh
cp .env.example .env && cp config.example.yaml config.yaml
```

**Draft your profile from your CV** (a `.tex`, `.md` or `.txt` file), then review `profile.yaml`.

```sh
uv run jobradar profile import ~/cv.txt
```

**Create the database and sources** (fresh clone, after filling in `.env`).

```sh
uv run jobradar init
```
