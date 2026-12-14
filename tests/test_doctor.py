from __future__ import annotations

from rich.console import Console

from jobradar.doctor import run_doctor


def _doctor_output() -> str:
    console = Console(record=True, width=400)
    run_doctor(console, check_claude=False, live_fetch=False)
    return console.export_text()


def test_doctor_flags_a_missing_profile_instead_of_using_the_placeholder(db, tmp_path):
    out = _doctor_output()
    assert "✗ profile: no " in out and "placeholder" in out

    (tmp_path / "profile.yaml").write_text("name: Ana\ncv_markdown: '# Ana — Backend developer'\n", encoding="utf-8")
    out = _doctor_output()
    assert "✓ profile 'Ana'" in out and "placeholder" not in out
