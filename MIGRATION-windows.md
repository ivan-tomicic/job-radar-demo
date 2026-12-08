# Moving Job Radar from the Mac to Windows 11

A one-time checklist. Work through it top to bottom: part 1 on the Mac, part 2 on Windows. Plan about 45 minutes.

**What comes with git:** all the code, `profile.yaml` (your CV and preferences) and `config.yaml` (caps, schedule).

**What you carry over by hand:**
- **The database.** It holds every job, rating, email history, tracked company, learned careers-page recipe and the
  month's usage counts. The Windows machine continues exactly where the Mac stops: no repeated emails, no
  re-discovery, no re-learning.
- **`.env`.** Your keys: Bright Data (Admin rights), Firecrawl and the Gmail app password. Move it on a USB stick or
  through a password manager. Don't email it, don't upload it anywhere, never commit it.

**What you don't need:** `.venv`, `data/cache`, logs. Windows rebuilds them.

> Tested end to end in November 2026 (Mac → Windows 11). The checks in steps 10–13 catch problems early; if one
> fails, paste the error to Claude Code.

---

## Part 1: on the Mac

Run these from the `job-radar` folder (PyCharm's terminal, or the ▶ buttons).

### 1. Push everything to GitHub

**Check nothing is left uncommitted.** It should say "nothing to commit, working tree clean". If not, commit first.

```sh
git status
```

**Push.**

```sh
git push
```

### 2. Stop the background job for good

Otherwise both machines scrape and email you the same jobs, and the database would keep changing while you copy
it. This also removes the job from login, so it doesn't come back after a restart. The Mac's database stays
untouched as a fallback (see step 16).

```sh
launchctl unload ~/Library/LaunchAgents/com.jobradar.tick.plist && rm ~/Library/LaunchAgents/com.jobradar.tick.plist
```

**Check it's gone.** This should print nothing.

```sh
launchctl list | grep jobradar
```

If the dashboard (`jobradar serve`) is running anywhere, stop it with Ctrl+C.

### 3. Take a final backup

A consistent snapshot of the database in one ~2 MB file. Use it rather than copying `data/jobradar.db` itself: in
SQLite's WAL mode the newest changes can sit in a separate `jobradar.db-wal` file that a plain copy misses.

```sh
uv run jobradar backup
```

It prints the file it wrote, like `data/backups/jobradar-2026-11-20_183000.db.gz`. That's the one to carry over.

### 4. Copy the two files

Copy the backup from step 3 and `.env` onto your USB stick (or into your password manager, for `.env`).

**Open the folder in Finder.** `.env` is hidden: press Cmd+Shift+. (period) in Finder to show hidden files.

```sh
open .
```

---

## Part 2: on Windows 11

Use PowerShell: PyCharm's terminal on Windows is PowerShell, so the ▶ buttons work there too. Don't open it "as
administrator" unless a step says so.

### 5. Install the tools

**Git.** Needed to clone the repo; Claude Code also uses it on Windows.

```shell
winget install --id Git.Git -e
```

**uv.** Installs the right Python version by itself later.

```shell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

**Claude Code (native installer).** Job Radar talks to Claude through it. Use this installer, not npm: the Claude
library Job Radar uses refuses the npm version on Windows.

```shell
irm https://claude.ai/install.ps1 | iex
```

**Close and reopen the terminal** (or restart PyCharm) so `git`, `uv` and `claude` are found.

### 6. Log in to Claude Code

Log in with the account Job Radar should use: its ratings and learning count against that account's plan. Then
type `/exit`.

```shell
claude
```

### 7. Get the code

In PyCharm: **File → New → Project from Version Control** (or **Clone Repository** on the welcome screen), paste
the URL below, and choose where to put it. PyCharm asks you to sign in to GitHub in the browser; the repo is
private.

```text
https://github.com/ivan-tomicic/job-radar-demo.git
```

PyCharm opens the project. Run everything below from its terminal, which starts in the `job-radar` folder.

**Set your name and email for commits** (once per machine). Replace the placeholders.

```shell
git config --global user.name "Your Name"
```

```shell
git config --global user.email "you@example.com"
```

### 8. Install the dependencies

```shell
uv sync
```

If PyCharm asks for a Python interpreter, pick the existing environment `.venv\Scripts\python.exe` in the project.

### 9. Put the two files in place

**`.env`:** copy it into the `job-radar` folder, next to `pyproject.toml`. If Windows renames it to `.env.txt`,
rename it back to exactly `.env`.

**The database:** restore it from the backup file. Use your file's actual path and name, then answer `y`. This
creates `data\jobradar.db`.

```shell
uv run jobradar restore "D:\jobradar-2026-11-20_183000.db.gz"
```

Type the `y` yourself. If a script or Claude Code runs this step, pipe the answer in from Git Bash instead
(`printf 'y\n' | uv run jobradar restore …`): in some PowerShell setups, Claude Code's included, piped text starts
with an invisible byte-order mark, and the prompt rejects it as invalid input.

**Upgrade and sync.** Brings the database up to the current code (a no-op if nothing changed) and refreshes the
built-in sources. Safe to run any time.

```shell
uv run jobradar init
```

### 10. Check everything works

**Full check, including a test email.** You want a ✓ on every line:
- the database, showing the same job counts as on the Mac;
- your profile;
- a Bright Data request and your balance;
- Firecrawl credits;
- a Claude call;
- the test email arriving.

```shell
uv run jobradar doctor --email
```

**Compare with the Mac.** Open postings, jobs, rated jobs and the queue should match what the Mac last showed.

```shell
uv run jobradar status
```

### 11. Run one cycle by hand

Does one round of the background work: scrapes what's due, runs Claude, sends any due emails. It takes a few
minutes. The first runs catch up on sources that came due during the move; that's normal.

```shell
uv run jobradar tick
```

### 12. Install the background job

Runs that same cycle every 20 minutes at normal priority, catches up after sleep, survives restarts. By default it
runs hidden, even while you're logged out, and registering that needs administrator rights: open PowerShell **as
administrator** (right-click → Run as administrator), go to the `job-radar` folder and run the line below. From a
normal PowerShell it fails with "Access is denied". Reinstalling or uninstalling it later needs administrator rights
too.

```shell
powershell -ExecutionPolicy Bypass -File deploy\windows\install-task.ps1
```

### 13. Check the background job

**Start one run now** instead of waiting 20 minutes.

```shell
Start-ScheduledTask -TaskName JobRadarTick
```

**Check the result** after a minute or two. `LastTaskResult` 0 means it worked. 267009 means it's still running and
267011 that it hasn't run yet: check again shortly. 2147946720 means a scheduled start was skipped because the
previous run was still going, which is harmless.

```shell
Get-ScheduledTask -TaskName JobRadarTick | Get-ScheduledTaskInfo
```

**Read its log.**

```shell
Get-Content data\tick.log -Tail 60 -Encoding utf8
```

**If runs take many minutes, or the log shows `Control request timeout: initialize`:** Windows is short on memory;
it's not a login problem. Check Task Manager → Memory, close whatever is hogging it, then start a run again. (The
first Windows run hit this with Notion using 9 GB. The task now runs at normal priority, which copes with a busy
machine far better than Task Scheduler's default, and `-Interactive` below doesn't help with this.)

**If the log shows Claude login errors, or `LastTaskResult` is another number and the log is empty:** the hidden
mode can't use your login on this machine. Reinstall in "only while I'm logged in" mode, then repeat this step:

```shell
powershell -ExecutionPolicy Bypass -File deploy\windows\install-task.ps1 -Interactive
```

### 14. Open the dashboard

The background job does the work; this just shows it.

```shell
uv run jobradar serve --no-scheduler --open
```

To keep the dashboard running and reach it from your other devices over Tailscale, install it as a service instead:
see "Dashboard over Tailscale" in [COMMANDS-windows.md](COMMANDS-windows.md).

### 15. Optional: weekly backups to Google Drive

The background job already writes a weekly backup to `data\backups`. To also keep copies off this machine, let
Google Drive for desktop sync that folder. Nothing in Job Radar changes: the hidden job keeps writing locally, and
Drive uploads whenever it runs.

1. Install **Google Drive for desktop** (it asks for administrator rights), then sign in when it opens.

```shell
winget install --id Google.GoogleDrive -e
```

2. Click the Drive icon in the taskbar tray → gear → **Preferences** → **My Laptop** → **Add folder**, pick
   `job-radar\data\backups`, choose **Sync with Google Drive**, then **Done** and **Save**. Leave **My Drive** on
   **Stream files**: "Mirror files" would download your whole Drive to this PC, and the backups don't need it.

**Test it.** Within a minute the new file shows up in Google Drive in the browser, under **Computers** in the left
sidebar → your computer → **backups**. The sync works both ways: when the app prunes an old backup (it keeps the
newest 8), Drive moves it to its trash too.

```shell
uv run jobradar backup
```

### 16. After a few days: tidy up the Mac

Once Windows has run for a few days (emails arriving, `LastTaskResult` 0), delete the Mac's `.env`: it holds your
keys. You can delete the whole `job-radar` folder on the Mac too.

**If you need to go back to the Mac instead:**
1. Take a backup on Windows and restore it on the Mac. Windows has the newer data.
2. Uninstall the Windows job with `deploy\windows\uninstall-task.ps1`, from PowerShell opened as administrator.
3. Reinstall the Mac's background job (the install command in [COMMANDS.md](COMMANDS.md)).

Only ever run the background job on one machine at a time.

---

## Day to day on Windows

Every `uv run jobradar …` command in [COMMANDS.md](COMMANDS.md) works unchanged. The few that differ (backup log,
updating after `git pull`) are in [COMMANDS-windows.md](COMMANDS-windows.md).
