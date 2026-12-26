"""Cover letters for strong matches, in two versions and always in English.

* email: the body of an application email, for when the cover letter goes in the email itself;
* letter: a one-page letter for a PDF attachment, laid out like a LaTeX `letter` (A4, 1-inch margins).

Opus writes each letter in your voice (your own letters in `cover_letter_examples/` set the tone and length). A second
Opus pass then checks every claim against the CV in profile.yaml and the job posting, and flagged sentences are
rewritten (up to `cover_letters.max_revisions` times). Whatever still can't be matched to the CV is stored as
`issues` and shown next to the letter, so you know what to check before sending.

The letters only reach you (alert emails, the dashboard). Nothing is ever sent to an employer.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from jobradar.agent.runner import ClaudeDeferred, run_claude
from jobradar.db.models import CoverLetter, JobCluster, LLMTask
from jobradar.db.session import session_scope
from jobradar.pipeline.ingest import enqueue
from jobradar.pipeline.llm_queue import COVER_LETTER_DESC_CHARS, _finish, _pick, job_payload
from jobradar.settings import Profile, config, load_profile
from jobradar.util import utcnow

log = logging.getLogger(__name__)

PROMPT_VERSION = "c4"
# Jobs you've hidden, rejected or already applied to don't need a letter.
SKIP_STATUSES = ("hidden", "rejected", "applied", "interview", "offer")
# Wording that doesn't sound like the candidate's own letters (checked mechanically, then rewritten by Claude).
BANNED_WORDS = (
    "thrilled", "passionate", "passion", "leverage", "leveraging", "leveraged", "spearheaded", "spearheading",
    "synergy", "synergies", "cutting-edge", "fast-paced", "dynamic", "honed", "adept", "seamless", "seamlessly",
    "delve", "delving", "tapestry", "testament", "embark", "elevate", "unwavering", "furthermore", "moreover",
    "esteemed", "endeavor", "endeavour", "plethora", "myriad", "realm", "pivotal", "meticulous", "invaluable",
    "utilize", "utilise", "showcase", "foster",
)
SIGNOFF = re.compile(r"^(sincerely|yours (sincerely|faithfully|truly)|(best|kind|warm|warmest)? ?regards|best wishes)\b", re.I)

# Injected in tests: (prompt, kind, model, system, schema, effort, max_turns, items) -> structured data
ClaudeFn = Callable[..., Any]


def _claude(**kw) -> Any:
    return run_claude(**kw).data


LETTER_SCHEMA = {
    "type": "object",
    "properties": {
        "greeting": {"type": "string"},
        "letter_paragraphs": {"type": "array", "items": {"type": "string"}},
        "email_subject": {"type": "string"},
        "email_paragraphs": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["greeting", "letter_paragraphs", "email_subject", "email_paragraphs"],
    "additionalProperties": False,
}

CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "problems": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "version": {"type": "string", "enum": ["letter", "email", "both"]},
                    "quote": {"type": "string"},
                    "issue": {"type": "string"},
                },
                "required": ["version", "quote", "issue"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["problems"],
    "additionalProperties": False,
}


# ------------------------------------------------------------------ your example letters


def latex_to_text(src: str) -> str:
    """The text of a LaTeX letter: greeting, paragraphs (blank-line separated) and sign-off, without markup."""
    m = re.search(r"\\begin\{document\}(.*?)\\end\{document\}", src, re.S)
    body = m.group(1) if m else src
    body = re.sub(r"(?<!\\)%.*", "", body)  # comments
    body = re.sub(r"\\begin\{letter\}\{[^}]*\}|\\end\{letter\}", "", body)
    body = re.sub(r"\\(?:opening|closing|signature)\{(.*?)\}", r"\1\n\n", body, flags=re.S)
    body = re.sub(r"\\vspace\*?\{[^}]*\}|\\(?:bigskip|medskip|smallskip|par)\b", "\n\n", body)
    body = body.replace("\\\\", "\x00")  # forced line break, kept below
    body = body.replace("---", "—").replace("--", "–").replace("~", " ")
    body = re.sub(r"\\([&%$#_{}])", r"\1", body)
    body = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?\{([^}]*)\}", r"\1", body)  # \textbf{x} → x
    body = re.sub(r"\\[a-zA-Z]+\*?", "", body)
    paragraphs = []
    for block in re.split(r"\n\s*\n", body):
        text = re.sub(r"\s*\x00\s*", "\n", " ".join(block.split()).replace(" \x00", "\x00")).strip()
        if text:
            paragraphs.append(text)
    return "\n\n".join(paragraphs)


def example_letters() -> list[str]:
    """Up to four of your own letters from `cover_letters.examples_dir`, as plain text."""
    folder = Path(config().cover_letters.examples_dir).expanduser()
    if not folder.is_dir():
        return []
    out = []
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.name.startswith("."):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix.lower() == ".tex" or "\\begin{document}" in text:
            text = latex_to_text(text)
        if text.strip():
            out.append(text.strip()[:5000])
    return out[:4]


# ------------------------------------------------------------------ prompts


def _cv(profile: Profile) -> str:
    return (profile.cv_markdown or "").strip()[:12000] or "(no CV in profile.yaml)"


def _today() -> str:
    d = datetime.now(ZoneInfo(config().schedule.timezone))
    return f"{d.day} {d:%B %Y}"


def writer_system(profile: Profile, examples: list[str], today: str) -> str:
    shown = "\n\n".join(f"## Example {i}\n{text}" for i, text in enumerate(examples, 1)) or "(none provided)"
    return f"""You write job-application cover letters for one candidate, in the candidate's own voice. The candidate reads
each letter and sends it themselves.

Every letter has two versions, both in English, even when the job posting is in Croatian or another language:
- letter: for a PDF attached to the application. 4-6 paragraphs, 270-380 words, built like the candidate's own
  letters below.
- email: the same application written as the body of an email to the company, for when the cover letter goes in the
  email itself instead of an attachment. 3-4 short paragraphs, 140-230 words. It must stand on its own (it is not a
  note about an attached letter); it may say that the CV is attached.

# The candidate
{profile.summary_for_prompt()}
Signs as: {profile.signature}
Today's date: {today}

## CV: the only source of facts about the candidate
{_cv(profile)}

# Cover letters the candidate wrote earlier
Match their voice, structure and length. They are older than the CV, so take no facts from them: jobs, durations and
"currently"/"most recently" statements in them may be out of date. Their general phrasing (openings, closings) may be
reused; write the rest fresh for each job.

{shown}

# Rules
1. Never lie or exaggerate. Every statement about the candidate (skills, tools, employers, job titles, dates and years
   of experience, projects, achievements, responsibilities, education, languages) must be supported by the CV or the
   profile above. Don't invent numbers, metrics, team sizes, results or responsibilities, and don't raise the level
   ("expert", "extensive", "deep", "senior", "led") beyond what the CV shows. Count years of experience from the CV's
   dates as of today. Don't claim more credit than the CV gives: unless the CV says the candidate built or
   implemented something themselves, write "worked on", "helped build" or "built features for".
2. If the job asks for something the CV doesn't show, don't claim it, and don't claim the opposite either ("I haven't
   used X"): the CV isn't a complete list of what the candidate knows. Leave it out, or say the candidate would like
   to learn it (only for technologies in "Open to learning" or close to the CV). "More experience with X" implies
   some already, so use it only for things the CV shows.
3. About the company, team, product and role, say only what the posting says. Don't guess its mission, size, clients,
   culture or reputation.
4. Pick the two or three parts of the CV that fit this job best and be concrete about them (what was built, with which
   stack), the way the candidate's letters are.
5. Voice: plain, direct, friendly-professional English, like the candidate's letters. Everyday words, short and medium
   sentences, contractions are fine ("I'm", "I'd"). No buzzwords or flowery wording, for example: {", ".join(BANNED_WORDS)}.
   No exclamation marks, and at most one em dash in each version.
6. Greeting: "Dear Hiring Team at <Company>," with the company's name as the posting uses it, without legal suffixes
   such as d.o.o., d.d., GmbH or Ltd. If the posting names a contact person, "Dear <their name>,". If the company is
   unknown, "Dear Hiring Team,". Both versions use the same greeting.
7. No sign-off and no name at the end: the app adds "Sincerely," (letter) or "Best regards," (email) and the name.
   No placeholders or brackets, no salary, notice period or start date, no mention of AI or of how the letter was
   written.
8. email_subject: "Application for <job title>", with the title as posted, minus reference codes and gender markers
   such as (m/f/d) or (m/ž).

Return the greeting, the letter's paragraphs, the email subject and the email's paragraphs (paragraphs without the
greeting or a sign-off)."""


def checker_system(profile: Profile, today: str) -> str:
    return f"""You fact-check job-application cover letters before the candidate sends them. You get the candidate's CV and
profile, a job posting, and one cover letter in two versions: "letter" (for a PDF) and "email" (the body of an
application email). Today's date: {today}.

# The candidate
{profile.summary_for_prompt()}
Signs as: {profile.signature}

## CV
{_cv(profile)}

# What to report
Every sentence that does one of these:
1. States or implies something about the candidate that the CV and profile don't support: skills, tools, languages,
   employers, job titles, years or length of experience, projects, achievements, numbers or metrics, responsibilities,
   leadership, education, certifications, or a level of expertise beyond what the CV shows ("expert", "extensive",
   "deep", "years of X" when the CV shows less). Lengths of experience must match the CV's dates as of today. This
   includes taking more credit than the CV gives, e.g. "I built X" when the CV only says the candidate worked on X
   or built features for it.
2. Claims something about the company, team, product or role that the job posting doesn't say.
3. Gets the company name or the job title wrong.
4. Isn't in English, or contains a placeholder, brackets or a note to the candidate.
5. Says the candidate lacks something or hasn't done it ("I haven't used Docker"): the CV isn't a complete list,
   so that can't be confirmed either. Wanting to learn something is fine; wanting "more experience" with X implies
   some already, so it needs X in the CV.

Don't report: interest, motivation or opinions ("this appeals to me", "I'd welcome the chance to talk"); wanting to
learn something; fair paraphrases or summaries of the CV; the greeting; tone or style. Judge facts only.

For each problem give the version ("letter", "email" or "both"), the sentence quoted exactly, and in a few words what
isn't supported. Return an empty list when everything checks out."""


def _job_json(job: dict) -> str:
    return json.dumps(job, ensure_ascii=False, indent=1)


def write_message(job: dict) -> str:
    return f"Write the cover letter for this job.\n\nJob posting (JSON):\n{_job_json(job)}"


def check_message(job: dict, draft: dict) -> str:
    return (f"Job posting (JSON):\n{_job_json(job)}\n\n"
            f"Cover letter to check (JSON):\n{json.dumps(draft, ensure_ascii=False, indent=1)}")


def revise_message(job: dict, draft: dict, problems: list[dict]) -> str:
    listed = "\n".join(f'- [{p.get("version", "?")}] "{p.get("quote", "")}": {p.get("issue", "")}' for p in problems)
    return (f"Job posting (JSON):\n{_job_json(job)}\n\n"
            f"Your draft (JSON):\n{json.dumps(draft, ensure_ascii=False, indent=1)}\n\n"
            f"A review found these problems:\n{listed}\n\n"
            "Fix every problem: remove the sentence, or rephrase it so it only says what the CV and the posting "
            "support. Keep everything else as it is and stay within the length limits. Return the whole corrected "
            "cover letter.")


# ------------------------------------------------------------------ checks on a draft


def _clean(data: Any, signature: str) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Claude returned no cover letter")
    greeting = " ".join(str(data.get("greeting") or "").split()) or "Dear Hiring Team,"
    if not greeting.endswith(","):
        greeting = greeting.rstrip(".:;!") + ","

    def paragraphs(key: str) -> list[str]:
        out = [" ".join(str(p).split()) for p in data.get(key) or [] if str(p).strip()]
        while out and ((SIGNOFF.match(out[-1]) and len(out[-1]) < 60) or out[-1] == signature):
            out.pop()  # a sign-off despite the instructions: the app adds its own
        return out

    letter, email = paragraphs("letter_paragraphs"), paragraphs("email_paragraphs")
    if not letter or not email:
        raise ValueError("Claude returned an empty cover letter")
    return {"greeting": greeting, "letter_paragraphs": letter,
            "email_subject": " ".join(str(data.get("email_subject") or "").split()), "email_paragraphs": email}


def _sentence_at(text: str, pos: int) -> str:
    start = max(text.rfind(". ", 0, pos), text.rfind("? ", 0, pos))
    end = min((i for i in (text.find(". ", pos), text.find("? ", pos)) if i != -1), default=len(text) - 1)
    return text[start + 2 if start != -1 else 0:end + 1].strip()


def style_problems(draft: dict, job: dict) -> list[dict]:
    """Mechanical checks: wording that doesn't sound like the candidate, placeholders, length."""
    allowed = f"{job.get('title') or ''} {job.get('company') or ''}".lower()
    out: list[dict] = []
    for version, key, (lo, hi) in (("letter", "letter_paragraphs", (230, 420)), ("email", "email_paragraphs", (110, 260))):
        text = " ".join([draft["greeting"], *draft[key]])
        for word in BANNED_WORDS:
            m = re.search(rf"\b{re.escape(word)}\b", text, re.I)
            if m and word not in allowed:
                out.append({"version": version, "quote": _sentence_at(text, m.start()),
                            "issue": f'"{m.group(0)}" doesn\'t sound like the candidate; say it plainly'})
        if text.count("—") > 1:
            out.append({"version": version, "quote": "(whole text)", "issue": f"{text.count('—')} em dashes; use at most one"})
        if "!" in text:
            out.append({"version": version, "quote": _sentence_at(text, text.index("!")), "issue": "no exclamation marks"})
        if m := re.search(r"[\[\]{}<>]", text):
            out.append({"version": version, "quote": _sentence_at(text, m.start()), "issue": "looks like a placeholder"})
        words = len(" ".join(draft[key]).split())
        if not lo <= words <= hi:
            out.append({"version": version, "quote": "(whole text)", "issue": f"{words} words; keep it between {lo} and {hi}"})
    if not draft["email_subject"]:
        out.append({"version": "email", "quote": "(subject)", "issue": "the email subject is empty"})
    return out


def _problems(data: Any) -> list[dict]:
    items = (data or {}).get("problems") if isinstance(data, dict) else None
    return [{k: str(p.get(k) or "")[:500] for k in ("version", "quote", "issue")} for p in items or [] if isinstance(p, dict)]


# ------------------------------------------------------------------ writing


def compose(greeting: str, paragraphs: list[str], closing: str) -> str:
    return "\n\n".join([greeting, *paragraphs, closing])


@dataclass
class Written:
    letter_id: int
    cluster_id: int
    issues: list[dict]
    checks: int


def _job_for_prompt(s: Session, cluster: JobCluster) -> dict:
    job = job_payload(s, cluster, desc_limit=COVER_LETTER_DESC_CHARS)
    for k in ("key", "salary", "listed_on", "posted"):  # not for a cover letter
        job.pop(k, None)
    return job


def write_letter(cluster_id: int, *, origin: str = "auto", claude: ClaudeFn | None = None,
                 profile: Profile | None = None) -> Written:
    """Write, fact-check and (if needed) rewrite one job's cover letter; store it. Raises ClaudeDeferred on limits."""
    cfg = config().cover_letters
    claude = claude or _claude
    profile = profile or load_profile()
    with session_scope() as s:
        cluster = s.get(JobCluster, cluster_id)
        if cluster is None:
            raise ValueError(f"no job with id {cluster_id}")
        job = _job_for_prompt(s, cluster)
    today = _today()
    write_sys, check_sys = writer_system(profile, example_letters(), today), checker_system(profile, today)
    common = {"model": cfg.model, "effort": cfg.effort, "max_turns": 3}

    data = claude(prompt=write_message(job), kind="cover_letter", system=write_sys, schema=LETTER_SCHEMA, items=1, **common)
    draft = _clean(data, profile.signature)
    problems: list[dict] = []
    checks = 0
    for attempt in range(cfg.max_revisions + 1):
        found = claude(prompt=check_message(job, draft), kind="cover_letter_check", system=check_sys,
                       schema=CHECK_SCHEMA, items=0, **common)
        checks += 1
        problems = [*_problems(found), *style_problems(draft, job)]
        if not problems or attempt == cfg.max_revisions:
            break
        log.info("cover letter for job %s: rewriting %d flagged sentence(s)", cluster_id, len(problems))
        data = claude(prompt=revise_message(job, draft, problems), kind="cover_letter", system=write_sys,
                      schema=LETTER_SCHEMA, items=0, **common)
        draft = _clean(data, profile.signature)

    sign = profile.signature
    with session_scope() as s:
        row = CoverLetter(
            cluster_id=cluster_id, model=cfg.model, prompt_version=PROMPT_VERSION, profile_version=profile.version,
            origin=origin, email_subject=(draft["email_subject"] or f"Application for {job.get('title')}")[:300],
            email_text=compose(draft["greeting"], draft["email_paragraphs"], f"Best regards,\n{sign}"),
            letter_text=compose(draft["greeting"], draft["letter_paragraphs"], f"Sincerely,\n{sign}"),
            issues=problems, checks=checks,
            # a letter you asked for on the dashboard is already in front of you: no email for it
            emailed_at=utcnow() if origin == "dashboard" else None,
        )
        s.add(row)
        s.flush()
        return Written(row.id, cluster_id, problems, checks)


# ------------------------------------------------------------------ queue


def enqueue_strong_matches(s: Session) -> int:
    """Queue a letter for every open strong match that has none (and never had a task: no endless retries)."""
    cfg = config().cover_letters
    tried = select(LLMTask.ref_id).where(LLMTask.kind == "cover_letter")
    have = select(CoverLetter.cluster_id)
    ids = s.scalars(select(JobCluster.id).where(
        JobCluster.status == "open", JobCluster.overall_score >= cfg.min_score,
        JobCluster.user_status.notin_(SKIP_STATUSES), JobCluster.id.notin_(have), JobCluster.id.notin_(tried),
    ).order_by(JobCluster.overall_score.desc())).all()
    return sum(enqueue(s, "cover_letter", cid, priority=60) for cid in ids)


def auto_letters_today() -> int:
    """Letters the background job wrote today (UTC). Ones you asked for (dashboard, `letters --job`) don't count."""
    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    with session_scope() as s:
        return int(s.scalar(select(func.count()).select_from(CoverLetter).where(
            CoverLetter.origin == "auto", CoverLetter.created_at >= start)) or 0)


def _ready_tasks() -> int:
    with session_scope() as s:
        return int(s.scalar(select(func.count()).select_from(LLMTask).where(
            LLMTask.kind == "cover_letter", LLMTask.status == "pending",
            (LLMTask.not_before.is_(None)) | (LLMTask.not_before <= utcnow()))) or 0)


def process_queue(*, max_letters: int = 3, claude: ClaudeFn | None = None, force: bool = False) -> dict:
    """Write queued letters (the background job calls this right after rating). `force` ignores `enabled`."""
    cfg = config().cover_letters
    out: dict = {"queued": 0, "written": [], "stopped": None}
    if not (cfg.enabled or force):
        out["stopped"] = "cover letters are off (cover_letters.enabled)"
        return out
    with session_scope() as s:
        out["queued"] = enqueue_strong_matches(s)
    for _ in range(max_letters):
        if not _ready_tasks():
            break
        if auto_letters_today() >= cfg.max_per_day:
            out["stopped"] = "daily cover-letter cap reached"
            break
        task_ids = _pick("cover_letter", 1)
        if not task_ids:
            break
        with session_scope() as s:
            cid = s.get(LLMTask, task_ids[0]).ref_id
            cluster = s.get(JobCluster, cid)
            needed = (cluster is not None and cluster.status == "open" and cluster.user_status not in SKIP_STATUSES
                      and s.scalar(select(CoverLetter.id).where(CoverLetter.cluster_id == cid)) is None)
        if not needed:
            _finish(task_ids, status="done", error="no longer needed")
            continue
        try:
            w = write_letter(cid, origin="auto", claude=claude)
        except ClaudeDeferred as e:
            _finish(task_ids, status="deferred", error=str(e), not_before=e.retry_at)
            out["stopped"] = str(e)
            break
        except Exception as e:  # noqa: BLE001 - retried later; one bad letter must not stop the rest
            log.exception("cover letter for job %s failed", cid)
            _finish(task_ids, status="retry", error=f"{type(e).__name__}: {e}"[:1000])
            out["stopped"] = f"error: {e}"
            break
        _finish(task_ids, status="done")
        out["written"].append((cid, len(w.issues)))
    return out


# ------------------------------------------------------------------ for emails and the dashboard


def latest_letter(s: Session, cluster_id: int) -> CoverLetter | None:
    return s.scalar(select(CoverLetter).where(CoverLetter.cluster_id == cluster_id).order_by(CoverLetter.id.desc()))


_LEGAL_SUFFIX = re.compile(r"[\s,]+(d\.?\s?o\.?\s?o\.?|j\.?\s?d\.?\s?o\.?\s?o\.?|d\.?\s?d\.?|gmbh|ltd\.?|llc|inc\.?|s\.?r\.?l\.?)\s*$", re.I)


def _ascii(text: str) -> str:
    text = text.replace("đ", "d").replace("Đ", "D")
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def file_stem(signature: str, company: str | None, title: str | None = None) -> str:
    """e.g. Ana_Kovacevic_Cover_Letter_Infobip_Backend_Engineer: plain ASCII, safe for any upload form, and unique per
    job even when one company has several openings."""
    company = _LEGAL_SUFFIX.sub("", (company or "").strip()).strip(" ,.-") or "Company"
    title = re.sub(r"\((?:[mfwdžx]\s*/\s*)+[mfwdžx]\)", "", title or "", flags=re.I)  # (m/f/d), (m/ž)
    parts = [signature, "Cover Letter", company[:40], title[:50]]
    return "_".join(x for x in (re.sub(r"[^A-Za-z0-9]+", "_", _ascii(p)).strip("_") for p in parts) if x)


def paragraphs_of(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if p.strip()]


def letter_card(s: Session, job: dict) -> dict | None:
    """The newest letter for a job card (notify.job_card), ready for templates and attachments."""
    cl = latest_letter(s, job["id"])
    if cl is None:
        return None
    stem = file_stem(load_profile().signature, job.get("company"), job.get("title"))
    return {"id": cl.id, "subject": cl.email_subject, "email_text": cl.email_text,
            "email_paragraphs": paragraphs_of(cl.email_text), "letter_text": cl.letter_text,
            "pdf_name": f"{stem}.pdf", "txt_name": f"{stem}_email.txt", "issues": cl.issues or [],
            "created": cl.created_at, "edited": cl.edited_at, "origin": cl.origin}


def email_txt(card: dict) -> str:
    return f"Subject: {card['subject']}\n\n{card['email_text']}\n"


def mark_emailed(cluster_ids: list[int]) -> None:
    with session_scope() as s:
        for cl in s.scalars(select(CoverLetter).where(CoverLetter.cluster_id.in_(cluster_ids),
                                                      CoverLetter.emailed_at.is_(None))):
            cl.emailed_at = utcnow()


# ------------------------------------------------------------------ the PDF

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\times.ttf",
    "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
    "/Library/Fonts/Times New Roman.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSerif-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    "/usr/share/fonts/TTF/DejaVuSerif.ttf",
)


def pdf_font() -> Path:
    """A Unicode font (č, ć, đ, š, ž): `cover_letters.font`, or the first serif font found on this machine."""
    configured = config().cover_letters.font
    for candidate in [configured] if configured else FONT_CANDIDATES:
        path = Path(candidate).expanduser()
        if path.is_file():
            return path
    raise RuntimeError(f"cover_letters.font not found: {configured}" if configured else
                       "no font for the cover-letter PDF: set cover_letters.font in config.yaml to a .ttf file")


def _typographic(text: str) -> str:
    """Curly quotes and apostrophes, as LaTeX sets them."""
    text = re.sub(r"(?<=\w)'", "’", text)
    text = re.sub(r"'(?=\w)", "‘", text).replace("'", "’")
    return re.sub(r'"(?=\w)', "“", text).replace('"', "”")


def render_pdf(letter_text: str, *, author: str | None = None) -> bytes:
    """One A4 page laid out like the candidate's LaTeX letters: 1-inch margins, no indents, justified paragraphs,
    1 cm before the sign-off."""
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos

    size = config().cover_letters.font_size
    pdf = FPDF(format="A4", unit="pt")
    pdf.set_margins(72, 72, 72)
    pdf.set_auto_page_break(True, margin=72)
    font = pdf_font()
    pdf.add_font("letter", "", str(font), **({"collection_font_number": 0} if font.suffix.lower() == ".ttc" else {}))
    pdf.set_title("Cover letter")
    if author:
        pdf.set_author(author)
    pdf.add_page()
    pdf.set_font("letter", size=size)
    line, gap = size * 1.3, size * 0.7
    blocks = paragraphs_of(_typographic(letter_text))
    for i, block in enumerate(blocks):
        closing = i == len(blocks) - 1 and i > 0 and "\n" in block and all(len(x) < 60 for x in block.splitlines())
        if closing:
            pdf.ln(28.35 - gap)  # \vspace{1cm}
        align = "L" if i == 0 or closing else "J"
        pdf.multi_cell(0, line, block, align=align, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(gap)
    return bytes(pdf.output())
