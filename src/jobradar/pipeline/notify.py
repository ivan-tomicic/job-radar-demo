"""Email notifications: instant alerts, daily digest, one-time baseline digest, cover letters, test email.

SMTP is generic (works with Resend, Gmail app passwords, Brevo...). Without SMTP settings, emails are written
to data/outbox/ so nothing is lost and you can open them in a browser.

Jobs with a cover letter carry it in two versions: the email version in the message, the PDF version attached
(plus the email version as a .txt). A letter written after its job's email went out gets an email of its own.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from jinja2 import Environment, PackageLoader, select_autoescape
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from jobradar.agent.prompts import METRICS
from jobradar.db.models import AppState, CoverLetter, Evaluation, JobCluster, LLMTask, Notification, Posting, Source
from jobradar.db.session import session_scope
from jobradar.market import COMPANY_SITES, channel_name
from jobradar.settings import config, data_dir, env, load_profile
from jobradar.util import parse_dt, utcnow

log = logging.getLogger(__name__)

_jinja = Environment(loader=PackageLoader("jobradar", "templates"), autoescape=select_autoescape(["html"]))

METRIC_LABELS = {
    "tech_fit": "Tech stack", "role_fit": "Role", "seniority_fit": "Seniority", "location_fit": "Location",
    "remote_fit": "Remote/hybrid", "compensation": "Salary", "company_quality": "Company", "growth": "Growth",
    "language_fit": "Languages",
}
HIDDEN_STATUSES = ("hidden", "rejected")


# ------------------------------------------------------------------ app state helpers


def get_state(s: Session, key: str) -> dict:
    row = s.get(AppState, key)
    return dict(row.value) if row else {}


def set_state(s: Session, key: str, value: dict) -> None:
    row = s.get(AppState, key)
    if row is None:
        s.add(AppState(key=key, value=value))
    else:
        row.value = value


# ------------------------------------------------------------------ rendering


def _company_site(s: Session, postings: list[Posting], best: Posting | None) -> dict[str, Any] | None:
    """The job's ad on the company's own website (its careers page or ATS board) and where else the job is posted,
    for emails to mark: far fewer job seekers watch company sites than LinkedIn. None if it isn't on one."""
    live = [p for p in postings if p.status == "open"] or postings
    on_site, elsewhere = [], set()
    for p in live:
        if (src := s.get(Source, p.source_id)) is None:
            continue
        if (name := channel_name(src.kind, src.adapter)) == COMPANY_SITES:
            on_site.append(p)
        else:
            elsewhere.add(name)
    if not on_site:
        return None
    ad = next((p for p in on_site if best is not None and p.id == best.id), on_site[0])
    also = sorted(elsewhere)
    return {"url": ad.url, "also_on": also, "only": not also,
            "label": "On the company's website" if also else "Only on the company's website",
            "note": f"also on {', '.join(also)}" if also else "not seen on LinkedIn or job boards"}


def job_card(s: Session, cluster: JobCluster) -> dict[str, Any]:
    ev = s.scalar(select(Evaluation).where(Evaluation.cluster_id == cluster.id).order_by(Evaluation.id.desc()))
    postings = s.scalars(select(Posting).where(Posting.cluster_id == cluster.id)).all()
    best = s.get(Posting, cluster.best_posting_id) if cluster.best_posting_id else (postings[0] if postings else None)
    places = []
    for p in postings:
        src = s.get(Source, p.source_id)
        places.append({"name": src.name if src else "?", "url": p.url, "status": p.status})
    salary = None
    if best and (best.salary_min or best.salary_max):
        salary = f"{int(best.salary_min or 0) or '?'}–{int(best.salary_max or 0) or '?'} {best.salary_currency or 'EUR'}"
    elif ev and (ev.extracted or {}).get("salary_eur_month_min"):
        x = ev.extracted
        salary = f"{int(x['salary_eur_month_min'])}–{int(x.get('salary_eur_month_max') or 0) or '?'} EUR/month"
    scores = (ev.scores if ev else {}) or {}
    return {
        "id": cluster.id,
        "title": best.title if best else cluster.title,
        "company": (best.company_name if best else None) or cluster.company_norm,
        "location": (best.location or best.city) if best else cluster.city,
        "work_mode": (ev.extracted or {}).get("remote_policy") if ev else (best.remote_type if best else None),
        "salary": salary,
        "url": best.url if best else None,
        "posted": best.posted_at.date().isoformat() if best and best.posted_at else None,
        "overall": cluster.overall_score,
        "verdict": cluster.verdict,
        "summary": ev.summary if ev else None,
        "highlights": (ev.extracted or {}).get("highlights", []) if ev else [],
        "red_flags": ev.red_flags if ev else [],
        "metrics": [{"label": METRIC_LABELS[m], "score": scores.get(m)} for m in METRICS],
        "places": places,
        "company_site": _company_site(s, postings, best),
        "reposted": cluster.reposted,
        "ui_url": f"{env().base_url.rstrip('/')}/jobs/{cluster.id}",
    }


def render(template: str, **ctx: Any) -> str:
    return _jinja.get_template(template).render(**ctx, base_url=env().base_url.rstrip("/"))


def _named(c: dict) -> str:
    """A job as a subject line names it, marked 🏢 when it's on the company's own website."""
    return f"{'🏢 ' if c.get('company_site') else ''}{c['title']} @ {c['company']} ({c['overall']})"


def to_text(cards: list[dict], intro: str) -> str:
    lines = [intro, ""]
    for c in cards:
        tag = " (already open)" if c.get("already_open") else ""
        lines.append(f"{c['overall'] or '-'} | {c['title']} — {c['company']} ({c['location'] or '?'}) [{c['verdict'] or '?'}]{tag}")
        if site := c.get("company_site"):
            label = site["label"].upper() if site["only"] else site["label"]
            lines.append(f"   🏢 {label} ({site['note']}): {site['url']}")
        if c["summary"]:
            lines.append(f"   {c['summary']}")
        if c["url"]:
            lines.append(f"   {c['url']}")
        if letter := c.get("letter"):
            lines += ["", "   Cover letter, email version", f"   Subject: {letter['subject']}", ""]
            lines += [f"   {x}" if x else "" for x in letter["email_text"].splitlines()]
            lines += ["", f"   PDF version attached: {letter['pdf_name']}"]
            lines += [f"   Check before sending: \"{i['quote']}\" ({i['issue']})" for i in letter["issues"]]
        lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------------ sending


@dataclass
class Attachment:
    filename: str
    data: bytes | str  # str = text, sent as UTF-8
    mime: str  # e.g. application/pdf, text/plain


def _mailable(s: str) -> str:
    """Text UTF-8 can encode: a lone surrogate (half an emoji from a JSON "\\ud83d", in a job's text or a
    message) would make building, saving or logging the email raise."""
    return s.encode("utf-8", "replace").decode("utf-8")


def send_email(subject: str, html: str, text: str, *, kind: str, cluster_ids: list[int] | None = None,
               attachments: list[Attachment] | None = None) -> str:
    """Send (or save to outbox). Returns the notification status: sent | skipped | failed."""
    # One line: a header with a line break is refused (ValueError), and a job title can hold one ("Job Title: \n\n
    # Engineering Intern" from a careers page): its instant alert would raise, outside the SMTP try, on every tick.
    subject = " ".join(_mailable(subject).split())
    html, text = _mailable(html), _mailable(text)
    attachments = [Attachment(a.filename, _mailable(a.data) if isinstance(a.data, str) else a.data, a.mime)
                   for a in attachments or []]
    e = env()
    status, error = "sent", None
    if not (e.smtp_host and e.smtp_from and e.alert_email_to):
        out = data_dir() / "outbox"
        out.mkdir(parents=True, exist_ok=True)
        stamp = f"{utcnow():%Y%m%d-%H%M%S}-{kind}"
        path = out / f"{stamp}.html"
        path.write_text(html, encoding="utf-8")
        for a in attachments or []:
            target = out / f"{stamp}-{a.filename}"
            if isinstance(a.data, str):
                target.write_text(a.data, encoding="utf-8")
            else:
                target.write_bytes(a.data)
        status, error = "skipped", f"SMTP not configured; saved to {path}"
        log.info("email (%s) saved to outbox: %s", kind, path)
    else:
        try:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = e.smtp_from
            msg["To"] = e.alert_email_to
            msg.set_content(text)
            msg.add_alternative(html, subtype="html")
            for a in attachments:
                maintype, subtype = a.mime.split("/", 1)
                if isinstance(a.data, str):
                    msg.add_attachment(a.data, subtype=subtype, charset="utf-8", filename=a.filename)
                else:
                    msg.add_attachment(a.data, maintype=maintype, subtype=subtype, filename=a.filename)
            ctx = ssl.create_default_context()
            if e.smtp_starttls:
                with smtplib.SMTP(e.smtp_host, e.smtp_port, timeout=30) as smtp:
                    smtp.starttls(context=ctx)
                    if e.smtp_user:
                        smtp.login(e.smtp_user, e.smtp_password or "")
                    smtp.send_message(msg)
            else:
                with smtplib.SMTP_SSL(e.smtp_host, e.smtp_port, context=ctx, timeout=30) as smtp:
                    if e.smtp_user:
                        smtp.login(e.smtp_user, e.smtp_password or "")
                    smtp.send_message(msg)
        except (smtplib.SMTPException, OSError, ValueError) as ex:  # ValueError: an email that can't be built
            status, error = "failed", f"{type(ex).__name__}: {ex}"
            log.error("email (%s) failed: %s", kind, error)
    with session_scope() as s:
        s.add(Notification(kind=kind, subject=subject[:300], cluster_ids=cluster_ids or [], status=status, error=error))
    return status


# ------------------------------------------------------------------ cover letters in emails

LETTERS_NOTE = ("Jobs rated {min:g}+ come with a cover letter in English: the email version is below, the PDF version is "
                "attached. Every claim was checked against your CV.")


def _with_letters(s: Session, cards: list[dict]) -> list[dict]:
    from jobradar.cover_letters import letter_card

    if config().cover_letters.enabled:
        for c in cards:
            c["letter"] = letter_card(s, c)
    return cards


def _letter_attachments(cards: list[dict]) -> list[Attachment]:
    from jobradar.cover_letters import email_txt, render_pdf

    out: list[Attachment] = []
    for c in cards:
        if not (letter := c.get("letter")):
            continue
        try:
            out.append(Attachment(letter["pdf_name"], render_pdf(letter["letter_text"], author=load_profile().signature),
                                  "application/pdf"))
        except Exception:  # noqa: BLE001 - the email (with the email version) still goes out
            log.exception("cover-letter PDF for job %s failed", c["id"])
        out.append(Attachment(letter["txt_name"], email_txt(letter), "text/plain"))
    return out


def _intro(intro: str, cards: list[dict]) -> str:
    if any(c.get("letter") for c in cards):
        intro += " " + LETTERS_NOTE.format(min=config().cover_letters.min_score)
    return intro


def _letters_sent(cards: list[dict]) -> None:
    from jobradar.cover_letters import mark_emailed

    if ids := [c["id"] for c in cards if c.get("letter")]:
        mark_emailed(ids)


# ------------------------------------------------------------------ the three alert kinds


def _visible(q):
    return q.where(JobCluster.status == "open", JobCluster.user_status.notin_(HIDDEN_STATUSES))


def send_instant_alerts() -> int:
    th = config().thresholds
    with session_scope() as s:
        clusters = s.scalars(_visible(select(JobCluster)).where(
            JobCluster.overall_score >= th.instant_alert_min, JobCluster.is_baseline.is_(False),
            JobCluster.is_evergreen.is_(False), JobCluster.instant_notified_at.is_(None),
        ).order_by(JobCluster.overall_score.desc())).all()
        if not clusters:
            return 0
        cards = _with_letters(s, [job_card(s, c) for c in clusters])
        ids = [c.id for c in clusters]
    top = cards[0]
    subject = (f"[Job Radar] {_named(top)}" if len(cards) == 1
               else f"[Job Radar] {len(cards)} new strong matches — {_named(top)}")
    intro = _intro("These just appeared and fit you well.", cards)
    html = render("email/jobs.html", heading="New strong matches", intro=intro, cards=cards)
    status = send_email(subject, html, to_text(cards, "New strong matches"), kind="instant", cluster_ids=ids,
                        attachments=_letter_attachments(cards))
    if status != "failed":
        with session_scope() as s:
            for c in s.scalars(select(JobCluster).where(JobCluster.id.in_(ids))):
                c.instant_notified_at = utcnow()
        _letters_sent(cards)
    return len(ids)


def send_letter_emails(limit: int = 10) -> int:
    """One email per job whose cover letter was written after the job's own email went out (or before letters
    existed). Returns how many were sent."""
    from jobradar.cover_letters import SKIP_STATUSES, letter_card, mark_emailed

    if not config().cover_letters.enabled:
        return 0
    with session_scope() as s:
        cids = s.scalars(select(CoverLetter.cluster_id).join(JobCluster, JobCluster.id == CoverLetter.cluster_id).where(
            CoverLetter.emailed_at.is_(None), JobCluster.status == "open", JobCluster.user_status.notin_(SKIP_STATUSES),
            JobCluster.instant_notified_at.is_not(None) | JobCluster.digest_notified_at.is_not(None),
        ).group_by(CoverLetter.cluster_id).order_by(func.max(JobCluster.overall_score).desc()).limit(limit)).all()
        cards = []
        for cid in cids:
            card = job_card(s, s.get(JobCluster, cid))
            card["letter"] = letter_card(s, card)
            cards.append(card)
    sent = 0
    for card in cards:
        subject = f"[Job Radar] Cover letter: {_named(card)}"
        intro = ("A cover letter for this job, in English: the email version is below, the PDF version is attached. "
                 "Every claim was checked against your CV.")
        html = render("email/jobs.html", heading="Cover letter", intro=intro, cards=[card])
        status = send_email(subject, html, to_text([card], "Cover letter"), kind="letter", cluster_ids=[card["id"]],
                            attachments=_letter_attachments([card]))
        if status == "failed":
            break  # SMTP trouble: try again on the next tick
        mark_emailed([card["id"]])
        sent += 1
    return sent


def digest_stats(s: Session, since) -> dict:
    new_by_source = s.execute(
        select(Source.name, func.count()).join(Posting, Posting.source_id == Source.id)
        .where(Posting.first_seen_at >= since, Posting.is_baseline.is_(False)).group_by(Source.name)
    ).all()
    unhealthy = s.execute(select(Source.name, Source.health, Source.health_reason).where(
        Source.enabled.is_(True), Source.health.in_(("degraded", "broken")))).all()
    pending = s.scalar(select(func.count()).select_from(LLMTask).where(LLMTask.status == "pending")) or 0
    return {"new_by_source": [(n, c) for n, c in new_by_source], "unhealthy": [tuple(r) for r in unhealthy], "pending": pending}


def send_daily_digest(force: bool = False) -> int:
    from jobradar.fetch.accounts import account_warnings

    th = config().thresholds
    warnings = account_warnings()  # provider APIs: outside the DB session
    with session_scope() as s:
        state = get_state(s, "digest")
        from jobradar.util import parse_dt

        since = parse_dt(state.get("last_at")) or (utcnow() - timedelta(days=1))
        q = _visible(select(JobCluster)).where(
            JobCluster.overall_score >= th.digest_min, JobCluster.is_evergreen.is_(False),
            JobCluster.instant_notified_at.is_(None), JobCluster.digest_notified_at.is_(None),
        )
        # Already-open jobs (from a source's first scrape) wait for the one-time baseline digest. After it, the ones
        # it didn't include (rated later, or at companies tracked since) come here instead of never being emailed.
        if not get_state(s, "baseline_digest").get("sent"):
            q = q.where(JobCluster.is_baseline.is_(False))
        clusters = s.scalars(q.order_by(JobCluster.is_baseline, JobCluster.overall_score.desc()).limit(40)).all()
        stats = {**digest_stats(s, since), "warnings": warnings}
        cards = _with_letters(s, [{**job_card(s, c), "already_open": c.is_baseline} for c in clusters])
        ids = [c.id for c in clusters]
    if not cards and not stats["unhealthy"] and not warnings and not force:
        with session_scope() as s:
            set_state(s, "digest", {"last_at": utcnow().isoformat()})
        return 0
    subject = f"[Job Radar] Daily digest — {len(cards)} match{'es' if len(cards) != 1 else ''}"
    intro = "Good matches from the last day that weren't instant alerts."
    if any(c["already_open"] for c in cards):
        intro += " Jobs marked “already open” were posted earlier: they're at newly tracked companies or just finished rating."
    html = render("email/jobs.html", heading="Daily digest", intro=_intro(intro, cards), cards=cards, stats=stats)
    status = send_email(subject, html, to_text(cards, "Daily digest"), kind="digest", cluster_ids=ids,
                        attachments=_letter_attachments(cards))
    with session_scope() as s:
        if status != "failed":
            for c in s.scalars(select(JobCluster).where(JobCluster.id.in_(ids))):
                c.digest_notified_at = utcnow()
            set_state(s, "digest", {"last_at": utcnow().isoformat()})
    if status != "failed":
        _letters_sent(cards)
    return len(ids)


def baseline_ready(s: Session) -> bool:
    """The baseline digest waits until the baseline jobs are triaged and rated, so it's complete. If Claude has
    been stuck on that backlog for 36h (limits, outages), it goes out with what's rated so far."""
    if s.scalar(select(func.min(Posting.first_seen_at))) is None:
        return False
    pending, oldest = s.execute(
        select(func.count(), func.min(LLMTask.created_at)).select_from(LLMTask)
        .join(JobCluster, JobCluster.id == LLMTask.ref_id)
        .where(LLMTask.status.in_(("pending", "running")), LLMTask.kind.in_(("triage", "rating")),
               JobCluster.is_baseline.is_(True))
    ).one()
    return not pending or (oldest is not None and utcnow() - oldest > timedelta(hours=36))


def send_baseline_digest(force: bool = False, limit: int = 25) -> int:
    th = config().thresholds
    with session_scope() as s:
        if get_state(s, "baseline_digest").get("sent") and not force:
            return 0
        if not force and not baseline_ready(s):
            return 0
        clusters = s.scalars(_visible(select(JobCluster)).where(
            JobCluster.overall_score >= th.digest_min, JobCluster.is_baseline.is_(True), JobCluster.is_evergreen.is_(False),
        ).order_by(JobCluster.overall_score.desc()).limit(limit)).all()
        cards = _with_letters(s, [job_card(s, c) for c in clusters])
        ids = [c.id for c in clusters]
    subject = f"[Job Radar] Currently open matches — top {len(cards)}"
    intro = _intro("Job Radar's first full scan. From now on you'll hear about new postings, and about open jobs "
                   "that finish rating later or appear at newly tracked companies.", cards)
    html = render("email/jobs.html", heading="Already-open jobs that fit you", intro=intro, cards=cards)
    status = send_email(subject, html, to_text(cards, "Currently open matches"), kind="baseline", cluster_ids=ids,
                        attachments=_letter_attachments(cards))
    if status != "failed":
        with session_scope() as s:
            for c in s.scalars(select(JobCluster).where(JobCluster.id.in_(ids))):
                c.digest_notified_at = utcnow()  # so the daily digest doesn't repeat them
            set_state(s, "baseline_digest", {"sent": True, "at": utcnow().isoformat(), "count": len(ids)})
        _letters_sent(cards)
    return len(ids)


def send_provider_alerts(force: bool = False) -> int:
    """Email when the BrightData balance lasts only `budgets.balance_alert_days` more days, or another BrightData/Firecrawl
    limit will be reached within `budgets.runout_alert_days`, at the recent pace.

    Checked at most every 6 hours (the account APIs are free but slow); each limit is announced once per period
    (month, or Firecrawl billing period), the balance once until funds are added. `force` checks now and repeats limits
    already announced. Returns how many limits the email covered.
    """
    from jobradar.fetch.accounts import accounts

    b = config().budgets
    if max(b.balance_alert_days, b.runout_alert_days) <= 0:
        return 0
    now = utcnow()
    with session_scope() as s:
        state = get_state(s, "provider_alerts")
    checked = parse_dt(state.get("checked_at"))
    if not force and checked is not None and now - checked < timedelta(hours=6):
        return 0
    if not force and now.day == 1 and now.hour < 3:  # BrightData may still count in the old month (on Dec 1 until 01:38 at most)
        return 0
    sent: dict = dict(state.get("sent") or {})
    try:
        accs = accounts(max_age_s=0)
    except Exception:  # noqa: BLE001 - try again next time
        log.exception("provider account check failed")
        return 0
    seen: dict = state.get("brightdata") or {}  # as last read
    for a in accs:
        if a.spendable_usd is None:
            continue
        # Running low is news again once funds were added. Otherwise only if a week after the email it lasts well over a week:
        # the estimate alone jumps by days when it passes the 1st, with its new free requests.
        told, week = parse_dt(sent.get("brightdata:balance")), timedelta(days=b.balance_alert_days)
        longer = a.empty_on is None or a.empty_on - now > week + timedelta(days=2)
        if a.spendable_usd > seen.get("spendable_usd", a.spendable_usd) + 1 or (told and now - told > week and longer):
            sent.pop("brightdata:balance", None)
        seen = {"at": now.isoformat(), "spendable_usd": a.spendable_usd, "held_usd": a.balance_usd - a.spendable_usd,
                "empty_on": a.empty_on.isoformat() if a.empty_on else None, "pace": a.pace}
    due = [r for a in accs for r in a.runouts
           if r.within > 0 and r.when - now <= timedelta(days=r.within) and (force or r.key not in sent)]
    status = None
    if due:
        due.sort(key=lambda r: (r.key != "brightdata:balance", r.when))
        names = sorted({r.key.split(":")[0].replace("brightdata", "BrightData").replace("firecrawl", "Firecrawl")
                        for r in due})
        subject = f"[Job Radar] {' and '.join(names)} running low: first limit around {due[0].when:%b %d}"
        heading, intro = "Provider limits running low", "At the recent pace, these limits are close. "
        if balance := next((r for r in due if r.key == "brightdata:balance"), None):
            left = max(round((balance.when - now) / timedelta(days=1)), 0)
            subject = f"[Job Radar] BrightData balance: about {left} day{'s' if left != 1 else ''} left"
            heading, intro = "Add funds to BrightData", ""
        intro += "The Usage page and `uv run jobradar usage` show the details."
        html = render("email/jobs.html", heading=heading, intro=intro, cards=[],
                      stats={"new_by_source": [], "unhealthy": [], "pending": 0, "warnings": [r.message for r in due]})
        text = "\n\n".join([intro, *(r.message for r in due)])
        status = send_email(subject, html, text, kind="limits")
        if status != "failed":
            sent.update({r.key: now.isoformat() for r in due})
    # forget announcements after two months, so the state stays small
    sent = {k: v for k, v in sent.items() if (parse_dt(v) or now) > now - timedelta(days=62)}
    with session_scope() as s:
        set_state(s, "provider_alerts", {"checked_at": now.isoformat(), "sent": sent, "brightdata": seen})
    return len(due) if status and status != "failed" else 0


def send_test_email() -> str:
    html = render("email/jobs.html", heading="Job Radar test email", intro="If you can read this, email alerts work.", cards=[])
    return send_email("[Job Radar] Test email", html, "If you can read this, email alerts work.", kind="test")


def outbox_dir() -> Path:
    return data_dir() / "outbox"
