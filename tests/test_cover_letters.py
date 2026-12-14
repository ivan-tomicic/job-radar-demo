from __future__ import annotations

import pytest
import yaml
from sqlalchemy import select

from jobradar import cover_letters as cl
from jobradar.db.models import CoverLetter, JobCluster, LLMTask, Notification
from jobradar.pipeline import llm_queue, notify
from jobradar.settings import Profile, reset_caches
from test_llm_notify import _ingest_three, fake_claude_factory

LATEX = r"""\documentclass[a4paper]{letter}
\usepackage{hyperref}
\date{}
\begin{document}
\begin{letter}{}
\opening{Dear Hiring Team at Super,}

I'm excited to apply for the Backend Engineer role at Super. % a comment
My experience spans Python and Java --- and \textbf{PostgreSQL}.

Thank you for your time.

\vspace{1cm}
Sincerely,\\
Ana Kovačević
\end{letter}
\end{document}
"""

SENTENCE = "I build APIs with Python and FastAPI at Acme."  # 9 words
GOOD = {
    "greeting": "Dear Hiring Team at Acme,",
    "letter_paragraphs": [" ".join([SENTENCE] * 7)] * 5,  # 315 words
    "email_subject": "Application for Python Backend Developer",
    "email_paragraphs": [" ".join([SENTENCE] * 5)] * 3,  # 135 words
}
BAD = {**GOOD,
       "letter_paragraphs": [GOOD["letter_paragraphs"][0] + " I led a team of ten.", *GOOD["letter_paragraphs"][1:]],
       "email_paragraphs": [*GOOD["email_paragraphs"][:2], GOOD["email_paragraphs"][2] + " I can leverage Kafka.",
                            "Best regards,"]}


def _has_font() -> bool:
    try:
        cl.pdf_font()
        return True
    except RuntimeError:
        return False


@pytest.fixture
def letters_setup(db, tmp_path):
    """Profile + one example letter + config for the tests (the db fixture points the app at these paths)."""
    profile = Profile(name="Test", full_name="Test Person",
                      cv_markdown="# Test Person\n- Python/FastAPI developer at Acme (2024 – present)")
    (tmp_path / "profile.yaml").write_text(yaml.safe_dump(profile.model_dump(), allow_unicode=True), encoding="utf-8")
    examples = tmp_path / "examples"
    examples.mkdir()
    (examples / "mine.tex").write_text(LATEX, encoding="utf-8")

    def configure(**cover):
        cfg = {"cover_letters": {"examples_dir": str(examples), **cover}}
        (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
        reset_caches()

    configure()
    return configure


def letter_claude(calls: list, *, always_flag: bool = False):
    """Writer drafts BAD first; the checker flags its invented claim once (or forever), then the rewrite is GOOD."""
    def fake(**kw):
        calls.append(kw["kind"])
        if kw["kind"] == "cover_letter":
            assert kw["schema"] is cl.LETTER_SCHEMA and kw["model"] == "claude-opus-5-5"
            assert "Test Person" in kw["system"] and "Dear Hiring Team at Super," in kw["system"], "CV and example"
            assert "Acme" in kw["prompt"]
            return GOOD if "A review found these problems" in kw["prompt"] else BAD
        assert kw["kind"] == "cover_letter_check" and kw["schema"] is cl.CHECK_SCHEMA
        if always_flag or "led a team" in kw["prompt"]:
            return {"problems": [{"version": "letter", "quote": "I led a team of ten.", "issue": "no team lead in the CV"}]}
        return {"problems": []}

    return fake


def _rate(db, score: int = 9) -> list[int]:
    ids = _ingest_three(db)
    llm_queue.drain(claude=fake_claude_factory({ids[0]: score, ids[1]: 6, ids[2]: 3}, {ids[0]: score, ids[1]: 6}, []))
    return ids


def test_latex_letter_to_text():
    assert cl.latex_to_text(LATEX).split("\n\n") == [
        "Dear Hiring Team at Super,",
        "I'm excited to apply for the Backend Engineer role at Super. My experience spans Python and Java — and "
        "PostgreSQL.",
        "Thank you for your time.",
        "Sincerely,\nAna Kovačević",
    ]


def test_strong_match_gets_a_fact_checked_letter_attached_to_its_alert(letters_setup, db):
    ids = _rate(db)
    with db.session_scope() as s:
        tasks = s.scalars(select(LLMTask).where(LLMTask.kind == "cover_letter")).all()
        assert [t.ref_id for t in tasks] == [ids[0]], "only the job rated 8+ gets a letter"
    calls: list[str] = []
    out = cl.process_queue(claude=letter_claude(calls))
    assert out["written"] == [(ids[0], 0)]
    assert calls == ["cover_letter", "cover_letter_check", "cover_letter", "cover_letter_check"], \
        "the invented claim and the buzzword were rewritten, then checked again"
    with db.session_scope() as s:
        letter = s.scalar(select(CoverLetter))
        assert letter.issues == [] and letter.checks == 2 and letter.origin == "auto"
        assert letter.letter_text.startswith("Dear Hiring Team at Acme,\n\nI build") and "led a team" not in letter.letter_text
        assert letter.letter_text.endswith("\n\nSincerely,\nTest Person")
        assert letter.email_text.endswith("\n\nBest regards,\nTest Person"), "the app adds its own sign-off"
        assert letter.email_text.count("Best regards") == 1

    assert notify.send_instant_alerts() == 1
    outbox = notify.outbox_dir()
    html = next(outbox.glob("*-instant.html")).read_text(encoding="utf-8")
    assert "Cover letter · email version" in html and "Application for Python Backend Developer" in html
    assert "Test_Person_Cover_Letter_Acme_Python_Backend_Developer.pdf" in html
    txt = next(outbox.glob("*-instant-Test_Person_Cover_Letter_Acme_Python_Backend_Developer_email.txt")).read_text(encoding="utf-8")
    assert txt.startswith("Subject: Application for Python Backend Developer\n\nDear Hiring Team at Acme,")
    if _has_font():
        assert next(outbox.glob("*-instant-Test_Person_Cover_Letter_Acme_Python_Backend_Developer.pdf")).read_bytes().startswith(b"%PDF")
    with db.session_scope() as s:
        assert s.scalar(select(CoverLetter)).emailed_at is not None
    assert notify.send_letter_emails() == 0, "it already went out with the alert"


def test_letter_written_after_the_alert_gets_its_own_email(letters_setup, db):
    ids = _rate(db)
    assert notify.send_instant_alerts() == 1, "the alert doesn't wait for the letter"
    cl.process_queue(claude=letter_claude([]))
    assert notify.send_letter_emails() == 1
    assert notify.send_letter_emails() == 0
    with db.session_scope() as s:
        n = s.scalars(select(Notification).where(Notification.kind == "letter")).all()
        assert len(n) == 1 and n[0].cluster_ids == [ids[0]] and "Cover letter:" in n[0].subject
    assert list(notify.outbox_dir().glob("*-letter-Test_Person_Cover_Letter_Acme_Python_Backend_Developer_email.txt"))


def test_claims_the_check_cant_confirm_are_kept_as_issues(letters_setup, db):
    ids = _rate(db)
    calls: list[str] = []
    out = cl.process_queue(claude=letter_claude(calls, always_flag=True))
    assert out["written"] == [(ids[0], 1)]
    assert calls.count("cover_letter_check") == 3 and calls.count("cover_letter") == 3, "2 rewrites, then give up"
    with db.session_scope() as s:
        letter = s.scalar(select(CoverLetter))
        assert letter.issues == [{"version": "letter", "quote": "I led a team of ten.", "issue": "no team lead in the CV"}]


def test_backfill_queues_each_open_strong_match_once(letters_setup, db):
    ids = _ingest_three(db)
    with db.session_scope() as s:
        s.get(JobCluster, ids[0]).overall_score = 8.4
        s.get(JobCluster, ids[1]).overall_score = 8.1
        s.get(JobCluster, ids[1]).user_status = "applied"
        s.get(JobCluster, ids[2]).overall_score = 7.9
        assert cl.enqueue_strong_matches(s) == 1, "applied-to and weaker jobs don't need one"
    with db.session_scope() as s:
        assert cl.enqueue_strong_matches(s) == 0


def test_daily_cap_counts_only_letters_the_background_job_wrote(letters_setup, db):
    letters_setup(max_per_day=1)
    assert cl.process_queue(claude=letter_claude([]))["stopped"] is None, "nothing to do isn't 'cap reached'"
    ids = _rate(db)
    cl.write_letter(ids[1], origin="cli", claude=letter_claude([]))  # asked for by hand
    assert cl.process_queue(claude=letter_claude([]))["written"] == [(ids[0], 0)], "hand-made letters don't count"
    with db.session_scope() as s:
        s.get(JobCluster, ids[2]).overall_score = 8.6  # another strong match, same day
    out = cl.process_queue(claude=letter_claude([]))
    assert out["written"] == [] and out["stopped"] == "daily cover-letter cap reached"
    with db.session_scope() as s:
        task = s.scalar(select(LLMTask).where(LLMTask.kind == "cover_letter", LLMTask.ref_id == ids[2]))
        assert task.status == "pending" and task.attempts == 0, "it waits for tomorrow, untouched"


def test_switched_off(letters_setup, db):
    letters_setup(enabled=False)
    _rate(db)
    with db.session_scope() as s:
        assert s.scalar(select(LLMTask).where(LLMTask.kind == "cover_letter")) is None
    assert "off" in cl.process_queue(claude=letter_claude([]))["stopped"]
    assert notify.send_letter_emails() == 0


def test_file_names_and_pdf():
    assert cl.file_stem("Ana Kovačević", "Aktivis d.o.o.") == "Ana_Kovacevic_Cover_Letter_Aktivis"
    assert cl.file_stem("Đuro Đaković", None) == "Duro_Dakovic_Cover_Letter_Company"
    assert (cl.file_stem("Ana Kovačević", "Infobip Croatia", "Mid Backend Engineer (m/f/d)")
            == "Ana_Kovacevic_Cover_Letter_Infobip_Croatia_Mid_Backend_Engineer"), "one file name per job"
    if not _has_font():
        pytest.skip("no Unicode serif font on this machine")
    pdf = cl.render_pdf("Dear Hiring Team at Acme,\n\nI'm writing.\n\nSincerely,\nAna Kovačević", author="Ana Kovačević")
    assert pdf.startswith(b"%PDF") and len(pdf) > 1000


def test_dashboard_shows_downloads_and_edits_the_letter(letters_setup, db):
    from fastapi.testclient import TestClient

    from jobradar.web.app import create_app

    ids = _rate(db)
    cl.process_queue(claude=letter_claude([]))
    c = TestClient(create_app())
    page = c.get(f"/jobs/{ids[0]}").text
    assert "Email version" in page and "Application for Python Backend Developer" in page
    assert "No cover letter yet" in c.get(f"/jobs/{ids[1]}").text
    if _has_font():
        r = c.get(f"/jobs/{ids[0]}/letter.pdf")
        assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content.startswith(b"%PDF")
    assert c.get(f"/jobs/{ids[1]}/letter.pdf").status_code == 404
    r = c.post(f"/jobs/{ids[0]}/letter/edit", data={"subject": "Backend role", "email_text": "Dear Acme,\r\n\r\nHello.",
                                                     "letter_text": "Dear Acme,\r\n\r\nMy letter."})
    assert r.status_code == 200
    assert c.get(f"/jobs/{ids[0]}/letter.txt").text == "Subject: Backend role\n\nDear Acme,\n\nHello.\n"
    with db.session_scope() as s:
        letter = s.scalar(select(CoverLetter))
        assert letter.letter_text == "Dear Acme,\n\nMy letter." and letter.edited_at is not None
