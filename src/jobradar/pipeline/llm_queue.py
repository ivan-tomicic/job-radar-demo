"""Claude work queue: Haiku triage of every prefiltered job, Opus rating of the shortlist.

Tasks live in the `llm_queue` table, so a usage-limit error or a crash only defers work.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from jobradar.agent.prompts import (
    METRICS,
    RATING_PROMPT_VERSION,
    RATING_SCHEMA,
    ROLE_SCHEMA,
    ROLES,
    TRIAGE_PROMPT_VERSION,
    TRIAGE_SCHEMA,
    postings_message,
    rating_system,
    role_system,
    triage_system,
)
from jobradar.agent.runner import ClaudeDeferred, items_today, run_claude
from jobradar.db.models import Evaluation, JobCluster, LLMTask, Posting, Source, TriageResult
from jobradar.db.session import session_scope
from jobradar.pipeline.ingest import enqueue
from jobradar.settings import Profile, config, load_profile
from jobradar.util import clean_text, utcnow

log = logging.getLogger(__name__)

# Injected in tests: (prompt, kind, model, system, schema, effort, items) -> structured data
ClaudeFn = Callable[..., Any]


def _claude(**kw) -> Any:
    return run_claude(**kw).data


# ------------------------------------------------------------------ job payloads for prompts

# How much of an ad triage reads: the whole ad nearly always (the median IT ad is ~3,700 characters, few pass
# 10,000). Salary, languages, remote policy and the years asked often come late in an ad.
TRIAGE_DESC_CHARS = 12_000
RATING_DESC_CHARS = 8_500  # Opus, 6 jobs a call
COVER_LETTER_DESC_CHARS = 10_000  # Opus, one job


def job_payload(s: Session, cluster: JobCluster, *, desc_limit: int) -> dict:
    postings = s.scalars(select(Posting).where(Posting.cluster_id == cluster.id)).all()
    best = s.get(Posting, cluster.best_posting_id) if cluster.best_posting_id else (postings[0] if postings else None)
    if best is None:
        return {"key": f"j{cluster.id}", "title": cluster.title}
    sources = sorted({s.get(Source, p.source_id).name for p in postings})
    salary = None
    if best.salary_min or best.salary_max:
        salary = f"{best.salary_min or '?'}–{best.salary_max or '?'} {best.salary_currency or ''} /{best.salary_period or '?'}"
    elif best.salary_text:
        salary = best.salary_text
    return {
        "key": f"j{cluster.id}",
        "title": best.title,
        "company": best.company_name,
        "location": best.location,
        "city": best.city,
        "country": best.country,
        "work_mode_hint": best.remote_type,
        "employment_type": best.employment_type,
        "seniority_hint": best.seniority,
        "salary": salary,
        "posted": best.posted_at.date().isoformat() if best.posted_at else None,
        "listed_on": sources,
        "tags": (best.tags or [])[:15],
        "extra": {k: v for k, v in (best.raw or {}).items()
                  if k in ("required_experience_years", "languages", "position", "industry", "criteria", "company_rate")},
        "description": clean_text(best.description, desc_limit) if best.description else "(no description available)",
    }


# ------------------------------------------------------------------ queue mechanics


def _pick(kind: str, n: int) -> list[int]:
    now = utcnow()
    with session_scope() as s:
        # recover tasks stuck in "running" after a crash
        for t in s.scalars(select(LLMTask).where(LLMTask.kind == kind, LLMTask.status == "running",
                                                 LLMTask.updated_at < now - timedelta(hours=1))):
            t.status = "pending"
        tasks = s.scalars(
            select(LLMTask)
            .where(LLMTask.kind == kind, LLMTask.status == "pending",
                   (LLMTask.not_before.is_(None)) | (LLMTask.not_before <= now))
            .order_by(LLMTask.priority.desc(), LLMTask.id)
            .limit(n)
        ).all()
        for t in tasks:
            t.status = "running"
            t.attempts += 1
        return [t.id for t in tasks]


def _finish(task_ids: list[int], *, status: str, error: str | None = None, not_before=None) -> None:
    with session_scope() as s:
        for t in s.scalars(select(LLMTask).where(LLMTask.id.in_(task_ids))):
            if status == "retry":
                t.status = "failed" if t.attempts >= 3 else "pending"
                t.not_before = utcnow() + timedelta(minutes=30 * t.attempts)
            elif status == "deferred":
                t.status = "pending"
                t.attempts = max(0, t.attempts - 1)
                t.not_before = not_before
            else:
                t.status = status
            t.last_error = error


def pending_count(kind: str) -> int:
    from sqlalchemy import func

    with session_scope() as s:
        return int(s.scalar(select(func.count()).select_from(LLMTask).where(
            LLMTask.kind == kind, LLMTask.status.in_(("pending", "running")))) or 0)


# ------------------------------------------------------------------ triage


def _clamp(v: Any, lo: int = 1, hi: int = 10) -> int | None:
    try:
        return max(lo, min(hi, int(round(float(v)))))
    except (TypeError, ValueError):
        return None


EXTRACT_KEYS = ("is_software_role", "stack", "seniority", "years_required", "remote_policy", "eligible_from_croatia",
                "languages_required", "salary_eur_month_min", "salary_eur_month_max")
TRIAGE_KEYS = (*EXTRACT_KEYS, "role")  # triage also names the kind of work


def triage_batch(*, profile: Profile | None = None, claude: ClaudeFn | None = None) -> dict:
    """Triage one batch. Returns {'done': n, 'shortlisted': k} or {'stopped': reason}."""
    cfg = config().claude
    profile = profile or load_profile()
    claude = claude or _claude
    if items_today("triage") >= cfg.max_triage_calls_per_day * cfg.triage_batch_size:
        return {"stopped": "daily triage cap reached"}
    task_ids = _pick("triage", cfg.triage_batch_size)
    allowance = cfg.max_triage_calls_per_day * cfg.triage_batch_size - RETRIAGE_RESERVE
    if len(task_ids) < cfg.triage_batch_size and items_today("triage") + cfg.triage_batch_size <= allowance:
        task_ids += _pick("retriage", cfg.triage_batch_size - len(task_ids))  # new jobs first
    if not task_ids:
        return {"done": 0, "shortlisted": 0}
    with session_scope() as s:
        tasks = s.scalars(select(LLMTask).where(LLMTask.id.in_(task_ids))).all()
        clusters = {t.ref_id: s.get(JobCluster, t.ref_id) for t in tasks}
        jobs = [job_payload(s, c, desc_limit=TRIAGE_DESC_CHARS) for c in clusters.values() if c is not None]
    if not jobs:
        _finish(task_ids, status="done")
        return {"done": 0, "shortlisted": 0}
    try:
        data = claude(
            prompt=postings_message(jobs, instruction="Triage these job postings."),
            kind="triage", model=cfg.triage_model, system=triage_system(profile), schema=TRIAGE_SCHEMA,
            effort=cfg.triage_effort, max_turns=3, items=len(jobs),
        )
    except ClaudeDeferred as e:
        _finish(task_ids, status="deferred", error=str(e), not_before=e.retry_at)
        return {"stopped": str(e)}
    except Exception as e:  # noqa: BLE001
        _finish(task_ids, status="retry", error=f"{type(e).__name__}: {e}"[:1000])
        return {"stopped": f"error: {e}"}

    results = {r.get("key"): r for r in (data or {}).get("results", []) if isinstance(r, dict)}
    shortlist_min = config().thresholds.triage_shortlist_min
    shortlisted = 0
    missing: list[int] = []
    with session_scope() as s:
        for t in s.scalars(select(LLMTask).where(LLMTask.id.in_(task_ids))):
            r = results.get(f"j{t.ref_id}")
            cluster = s.get(JobCluster, t.ref_id)
            if r is None or cluster is None:
                missing.append(t.id)
                continue
            score = _clamp(r.get("triage_score")) or 1
            s.add(TriageResult(
                cluster_id=cluster.id, model=cfg.triage_model, prompt_version=TRIAGE_PROMPT_VERSION,
                profile_version=profile.version, score=score, relevant=bool(r.get("relevant")) and score >= shortlist_min,
                reason=(r.get("reason") or "")[:500], extracted={k: r.get(k) for k in TRIAGE_KEYS},
            ))
            cluster.triage_score = score
            t.status = "done"
            if t.kind == "retriage" and s.scalar(select(Evaluation.id).where(Evaluation.cluster_id == cluster.id)
                                                 .limit(1)) is not None:
                continue  # triaged again to refresh its fields: a job already rated keeps its rating
            if score >= shortlist_min and cluster.status == "open":
                prio = 50 if cluster.is_baseline else 70
                if enqueue(s, "rating", cluster.id, priority=prio + score):
                    shortlisted += 1
    if missing:
        _finish(missing, status="retry", error="no triage result returned for this posting")
    return {"done": len(task_ids) - len(missing), "shortlisted": shortlisted}


RETRIAGE_PRIORITY = 10
RETRIAGE_RESERVE = 200  # of the day's triage allowance (items), kept for new jobs while re-triage runs


def queue_retriage(*, longer_than: int = 0, dry_run: bool = False) -> dict:
    """Queue for triage again the open IT jobs whose latest triage is from an older triage prompt
    (`TRIAGE_PROMPT_VERSION`), if their ad is longer than `longer_than` characters (an ad that fit in what the old
    prompt read gains nothing). They run as "retriage" tasks in the tick's triage: after new jobs, and only while
    the day's triage allowance has `RETRIAGE_RESERVE` items left. A job already rated keeps its rating; one that
    now makes the shortlist goes to rating. Returns counts."""
    latest = select(func.max(TriageResult.id)).group_by(TriageResult.cluster_id)
    out = {"queued": 0, "short_ad": 0, "already_queued": 0}
    with session_scope() as s:
        queued = set(s.scalars(select(LLMTask.ref_id).where(LLMTask.kind.in_(("triage", "retriage")),
                                                            LLMTask.status.in_(("pending", "running")))))
        rows = s.execute(
            select(JobCluster).join(TriageResult, TriageResult.cluster_id == JobCluster.id)
            .where(TriageResult.id.in_(latest), TriageResult.prompt_version != TRIAGE_PROMPT_VERSION,
                   JobCluster.status == "open", JobCluster.prefilter_pass.is_(True))
            .order_by(JobCluster.id)).scalars().all()
        for c in rows:
            best = s.get(Posting, c.best_posting_id) if c.best_posting_id else None
            if c.id in queued:
                out["already_queued"] += 1
            elif len(clean_text(best.description if best else None)) <= longer_than:
                out["short_ad"] += 1
            else:
                out["queued"] += 1
                if not dry_run:
                    enqueue(s, "retriage", c.id, priority=RETRIAGE_PRIORITY)
    return out


def label_roles(*, batch_size: int = 40, limit: int | None = None, claude: ClaudeFn | None = None,
                progress: Callable[[int, int, int], None] | None = None) -> dict:
    """Name the kind of work (`role`) of the open IT jobs triaged before triage named it: Haiku, `batch_size` jobs a
    call, title + stack + the start of the description. The role goes into the job's latest triage result, so a run
    that stops (usage window, error) continues where it left off. `progress(done, total, labelled)` after each call."""
    cfg = config().claude
    claude = claude or _claude
    latest = select(func.max(TriageResult.id)).group_by(TriageResult.cluster_id)
    with session_scope() as s:
        todo = [tid for tid, x in s.execute(
            select(TriageResult.id, TriageResult.extracted).join(JobCluster, JobCluster.id == TriageResult.cluster_id)
            .where(JobCluster.status == "open", JobCluster.prefilter_pass.is_(True), TriageResult.id.in_(latest))
            .order_by(TriageResult.id)) if not (x or {}).get("role")]
    todo = todo[:limit] if limit is not None else todo
    labelled = failed = 0
    for start in range(0, len(todo), batch_size):
        ids = todo[start:start + batch_size]
        with session_scope() as s:
            jobs = []
            for tr in s.scalars(select(TriageResult).where(TriageResult.id.in_(ids))):
                c = s.get(JobCluster, tr.cluster_id)
                best = s.get(Posting, c.best_posting_id) if c.best_posting_id else None
                jobs.append({"key": f"j{c.id}", "title": c.title, "company": best.company_name if best else None,
                             "stack": (tr.extracted or {}).get("stack") or [],
                             "description": clean_text(best.description, 500) if best and best.description else ""})
        try:
            data = claude(prompt=postings_message(jobs, instruction="Name the kind of work of each posting."),
                          kind="label", model=cfg.triage_model, system=role_system(), schema=ROLE_SCHEMA,
                          effort=cfg.triage_effort, max_turns=3, items=len(jobs))
        except ClaudeDeferred as e:
            return {"labelled": labelled, "failed": failed, "left": len(todo) - start, "stopped": str(e)}
        except Exception as e:  # noqa: BLE001 - one failed call skips its jobs; the next run retries them
            log.warning("role labelling failed for %d jobs: %s", len(ids), e)
            data = None
        roles = {r.get("key"): r.get("role") for r in (data or {}).get("results", [])
                 if isinstance(r, dict) and r.get("role") in ROLES}
        with session_scope() as s:
            for tr in s.scalars(select(TriageResult).where(TriageResult.id.in_(ids))):
                role = roles.get(f"j{tr.cluster_id}")
                if role:
                    tr.extracted = {**(tr.extracted or {}), "role": role}  # a new dict: SQLAlchemy sees the change
                    labelled += 1
                else:
                    failed += 1
        if progress:
            progress(start + len(ids), len(todo), labelled)
    return {"labelled": labelled, "failed": failed, "left": 0, "stopped": None}


# ------------------------------------------------------------------ rating


def weighted_overall(scores: dict[str, Any], weights: dict[str, float]) -> float:
    total, wsum = 0.0, 0.0
    for m, w in weights.items():
        v = scores.get(m)
        if v is None:
            continue  # e.g. compensation not stated → renormalise over the rest
        total += float(v) * w
        wsum += w
    return round(total / wsum, 2) if wsum else 0.0


DEALBREAKER_CAP = 4.0


def final_score(scores: dict[str, Any], weights: dict[str, float], *, verdict: str | None,
                dealbreaker: bool) -> float:
    """The overall score: the weighted average of the metric scores, bounded by a dealbreaker and by Claude's own
    verdict. Without the verdict bound, a strong stack and location outweigh "8+ years required" (seniority_fit 2)
    and a job Claude says to skip lands in an instant alert with a cover letter."""
    th = config().thresholds
    overall = weighted_overall(scores, weights)
    if dealbreaker:
        overall = min(overall, DEALBREAKER_CAP)
    cap = {"skip": th.skip_score_cap, "maybe": th.maybe_score_cap}.get(verdict or "")
    return min(overall, cap) if cap is not None else overall


def rescore(profile: Profile | None = None) -> dict:
    """Recompute every rated job's overall score from its latest rating, with the current weights and caps (after
    editing the weights in profile.yaml, or an upgrade that changes the scoring). No Claude calls. Scores that rise
    above a threshold count as new matches (digest, cover letter). Jobs whose score was cleared for a fresh look
    (their full description arrived after the rating) are left alone."""
    profile = profile or load_profile()
    changed, up, down = 0, 0, 0
    with session_scope() as s:
        latest = (select(Evaluation.cluster_id, func.max(Evaluation.id).label("eid"))
                  .group_by(Evaluation.cluster_id).subquery())
        for cluster, ev in s.execute(select(JobCluster, Evaluation).join(latest, latest.c.cluster_id == JobCluster.id)
                                     .join(Evaluation, Evaluation.id == latest.c.eid)
                                     .where(JobCluster.overall_score.is_not(None))).all():
            x = ev.extracted or {}
            new = final_score(ev.scores or {}, profile.weights, verdict=ev.verdict,
                              dealbreaker=bool(x.get("dealbreaker_hit") or x.get("dealbreaker")))
            if cluster.overall_score != new:
                up += new > cluster.overall_score
                down += new < cluster.overall_score
                cluster.overall_score, cluster.verdict = new, ev.verdict
                changed += 1
    return {"rescored": changed, "up": up, "down": down}


def rate_batch(*, profile: Profile | None = None, claude: ClaudeFn | None = None) -> dict:
    cfg = config().claude
    profile = profile or load_profile()
    claude = claude or _claude
    if items_today("rating") >= cfg.max_ratings_per_day:
        return {"stopped": "daily rating cap reached"}
    n = min(cfg.rating_batch_size, max(1, cfg.max_ratings_per_day - items_today("rating")))
    task_ids = _pick("rating", n)
    if not task_ids:
        return {"done": 0}
    with session_scope() as s:
        tasks = s.scalars(select(LLMTask).where(LLMTask.id.in_(task_ids))).all()
        jobs = [job_payload(s, c, desc_limit=RATING_DESC_CHARS) for c in (s.get(JobCluster, t.ref_id) for t in tasks) if c is not None]
    if not jobs:
        _finish(task_ids, status="done")
        return {"done": 0}
    try:
        data = claude(
            prompt=postings_message(jobs, instruction="Rate each of these job postings for the candidate."),
            kind="rating", model=cfg.rating_model, system=rating_system(profile), schema=RATING_SCHEMA,
            effort=cfg.rating_effort, max_turns=3, items=len(jobs),
        )
    except ClaudeDeferred as e:
        _finish(task_ids, status="deferred", error=str(e), not_before=e.retry_at)
        return {"stopped": str(e)}
    except Exception as e:  # noqa: BLE001
        _finish(task_ids, status="retry", error=f"{type(e).__name__}: {e}"[:1000])
        return {"stopped": f"error: {e}"}

    results = {r.get("key"): r for r in (data or {}).get("results", []) if isinstance(r, dict)}
    done, missing = 0, []
    with session_scope() as s:
        for t in s.scalars(select(LLMTask).where(LLMTask.id.in_(task_ids))):
            r = results.get(f"j{t.ref_id}")
            cluster = s.get(JobCluster, t.ref_id)
            if r is None or cluster is None:
                missing.append(t.id)
                continue
            scores = {m: _clamp((r.get("scores") or {}).get(m)) for m in METRICS}
            verdict = r.get("verdict") if r.get("verdict") in ("apply", "maybe", "skip") else "maybe"
            dealbreaker = bool(r.get("dealbreaker_hit"))
            overall = final_score(scores, profile.weights, verdict=verdict, dealbreaker=dealbreaker)
            s.add(Evaluation(
                cluster_id=cluster.id, model=cfg.rating_model, prompt_version=RATING_PROMPT_VERSION,
                profile_version=profile.version, scores=scores, overall=overall, verdict=verdict,
                summary=(r.get("summary") or "")[:2000],
                red_flags=[str(x)[:300] for x in (r.get("red_flags") or [])][:5],
                extracted={**{k: r.get(k) for k in EXTRACT_KEYS},
                           "highlights": [str(x)[:300] for x in (r.get("highlights") or [])][:5],
                           "dealbreaker_hit": dealbreaker,
                           "dealbreaker": r.get("dealbreaker_reason") if dealbreaker else None},
            ))
            cluster.overall_score, cluster.verdict = overall, verdict
            letters = config().cover_letters
            if letters.enabled and overall >= letters.min_score and cluster.status == "open":
                enqueue(s, "cover_letter", cluster.id, priority=60)  # written next, before the alert goes out
            t.status = "done"
            done += 1
    if missing:
        _finish(missing, status="retry", error="no rating returned for this posting")
    return {"done": done}


def drain(*, max_triage_batches: int = 20, max_rating_batches: int = 10, claude: ClaudeFn | None = None) -> dict:
    """Process the queue until empty, capped, or deferred. Triage first so the shortlist fills up."""
    out = {"triaged": 0, "shortlisted": 0, "rated": 0, "stopped": None}
    profile = load_profile()
    for _ in range(max_triage_batches):
        r = triage_batch(profile=profile, claude=claude)
        if "stopped" in r:
            out["stopped"] = r["stopped"]
            break
        out["triaged"] += r["done"]
        out["shortlisted"] += r["shortlisted"]
        if r["done"] == 0:
            break
    if out["stopped"] and "cap" not in str(out["stopped"]):
        return out
    for _ in range(max_rating_batches):
        r = rate_batch(profile=profile, claude=claude)
        if "stopped" in r:
            out["stopped"] = r["stopped"]
            break
        out["rated"] += r["done"]
        if r["done"] == 0:
            break
    return out
