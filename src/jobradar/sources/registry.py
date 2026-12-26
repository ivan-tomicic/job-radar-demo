"""Built-in sources (boards + remote boards) and syncing them into the DB.

Company careers/ATS sources are created by discovery, not listed here.
"""

from __future__ import annotations

from copy import deepcopy

from sqlalchemy import select

from jobradar.db.models import Source
from jobradar.db.session import session_scope
from jobradar.settings import config, load_profile
from jobradar.util import utcnow

# LinkedIn keyword search supports boolean OR (verified 2026-11-12); three broad queries cover Croatian dev roles.
# It matches the keywords anywhere in the ad: searches for QA/ops, data/security and SAP/product roles found 2 more IT
# ads in 195 (2026-12-23). For a guest the job-function filter (f_F) does nothing, and no keywords stops at 80 ads.
LINKEDIN_HR_QUERIES = [
    {"name": "dev", "keywords": 'developer OR programer OR programmer OR "software engineer" OR "software developer"'},
    {"name": "roles", "keywords": 'backend OR frontend OR "full stack" OR fullstack OR "full-stack" OR devops OR "data engineer"'},
    {"name": "stack", "keywords": 'java OR python OR javascript OR typescript OR react OR angular OR ".net" OR kotlin OR golang OR node.js'},
]
LINKEDIN_REMOTE_QUERIES = [
    # Remote roles LinkedIn shows to Croatia-based people (employer allows Croatia).
    {"name": "remote-hr", "keywords": 'developer OR "software engineer" OR backend OR "full stack"', "location": "Croatia", "remote": True, "mode": "remote_eu"},
    # EU-wide remote, narrowed to the candidate's stack to keep volume sane.
    {"name": "remote-eu", "keywords": '(python OR java OR typescript OR react) AND (developer OR engineer)', "location": "European Union", "remote": True, "mode": "remote_eu"},
]

BUILTIN_SOURCES: list[dict] = [
    {
        "key": "linkedin:hr",
        "name": "LinkedIn — Croatia",
        "kind": "board",
        "adapter": "linkedin",
        "mode": "hr",
        "priority": 90,
        "cadence_minutes": 6 * 60,
        # A weekday's searches return 50-80 ads from the last day, by relevance: 4 pages left a third of them unread
        # in every run (measured 2026-12-23). A search stops by itself at its last page.
        "config": {"queries": LINKEDIN_HR_QUERIES, "time_range": "r86400", "max_pages": 10,
                   "baseline_time_range": "r604800", "baseline_max_pages": 8, "stale_days": 30},
    },
    {
        "key": "mojposao:it",
        "name": "MojPosao — IT, telekomunikacije",
        "kind": "board",
        "adapter": "mojposao",
        "mode": "hr",
        "priority": 90,
        "cadence_minutes": 6 * 60,
        "config": {"positions": [11], "max_pages": 10},
    },
    {
        "key": "posaohr:it",
        "name": "Posao.hr — Informatika i telekomunikacije",
        "kind": "board",
        "adapter": "posaohr",
        "mode": "hr",
        "priority": 85,
        "cadence_minutes": 6 * 60,
        "config": {"category": "informatika-i-telekomunikacije", "full_listing_every_hours": 24, "max_pages": 12},
    },
    {
        "key": "joberty:hr",
        "name": "Joberty — Croatia",
        "kind": "board",
        "adapter": "joberty",
        "mode": "hr",
        "priority": 85,
        "cadence_minutes": 12 * 60,
        "config": {"location": "Croatia", "max_pages": 15},
    },
    {
        "key": "itjobscroatia:hr",
        "name": "itjobscroatia.com",
        "kind": "board",
        "adapter": "itjobscroatia",
        "mode": "hr",
        "priority": 85,
        "cadence_minutes": 12 * 60,
        # The board keeps ads listed for years (on 2026-12-20 all 147 were from 2021 to January 2026, none added
        # since 16 Nov): an ad posted more than 120 days ago is closed and never reopened.
        "config": {"max_pages": 25, "full_listing_every_hours": 24, "max_age_days": 120},
    },
    {
        # jobs.workable.com: Workable's own job search (verified 2026-11-29), so companies on Workable that nobody
        # added are covered too. ~160 Croatian postings, 20 a page, full descriptions included.
        "key": "workablejobs:hr",
        "name": "Workable job search — Croatia",
        "kind": "board",
        "adapter": "workable_search",
        "mode": "hr",
        "priority": 80,
        "cadence_minutes": 12 * 60,
        "config": {"location": "Croatia", "max_pages": 15, "full_listing_every_hours": 24},
    },
    {
        # cybersecurityjobsite.com: a UK board for security jobs (verified 2026-12-20, added on request). Its Croatia
        # page held 22 jobs, all copies of ads posted elsewhere: 9 were open here already, 12 were new (10 of them
        # EPAM's). A daily read is plenty: two list pages, and a detail page for each new IT job.
        "key": "cybersecurityjobsite:hr",
        "name": "CyberSecurityJobsite — Croatia",
        "kind": "board",
        "adapter": "cybersecurityjobsite",
        "mode": "hr",
        "priority": 60,
        "cadence_minutes": 24 * 60,
        "config": {"path": "/jobs/croatia/", "max_pages": 5},
    },
    {
        "key": "linkedin:remote",
        "name": "LinkedIn — remote (Croatia-eligible + EU)",
        "kind": "board",
        "adapter": "linkedin",
        "mode": "remote_eu",
        "priority": 70,
        "cadence_minutes": 12 * 60,
        "config": {"queries": LINKEDIN_REMOTE_QUERIES, "time_range": "r86400", "max_pages": 3,
                   "baseline_time_range": "r604800", "baseline_max_pages": 4, "stale_days": 30},
    },
]


def _merge(base: dict, override: dict) -> dict:
    out = deepcopy(base)
    for k, v in override.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def sync_builtin_sources() -> int:
    """Insert/update built-in sources. Runtime state (health, schedule, baseline) is never reset.

    Remote-EU sources are enabled only when the profile's mode is `hr_plus_remote_eu`.
    """
    from jobradar.sources.remote import REMOTE_SOURCES  # remote boards (phase 3)

    profile = load_profile()
    overrides = config().sources
    remote_on = profile.mode == "hr_plus_remote_eu"
    n = 0
    with session_scope() as s:
        for spec in BUILTIN_SOURCES + REMOTE_SOURCES:
            cfg = _merge(spec["config"], overrides.get(spec["key"], {}).get("config", {}))
            enabled = overrides.get(spec["key"], {}).get("enabled", True) and (spec["mode"] == "hr" or remote_on)
            src = s.scalar(select(Source).where(Source.key == spec["key"]))
            if src is None:
                src = Source(key=spec["key"], next_run_at=utcnow())
                s.add(src)
            src.name = spec["name"]
            src.kind = spec["kind"]
            src.adapter = spec["adapter"]
            src.mode = spec["mode"]
            src.priority = spec["priority"]
            src.cadence_minutes = overrides.get(spec["key"], {}).get("cadence_minutes", spec["cadence_minutes"])
            src.config = cfg
            src.enabled = enabled
            n += 1
    return n
