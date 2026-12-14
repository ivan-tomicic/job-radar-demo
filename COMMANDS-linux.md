# Job Radar on Linux

Everything in [COMMANDS.md](COMMANDS.md) works unchanged on Linux (bash/zsh) **except the background job**, which
uses a systemd user timer instead of the macOS LaunchAgent, and its log, which goes to the journal. This file
covers those parts plus first-time setup.

> These steps follow systemd's and the tools' documented behaviour but haven't been run on a Linux machine yet
> (the macOS setup is the tested one). If a step fails, the log commands below show why.

---

## Moving from another machine (do this first)

**Turn off the background job on the old machine.** Otherwise both machines scrape and email you the same jobs:
each one has its own database. (On a Mac: the uninstall line under *Setup* in COMMANDS.md.)

**Bring your private files.** None of them are in git: copy `.env`, `profile.yaml`, `config.yaml` and your
`cover_letter_examples/` from the old machine's `job-radar` folder, and bring the database as a backup. The
database keeps your history, statuses and learned careers-page recipes. Take a fresh `uv run jobradar backup` on
the old machine, then on the new one run `uv run jobradar restore <that file>` after step 7 below. Skip steps 5–6
then. Don't copy `.venv` or `data/cache`.

## First-time setup (once per machine)

The same steps as *Setup, step by step* in the [README](README.md), which explains what to put in `.env` and
`profile.yaml`.

**1. Install uv.** Then open a new terminal (or restart PyCharm) so `uv` is on the PATH.

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

**2. Install Claude Code and log in.** Run `claude` once, log in, then `/exit`. Job Radar uses this login. Skip
the login if you'll set `ANTHROPIC_API_KEY` instead.

```sh
curl -fsSL https://claude.ai/install.sh | bash
```

```sh
claude
```

**3. Get the code.** Then open the `job-radar` folder in PyCharm (or `cd job-radar`).

```sh
git clone https://github.com/ivan-tomicic/job-radar-demo.git job-radar
```

**4. Install dependencies.** uv also installs the right Python version.

```sh
uv sync
```

**5. Settings files.** Then fill in `.env` (BrightData, Firecrawl, Gmail). `config.yaml` works as copied.

```sh
cp .env.example .env && cp config.example.yaml config.yaml
```

**6. Your profile.** Point this at a text version of your CV (`.tex`, `.md` or `.txt`), then review
`profile.yaml`: add `full_name`, your dealbreakers and salary.

```sh
uv run jobradar profile import ~/cv.txt
```

**7. Create the database and sources.**

```sh
uv run jobradar init
```

**8. Check everything, including a test email.**

```sh
uv run jobradar doctor --email
```

**9. First run and company discovery.** The baseline scrape, Claude's first ratings, and careers pages for the
seeded companies (see steps 6–7 in the README). Then install the background job below.

```sh
uv run jobradar run && uv run jobradar claude && uv run jobradar discover --limit 30
```

## Background job (systemd user timer)

A tick every 20 minutes (at :00, :20 and :40); a run missed during sleep or shutdown happens on wake. It's a
one-time setup per machine: it survives reboots, and pulling new code doesn't need a reinstall. Redo it only if
you move the `job-radar` folder or reinstall uv elsewhere.

**Install the background job.** Run it from the `job-radar` folder.

```sh
mkdir -p ~/.config/systemd/user && sed "s#__REPO__#$PWD#g; s#__UV__#$(which uv)#g" deploy/linux/jobradar-tick.service > ~/.config/systemd/user/jobradar-tick.service && cp deploy/linux/jobradar-tick.timer ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now jobradar-tick.timer
```

**Keep it running while you're logged out** (optional; also starts it at boot without logging in).

```sh
loginctl enable-linger "$USER"
```

**Is it scheduled?** Shows the next and last run.

```sh
systemctl --user list-timers jobradar-tick.timer
```

**See what it did.** The last lines of its log. Use this instead of `tail -n 60 data/launchd.log` in COMMANDS.md.

```sh
journalctl --user -u jobradar-tick.service -n 60 --no-pager
```

**Run a tick right now.**

```sh
systemctl --user start jobradar-tick.service
```

**Uninstall the background job.**

```sh
systemctl --user disable --now jobradar-tick.timer && rm ~/.config/systemd/user/jobradar-tick.service ~/.config/systemd/user/jobradar-tick.timer && systemctl --user daemon-reload
```

With the background job installed, open the dashboard with `uv run jobradar serve --no-scheduler --open` (option A
in COMMANDS.md).

## No systemd? (minimal distros, WSL without systemd)

**Install as a cron job instead.** Runs every 20 minutes; output goes to `data/tick.log`. Cron doesn't catch up
missed runs after sleep; the next one simply runs on schedule.

```sh
(crontab -l 2>/dev/null; echo "*/20 * * * * cd $PWD && $(which uv) run --quiet jobradar tick >> data/tick.log 2>&1") | crontab -
```

**Cron job log.**

```sh
tail -n 60 data/tick.log
```

**Remove the cron job.**

```sh
crontab -l | grep -v 'jobradar tick' | crontab -
```
