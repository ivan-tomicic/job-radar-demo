"""Prompts and JSON schemas for triage (Haiku 5.5) and rating (Opus 5.5).

System prompts are kept byte-stable per profile version so the prompt prefix caches across batches;
everything that varies (the postings) goes into the user message.
"""

from __future__ import annotations

from jobradar.settings import Profile

TRIAGE_PROMPT_VERSION = "t3"  # t2: names the job's `role`; t3: reads up to 12,000 characters of the ad, not 1,500
RATING_PROMPT_VERSION = "r2"

SENIORITY = ["intern", "junior", "medior", "senior", "lead", "unknown"]
REMOTE = ["onsite", "hybrid", "remote", "unknown"]
# The kind of work (the market page's "Kinds of IT jobs"): triage names it; `jobradar dev label-roles` names it for
# jobs triaged before it asked. Key -> label.
ROLES = {
    "backend": "Backend", "frontend": "Frontend", "fullstack": "Full-stack", "mobile": "Mobile",
    "data": "Data & analytics", "ml_ai": "ML & AI", "devops": "DevOps & cloud", "qa": "QA & testing",
    "embedded": "Embedded & hardware", "security": "Security", "erp": "ERP & business systems",
    "it_support": "IT support & admin", "product": "Product, project & design", "software_other": "Other development",
    "other": "Other or not IT",
}
ROLE_RULE = """`role`: the main kind of work. backend; frontend; fullstack (both in one role); mobile (iOS, Android,
Flutter, React Native); data (data engineering, BI, data analysis, databases); ml_ai (machine learning, AI, LLMs, data
science); devops (DevOps, cloud, platform, SRE); qa (testing, test automation); embedded (embedded software, firmware,
FPGA, hardware); security; erp (SAP, Dynamics, Salesforce and other business systems, their consultants included);
it_support (helpdesk, system and network administration); product (product or project management, business analysis,
scrum master, UX/UI design); software_other (other software development: games, desktop, a "software engineer" with no
clear focus); other (anything else, jobs that aren't IT included). Judge by the title first, then the stack."""

_EXTRACT_PROPS = {
    "is_software_role": {"type": "boolean"},
    "stack": {"type": "array", "items": {"type": "string"}},
    "seniority": {"type": "string", "enum": SENIORITY},
    "years_required": {"type": ["number", "null"]},
    "remote_policy": {"type": "string", "enum": REMOTE},
    "eligible_from_croatia": {"type": "string", "enum": ["yes", "no", "unclear"]},
    "languages_required": {"type": "array", "items": {"type": "string"}},
    "salary_eur_month_min": {"type": ["number", "null"]},
    "salary_eur_month_max": {"type": ["number", "null"]},
}

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "triage_score": {"type": "integer"},
                    "relevant": {"type": "boolean"},
                    "reason": {"type": "string"},
                    **_EXTRACT_PROPS,
                    "role": {"type": "string", "enum": list(ROLES)},
                },
                "required": ["key", "triage_score", "relevant", "reason", *_EXTRACT_PROPS.keys(), "role"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}

ROLE_SCHEMA = {  # `jobradar dev label-roles`: the role alone, for jobs triaged before triage named it
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"key": {"type": "string"}, "role": {"type": "string", "enum": list(ROLES)}},
                "required": ["key", "role"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}

METRICS = ["tech_fit", "role_fit", "seniority_fit", "location_fit", "remote_fit", "compensation",
           "company_quality", "growth", "language_fit"]

RATING_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "scores": {
                        "type": "object",
                        "properties": {m: {"type": ["integer", "null"] if m == "compensation" else "integer"} for m in METRICS},
                        "required": METRICS,
                        "additionalProperties": False,
                    },
                    "dealbreaker_hit": {"type": "boolean"},
                    "dealbreaker_reason": {"type": ["string", "null"]},
                    "verdict": {"type": "string", "enum": ["apply", "maybe", "skip"]},
                    "summary": {"type": "string"},
                    "highlights": {"type": "array", "items": {"type": "string"}},
                    "red_flags": {"type": "array", "items": {"type": "string"}},
                    **_EXTRACT_PROPS,
                },
                "required": ["key", "scores", "dealbreaker_hit", "dealbreaker_reason", "verdict", "summary",
                             "highlights", "red_flags", *_EXTRACT_PROPS.keys()],
                "additionalProperties": False,
            },
        }
    },
    "required": ["results"],
    "additionalProperties": False,
}


def _cv(profile: Profile, limit: int) -> str:
    cv = (profile.cv_markdown or "").strip()
    return cv if len(cv) <= limit else cv[:limit].rsplit("\n", 1)[0] + "\n…"


def triage_system(profile: Profile) -> str:
    return f"""You screen job postings for one candidate and decide which deserve a detailed review.

# Candidate
{profile.summary_for_prompt()}

## CV (condensed)
{_cv(profile, 3500)}

# How to score `triage_score` (1-10)
- 9-10: a software development role that clearly matches the candidate's stack, seniority and location constraints.
- 7-8: a software role with a good partial match (real stack overlap, or a plausible stretch in seniority).
- 5-6: borderline or under-specified: software-adjacent, unclear seniority/stack, short description. Worth a closer look.
- 3-4: an IT role that is a poor fit: a different specialty (SAP/ABAP, networking, helpdesk, manual QA, embedded),
  far too senior (lead/architect, 6+ years), or on-site in a city the candidate can't commute to.
- 1-2: not a software/IT role at all, or excluded by one of the candidate's dealbreakers.
When information is missing, lean towards 5-6: a deeper review makes the final call, a wrong "1" loses the job forever.
`relevant` is true when triage_score >= 5. `reason`: at most 15 words.

# Extraction rules
Extract fields only from the posting itself (title, metadata, description). Use "unknown", null or [] when not stated.
`eligible_from_croatia`: "yes" if the job is in Croatia or explicitly remote for EU/Europe/CET/Croatia residents;
"no" if it requires living in a specific other country or a non-EU timezone/work permit; otherwise "unclear".
Salaries: convert to EUR per month if clearly stated (net if the posting says net, otherwise as given); else null.
{ROLE_RULE}
Return exactly one result per posting, using the posting's `key`."""


def role_system() -> str:
    return f"""You sort IT job postings by the kind of work they are.

{ROLE_RULE}
Return exactly one result per posting, using the posting's `key`."""


def rating_system(profile: Profile) -> str:
    w = ", ".join(f"{k} {v:.2f}" for k, v in profile.weights.items())
    return f"""You are a meticulous, honest career advisor. You rate job postings for one specific candidate so they can
decide where to apply. Be concrete and skeptical; never pad scores.

# Candidate
{profile.summary_for_prompt()}

## Full CV
{_cv(profile, 9000)}

# Rubric — score each metric 1-10 (10 = ideal for this candidate)
- tech_fit: overlap between the role's main stack and what the candidate has actually used professionally.
  Core-stack match (e.g. Python/FastAPI, Java/Spring, TypeScript/React, PostgreSQL) scores high; a learnable
  adjacent stack scores mid; an unrelated specialty scores low.
- role_fit: is the day-to-day work the kind of development the candidate targets?
- seniority_fit: the required level/years vs the candidate's experience. Matching level = 9-10. "Senior" with 5+ years
  required = 3-4. Lead/principal/architect = 1-3. Clearly below the candidate's level (intern/student) = 4-5.
- location_fit: Zagreb (or fully remote) = 9-10; hybrid elsewhere in Croatia = 4-6; on-site elsewhere in Croatia = 2-4;
  on-site abroad = 1.
- remote_fit: work-mode flexibility (fully remote/flexible hybrid high, strict on-site low).
- compensation: ONLY when a salary is stated, otherwise null. Compare it with the candidate's current net salary
  (convert gross/bruto to net first): clearly more (+20% or better) = 8-10; somewhat more (+5-20%) = 6-7; about the
  same = 4-5; less = 1-3, and say so in red_flags. If the posting doesn't say gross or net, use the likelier reading
  (Croatian boards usually quote net; international companies often quote gross) and mention the doubt. If the
  current salary isn't set, compare with the Zagreb market for this level.
- company_quality: product company with a real engineering culture and stability scores high; staff-augmentation/
  body-shop, unclear "projects for clients", or weak signals score lower. Use only what the posting and common
  knowledge support; say so in red_flags when uncertain.
- growth: learning, mentorship, interesting domain or technology, career trajectory.
- language_fit: 10 if Croatian/English suffice; low if another language (e.g. German) is required.

Set dealbreaker_hit=true (with dealbreaker_reason) if the posting violates any of the candidate's dealbreakers.
verdict: "apply" = strong match worth applying to soon; "maybe" = worth considering; "skip" = not a good use of time.
summary: 2-3 sentences addressed to the candidate ("You'd…"), stating the main reason for the verdict.
highlights: up to 3 short concrete positives. red_flags: up to 3 short concrete concerns (empty if none).
Also fill the extraction fields from the posting (unknown/null/[] when not stated).
The overall score is computed by the app from your metric scores with weights: {w}.
Return exactly one result per posting, using the posting's `key`."""


def postings_message(jobs: list[dict], *, instruction: str) -> str:
    import json

    return f"{instruction}\n\nPostings (JSON):\n" + json.dumps(jobs, ensure_ascii=False, indent=1)
