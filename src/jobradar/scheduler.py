"""The scheduler tick: everything the app does on its own, in priority order.

`tick()` is idempotent and safe to call from APScheduler (inside `jobradar serve`), from cron/launchd
(`jobradar tick`), or by hand. A file lock prevents two ticks from overlapping across processes.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from jobradar.settings import config, data_dir
from jobradar.util import parse_dt, utcnow

log = logging.getLogger(__name__)


def tick_lock():
    """The tick's lock: `with tick_lock() as got:`; False when another tick (or a restore) holds it."""
    return file_lock("tick.lock")


@contextmanager
def file_lock(name: str):
    """Non-blocking cross-process lock on data/<name> (fcntl on macOS/Linux, msvcrt on Windows). Yields False if
    already held."""
    fh = open(data_dir() / name, "a+")  # noqa: SIM115 - closed in finally
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def _local_now() -> datetime:
    return datetime.now(ZoneInfo(config().schedule.timezone))


def tick(*, max_sources: int = 12, use_claude: bool = True, notify: bool = True) -> dict:
    from jobradar.db.session import session_scope
    from jobradar.pipeline import notify as notifier
    from jobradar.pipeline.ingest import due_sources, run_source
    from jobradar.pipeline.notify import get_state, set_state

    report: dict = {"sources": [], "claude": None, "notified": {}}
    with tick_lock() as got:
        if not got:
            report["skipped"] = "another tick is running"
            return report

        # 1. scrape whatever is due (highest priority first)
        for sid in due_sources(limit=max_sources):
            try:
                st = run_source(sid)
                report["sources"].append((st.source_key, st.status, st.new, st.closed, st.requests))
            except Exception as e:  # noqa: BLE001 - one source must never stop the tick
                log.exception("source %s crashed", sid)
                report["sources"].append((str(sid), f"crash: {e}", 0, 0, 0))

        # Every step below is guarded: one failing step must never stop the ones after it (until 2026-12-25 the
        # emails, the market step and monthly discovery weren't: a job title with a line break, or an expired Claude
        # login on discovery day, would have stopped publishing and backups on every tick).

        # 2. recipe learning / repairs (phase 2) — bounded by the daily agent-session cap
        try:
            from jobradar.careers.learn import process_learning_queue

            report["learned"] = process_learning_queue(max_sessions=2) if use_claude else None
        except Exception:  # noqa: BLE001
            log.exception("recipe learning failed")

        # 3. Claude triage + rating
        if use_claude:
            try:
                from jobradar.pipeline.llm_queue import drain

                report["claude"] = drain(max_triage_batches=6, max_rating_batches=4)
            except Exception:  # noqa: BLE001
                log.exception("Claude triage/rating failed")
            # cover letters for the strong matches, before their alert goes out (so it can carry them)
            try:
                from jobradar.cover_letters import process_queue

                report["letters"] = process_queue(max_letters=3)
            except Exception:  # noqa: BLE001 - a cover-letter problem must never stop the tick
                log.exception("cover letters failed")

        # 4. notifications
        if notify:
            try:
                report["notified"]["instant"] = notifier.send_instant_alerts()
            except Exception:  # noqa: BLE001
                log.exception("instant alerts failed")
            try:
                report["notified"]["baseline"] = notifier.send_baseline_digest()
            except Exception:  # noqa: BLE001
                log.exception("baseline digest failed")
            try:
                sched = config().schedule
                now_local = _local_now()
                with session_scope() as s:
                    last = parse_dt(get_state(s, "digest").get("last_at"))
                due = last is None or (utcnow() - last).total_seconds() > 20 * 3600
                if now_local.hour >= sched.digest_hour and due:
                    report["notified"]["digest"] = notifier.send_daily_digest()
            except Exception:  # noqa: BLE001
                log.exception("daily digest failed")
            try:  # letters written after their job's email went out arrive in their own email
                report["notified"]["letters"] = notifier.send_letter_emails()
            except Exception:  # noqa: BLE001
                log.exception("cover-letter emails failed")
            try:  # BrightData/Firecrawl limits reached within a few days at the recent pace (checked every 6 h)
                report["notified"]["limits"] = notifier.send_provider_alerts()
            except Exception:  # noqa: BLE001
                log.exception("provider limit alerts failed")

        # 4b. companies imported from lists: a little triage and a few careers-page lookups per tick (paced per day)
        try:
            from jobradar.discovery.triage import work_backlog

            if (backlog := work_backlog(use_claude=use_claude)) is not None:
                report["backlog"] = backlog
        except Exception:  # noqa: BLE001 - discovery must never stop the tick
            log.exception("discovery backlog failed")

        # 5. housekeeping (market snapshots, weekly email, monthly discovery) — phases 3/4
        try:
            from jobradar.market import maybe_snapshot_and_report

            report["market"] = maybe_snapshot_and_report(_local_now())
        except Exception:  # noqa: BLE001
            log.exception("market snapshot/report failed")
        try:  # not marked done when it fails: tried again on the next tick
            from jobradar.discovery.monthly import maybe_run_monthly_discovery

            report["discovery"] = maybe_run_monthly_discovery(_local_now(), use_claude=use_claude)
        except Exception:  # noqa: BLE001
            log.exception("monthly discovery failed")
        try:  # every 3 weeks at night: firms new in the court register become candidates for the backlog above
            from jobradar.discovery.sudreg import maybe_import_register

            if (reg := maybe_import_register(_local_now())) is not None:
                report["register"] = reg
        except Exception:  # noqa: BLE001 - discovery must never stop the tick
            log.exception("court register import failed")
        try:
            from jobradar.backup import maybe_backup, save_env

            if (path := maybe_backup()) is not None:
                report["backup"] = str(path)
            elif (env_copy := save_env()) is not None:  # a backup copies .env itself
                report["env_copy"] = str(env_copy)
        except Exception:  # noqa: BLE001 - a failed backup must never stop the tick
            log.exception("database backup failed")

        with session_scope() as s:
            set_state(s, "last_tick", {"at": utcnow().isoformat()})
    return report


def start_background_scheduler():
    """APScheduler in-process: one tick every `tick_minutes`; a missed tick (laptop asleep) runs once on wake."""
    from apscheduler.schedulers.background import BackgroundScheduler

    sched = BackgroundScheduler(timezone=config().schedule.timezone)
    sched.add_job(
        tick, "interval", minutes=config().schedule.tick_minutes, id="tick", next_run_time=datetime.now(),
        coalesce=True, max_instances=1, misfire_grace_time=24 * 3600,
    )
    sched.start()
    return sched
