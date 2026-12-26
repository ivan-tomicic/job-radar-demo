from __future__ import annotations

from test_ingest import _make_source

from jobradar import backup
from jobradar.db.models import Source


def test_backup_and_restore_roundtrip(db, tmp_path):
    sid = _make_source(db, key="fake:bk")
    out = backup.backup_db(tmp_path / "backups")
    assert out.name.startswith("jobradar-") and out.name.endswith(".db.gz")
    with db.session_scope() as s:
        s.get(Source, sid).name = "changed after the backup"
    saved = backup.restore_db(out)
    with db.session_scope() as s:
        assert s.get(Source, sid).name == "fake:bk"
    assert saved.exists(), "the database being replaced is saved first"


def test_backup_keeps_newest_and_runs_weekly(db, tmp_path):
    import time

    for _ in range(3):
        backup.backup_db(tmp_path / "b", keep=2)
        time.sleep(1.05)  # names have one-second resolution
    assert len(list((tmp_path / "b").glob("jobradar-*.db.gz"))) == 2
    assert backup.maybe_backup() is not None, "first automatic backup (default folder: data/backups)"
    assert backup.maybe_backup() is None, "the next one waits backup.every_days"
    assert list(backup.backup_dir().glob("jobradar-*.db.gz"))


def test_env_is_kept_in_the_backup_folder(db, tmp_path, monkeypatch):
    dest = tmp_path / "b"
    assert backup.save_env(dest) is None, "no .env, nothing to copy"
    secrets = tmp_path / "secrets.env"
    secrets.write_text("FIRECRAWL_API_KEY=one\n", encoding="utf-8")
    monkeypatch.setenv("JOBRADAR_ENV_FILE", str(secrets))
    backup.backup_db(dest)
    assert (dest / ".env").read_text(encoding="utf-8") == "FIRECRAWL_API_KEY=one\n", "every backup copies it"
    assert backup.save_env(dest) is None, "unchanged: not written again"
    secrets.write_text("FIRECRAWL_API_KEY=two\n", encoding="utf-8")
    assert backup.save_env(dest) == dest / ".env"
    assert (dest / ".env").read_text(encoding="utf-8") == "FIRECRAWL_API_KEY=two\n"
    backup.backup_db(dest, keep=1)
    assert (dest / ".env").exists(), "pruning old backups leaves it alone"


def test_restore_on_a_new_machine_creates_the_database(db, tmp_path, monkeypatch):
    from jobradar import settings

    out = backup.backup_db(tmp_path / "b")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/fresh/jobradar.db")
    settings.reset_caches()
    (tmp_path / "fresh").mkdir()
    assert backup.restore_db(out) is None, "nothing to save first"
    assert (tmp_path / "fresh" / "jobradar.db").stat().st_size > 0


def test_utf8_stdio_lets_a_cp1252_log_take_croatian_text():
    import io
    import os

    from jobradar.cli import utf8_stdio

    raw = io.BytesIO()
    log = io.TextIOWrapper(raw, encoding="cp1252")  # what Windows gives redirected output
    utf8_stdio(log)
    log.write("Končar — Zagreb → đ\n")
    log.flush()
    assert raw.getvalue().decode("utf-8") == "Končar — Zagreb → đ" + os.linesep  # text mode writes \r\n on Windows
