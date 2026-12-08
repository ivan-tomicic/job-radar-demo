# Job Radar on Linux

Everything in [COMMANDS.md](COMMANDS.md) works unchanged on Linux (bash/zsh) **except the background job**, which
uses a systemd user timer instead of the macOS LaunchAgent, and its log, which goes to the journal. This file
covers those parts plus first-time setup.

> These steps follow systemd's and the tools' documented behaviour but haven't been run on a Linux machine yet
> (the macOS setup is the tested one). If a step fails, the log commands below show why.

---

## Moving from another machine (do this first)

**Turn off the background job on the old machine.** Otherwise both machines scrape and email you the same jobs:
each one has its own database. On the Mac, run this there:

```sh
launchctl unload ~/Library/LaunchAgents/com.jobradar.tick.plist && rm ~/Library/LaunchAgents/com.jobradar.tick.plist
```

**Bring your private files.** `profile.yaml` and `config.yaml` come with git; these two don't. Copy `.env` and the
database from the old machine's `job-radar` folder. The database keeps your history, statuses and learned
careers-page recipes. Take a fresh `uv run jobradar backup` on the old machine, then on the new one run
`uv run jobradar restore <that file>` after step 7 below. Don't copy `.venv` or `data/cache`.

## First-time setup (once per machine)

**1. Install uv.** Then open a new terminal (or restart PyCharm) so `uv` is on the PATH.

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

**2. Install Claude Code and log in.** Run `claude` once, log in, then `/exit`. Job Radar uses this login.

```sh
curl -fsSL https://claude.ai/install.sh | bash
```

```sh
claude
```

**3. Get the code.** Needs this machine's SSH key on your GitHub account. Then open the folder in PyCharm.

```sh
git clone git@github.com:ivan-tomicic/job-radar-demo.git
```

**4. Install dependencies.** uv also installs the right Python version.

```sh
uv sync
```

**5. Config files.** Skip this if you copied your files. Then fill in `.env`.

```sh
cp .env.example .env
```

**6. Your profile.** Skip this: `profile.yaml` comes with the repo. Only for a fresh profile from a new CV.

```sh
uv run jobradar profile import ~/cv.tex
```

**7. Create the database and sources.**

```sh
uv run jobradar init
```

**8. Check everything, including a test email.**

```sh
uv run jobradar doctor --email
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
