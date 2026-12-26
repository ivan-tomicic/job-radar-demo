"""Database backups: a consistent copy taken while the app keeps running, gzipped, oldest ones pruned.

A plain file copy of a SQLite database in WAL mode can miss recent writes (they live in the -wal file) or catch it
mid-write. SQLite's online backup API copies a consistent snapshot instead, and is also used for restoring.
"""

from __future__ import annotations

import gzip
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from jobradar.settings import config, data_dir, env, env_file
from jobradar.util import parse_dt, utcnow

PREFIX = "jobradar-"


def sqlite_path() -> Path:
    url = env().database_url
    if not url.startswith("sqlite:///"):
        raise RuntimeError("Backups cover the default SQLite database. For Postgres, use pg_dump.")
    return Path(url.removeprefix("sqlite:///"))


def backup_dir() -> Path:
    d = config().backup.dir
    return Path(d).expanduser() if d else data_dir() / "backups"


def _copy(src: Path, dst: Path) -> None:
    with closing(sqlite3.connect(src)) as s, closing(sqlite3.connect(dst)) as d:
        s.backup(d)


def backup_db(dest: Path | None = None, keep: int | None = None) -> Path:
    """Write `jobradar-<timestamp>.db.gz` into `dest` (default: backup.dir) and keep only the newest `keep`."""
    dest = Path(dest).expanduser() if dest else backup_dir()
    dest.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    # The raw copy stays local and the archive appears under its final name only when complete, so a synced folder
    # (Google Drive, iCloud) never uploads half-written or temporary files.
    tmp = data_dir() / f".{PREFIX}{stamp}.db.tmp"
    partial = dest / f".{PREFIX}{stamp}.db.gz.partial"
    out = dest / f"{PREFIX}{stamp}.db.gz"
    try:
        _copy(sqlite_path(), tmp)
        with open(tmp, "rb") as f, gzip.open(partial, "wb", compresslevel=6) as g:
            shutil.copyfileobj(f, g)
        partial.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
        partial.unlink(missing_ok=True)
    keep = config().backup.keep if keep is None else keep
    if keep > 0:
        for old in sorted(dest.glob(f"{PREFIX}*.db.gz"))[:-keep]:
            old.unlink()
    save_env(dest)
    return out


def save_env(dest: Path | None = None) -> Path | None:
    """Keep a copy of .env in the backup folder: its keys and passwords aren't in the database.

    Called by every backup and every tick, and writes only when .env changed, so a synced backup folder (Google Drive)
    always holds the current one. Returns the copy when it wrote one.
    """
    src = env_file()
    if not src.is_file():
        return None
    dest = Path(dest).expanduser() if dest else backup_dir()
    out = dest / ".env"
    data = src.read_bytes()
    if out.is_file() and out.read_bytes() == data:
        return None
    dest.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    return out


def maybe_backup() -> Path | None:
    """Called by every tick: back up when the last automatic backup is older than backup.every_days (0 = off)."""
    from jobradar.db.session import session_scope
    from jobradar.pipeline.notify import get_state, set_state

    every = config().backup.every_days
    if every <= 0:
        return None
    with session_scope() as s:
        last = parse_dt(get_state(s, "backup").get("at"))
    if last is not None and utcnow() - last < timedelta(days=every):
        return None
    path = backup_db()
    with session_scope() as s:
        set_state(s, "backup", {"at": utcnow().isoformat(), "path": str(path)})
    return path


def restore_db(backup: Path) -> Path | None:
    """Replace the database's contents with a backup (.db.gz or .db), or create it on a new machine.

    Returns where the previous database was saved (None if there was none).

    The caller must make sure nothing else is writing (hold the tick lock, stop `jobradar serve`).
    """
    live = sqlite_path()
    saved = live.with_name(f"{live.stem}-before-restore-{datetime.now():%Y-%m-%d_%H%M%S}.db")
    tmp = live.with_name(f".{live.stem}-restore.tmp")
    try:
        if str(backup).endswith(".gz"):
            with gzip.open(backup, "rb") as g, open(tmp, "wb") as f:
                shutil.copyfileobj(g, f)
        else:
            shutil.copyfile(backup, tmp)
        with closing(sqlite3.connect(tmp)) as c:
            check = c.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise RuntimeError(f"{backup} is not a healthy database: {check}")
        had_db = live.exists()
        if had_db:
            _copy(live, saved)
        _copy(tmp, live)
    finally:
        tmp.unlink(missing_ok=True)
    return saved if had_db else None
