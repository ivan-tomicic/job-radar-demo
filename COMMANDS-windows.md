# Job Radar on Windows

Every `uv run jobradar …` command in [COMMANDS.md](COMMANDS.md) works unchanged on Windows: click ▶ there as
usual. This file covers what's different: first-time setup, the background job, and the few commands written for
macOS/Linux shells.

PyCharm runs these ▶ commands in its terminal, which is PowerShell on Windows. If a ▶ doesn't appear, paste the
line into the terminal.

> Tested on Windows 11 in November 2026. If a step fails, the log commands below show why.

---

## First-time setup (once per machine)

The same steps as *Setup, step by step* in the [README](README.md), with the Windows commands. The README explains
what to put in `.env` and `profile.yaml`.

**1. Install Git.**

```shell
winget install --id Git.Git -e
```

**2. Install uv.** It installs the right Python version by itself later.

```shell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

**3. Install Claude Code.** Use this native installer, not npm: the Claude library Job Radar uses refuses the npm
version on Windows. Then close and reopen the terminal (or restart PyCharm) so `git`, `uv` and `claude` are found.

```shell
irm https://claude.ai/install.ps1 | iex
```

**4. Log in to Claude Code.** Log in in the browser with the account Job Radar should use (its ratings count
against that plan), then type `/exit`. Skip this if you'll set `ANTHROPIC_API_KEY` instead.

```shell
claude
```

**5. Get the code.** Then open the `job-radar` folder as a PyCharm project (or `cd job-radar`) and run the rest
from there.

```shell
git clone https://github.com/ivan-tomicic/job-radar-demo.git job-radar
```

**6. Install dependencies.** If PyCharm asks for a Python interpreter, pick the existing `.venv\Scripts\python.exe`.

```shell
uv sync
```

**7. Settings files.** Then fill in `.env` (BrightData, Firecrawl, Gmail). `config.yaml` works as copied.

```shell
Copy-Item .env.example .env; Copy-Item config.example.yaml config.yaml
```

**8. Your profile.** Point this at a text version of your CV (`.tex`, `.md` or `.txt`), then review
`profile.yaml`: add `full_name`, your dealbreakers and salary.

```shell
uv run jobradar profile import C:\path\to\cv.txt
```

**9. Create the database and sources.**

```shell
uv run jobradar init
```

**10. Check everything, including a test email.**

```shell
uv run jobradar doctor --email
```

**11. First run and company discovery.** The baseline scrape, Claude's first ratings, and careers pages for the
seeded companies (see steps 6–7 in the README).

```shell
uv run jobradar run; uv run jobradar claude; uv run jobradar discover --limit 30
```

Then install the background job below.

## Background job (Task Scheduler)

The Windows equivalent of the macOS LaunchAgent. It runs a tick every 20 minutes at normal priority, catches up
after sleep, runs on battery, and never starts twice at once. It's a one-time setup per machine: it survives reboots,
and pulling new code doesn't need a reinstall. Redo it only if you move the `job-radar` folder or reinstall uv
somewhere else.

**Install the background job.** Run it from PowerShell opened **as administrator**, in the `job-radar` folder: the
default hidden mode needs administrator rights to register, and a normal PowerShell gets "Access is denied".

```shell
powershell -ExecutionPolicy Bypass -File deploy\windows\install-task.ps1
```

**Is it running?** `LastTaskResult` 0 means the last tick succeeded; it also shows `NextRunTime`. 2147946720 only
means a start was skipped because the previous tick was still running.

```shell
Get-ScheduledTask -TaskName JobRadarTick | Get-ScheduledTaskInfo
```

**See what it did.** The last lines of its log.

```shell
Get-Content data\tick.log -Tail 60 -Encoding utf8
```

**Run a tick right now** instead of waiting.

```shell
Start-ScheduledTask -TaskName JobRadarTick
```

**If ticks take many minutes, or the log shows `Control request timeout: initialize`.** Windows is short on memory
(check Task Manager → Memory) and the Claude CLI can't start in time. Close whatever is hogging RAM; reinstalling
doesn't help.

**If the log shows Claude login errors.** The default mode runs hidden even while you're logged out, but it can't
use credentials tied to your login session. Reinstall in "only while logged in" mode (as administrator, since it
replaces the hidden task):

```shell
powershell -ExecutionPolicy Bypass -File deploy\windows\install-task.ps1 -Interactive
```

**Uninstall the background job.** As administrator, like the install.

```shell
powershell -ExecutionPolicy Bypass -File deploy\windows\uninstall-task.ps1
```

## Dashboard over Tailscale (Task Scheduler)

The dashboard as an always-on service, like the *arr apps: it starts at boot (no login needed) and restarts by
itself if it stops, and you open it from your phone or laptop on Tailscale at
`http://<this PC's Tailscale name>:8765` (the name is in the Tailscale app, or run `tailscale status`). It listens on
every network interface, but a firewall rule only lets in Tailscale addresses: your LAN and the internet can't reach
it. The dashboard has no login of its own, so anyone on your tailnet can use it. Scraping stays with the background
job above.

**Install the dashboard service.** One time, as administrator, in the `job-radar` folder.

```shell
powershell -ExecutionPolicy Bypass -File deploy\windows\install-web-task.ps1
```

**Without administrator rights**, add `-Interactive`: the dashboard then runs while you're logged in (with automatic
login, that's right after every restart), and the firewall rule is skipped. Tailscale's own firewall rule still lets
your tailnet in.

```shell
powershell -ExecutionPolicy Bypass -File deploy\windows\install-web-task.ps1 -Interactive
```

**Make email links open it.** In `.env`, point `BASE_URL` at the same address, e.g.
`BASE_URL=http://my-pc.tailXXXX.ts.net:8765` (the full MagicDNS name works on every device).

**Is it running?** Shows the process listening on port 8765.

```shell
Get-NetTCPConnection -LocalPort 8765 -State Listen
```

**Its log.**

```shell
Get-Content data\web.log -Tail 40 -Encoding utf8
```

**Load new code** (after a `git pull` or an edit): the dashboard exits and is back about 15 seconds later, also
with any changed dependencies installed. No administrator needed. (Stopping the `JobRadarWeb` task wouldn't do it:
that ends only its restart loop, and the dashboard process keeps running until the task's next start replaces it.)

```shell
powershell -ExecutionPolicy Bypass -File deploy\windows\restart-web.ps1
```

**Uninstall the dashboard service.** As administrator.

```shell
powershell -ExecutionPolicy Bypass -File deploy\windows\uninstall-web-task.ps1
```

Without the service, open the dashboard on this PC only with `uv run jobradar serve --no-scheduler --open` (option A
in COMMANDS.md).

## Cover letters

Every open job rated 8.0+ gets a cover letter from Opus, in English and in two versions: an email version (the body
of an application email) and a PDF letter. Its alert email carries both: the email version in the message, the PDF
(and the email version as .txt) attached. A letter finished after its job's alert went out comes in its own email.
Your own letters in `cover_letter_examples/` set the tone; every fact comes from the CV in `profile.yaml`, and a
second Opus pass checks each claim against it. Anything it can't confirm is listed under "Check before sending". On
the dashboard, each job page shows its letter, lets you edit it (the PDF follows your edits) or write a new one.

**Write letters now** for strong matches that don't have one yet (the background job does this on its own), and
email them.

```shell
uv run jobradar letters
```

**A letter for any job** (the id is in the dashboard URL or in `uv run jobradar jobs`), saved to a folder to look
at.

```shell
uv run jobradar letters --job 123 --out data\exports\letters
```

## Commands that differ on Windows

**After pulling new code.** Use this instead of the `git pull && …` line: `&&` doesn't work in Windows PowerShell
5.1.

```shell
git pull; if ($?) { uv sync }; if ($?) { uv run jobradar init }
```

Then run `deploy\windows\restart-web.ps1` so the dashboard runs the new code. If `uv sync` fails because a file is
in use (a `.pyd`), a running Job Radar process holds it, usually the dashboard: run `restart-web.ps1`, which
installs the new dependencies as the dashboard starts again, then `uv sync` once more to check (or close the Claude
Code session, whose MCP server also runs Job Radar).

**Background job log.** Use this instead of `tail -n 60 data/launchd.log`.

```shell
Get-Content data\tick.log -Tail 60 -Encoding utf8
```

**`restore` from a script.** Type the `y` at its prompt yourself. When a script or Claude Code runs it, pipe the answer
from Git Bash (`printf 'y\n' | uv run jobradar restore <file>`): in some PowerShell setups, Claude Code's included,
piped text starts with an invisible byte-order mark, and the prompt rejects it as invalid input.

## Alternative: WSL

If you prefer, run Job Radar inside WSL2 (Ubuntu) and follow [COMMANDS-linux.md](COMMANDS-linux.md) there. In that
case, enable systemd in WSL for the background timer, or use the cron variant described in that file.
