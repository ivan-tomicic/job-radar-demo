"""Cheap rule-based prefilter: is this posting an IT/software role in scope for the search mode?

It runs before detail fetches and before any LLM call, so it decides what costs money. It errs on the
side of letting borderline roles through — Haiku triage makes the real relevance call.
"""

from __future__ import annotations

import re

from jobradar.util import strip_accents

IT_TITLE = re.compile(
    r"develop|programer|programmer|software|softver|engineer|inzenjer|backend|back-end|frontend|front-end|"
    r"full[ -]?stack|devops|devsecops|\bsre\b|cloud|data (?:engineer|scientist|analyst)|machine learning|\bml\b|"
    r"\bai\b|\bllm|\bqa\b|tester|testing|test automation|automation|java|python|javascript|typescript|react|"
    r"angular|\bvue|node|\.net|c#|c\+\+|\bphp|golang|\bgo\b|kotlin|swift|android|\bios\b|mobile|\bweb\b|"
    r"architect|arhitekt|scrum|\bit\b|informati|informacij|aplikacij|razvoj|administrator|sistem|system|security|cyber|"
    r"database|\bdba\b|\berp\b|\bsap\b|abap|salesforce|\bcrm\b|\bbi\b|\betl\b|tech lead|team lead|\bcto\b|"
    r"head of engineering|embedded|firmware|platform|integrat|analiti[cč]ar|analyst|product owner|\bux\b|\bui\b|"
    r"\bsdet\b|technical lead|data scien|computer vision|forward deployed|\bict\b|dataops|mlops|\brpa\b",
    re.I,
)

# Titles that are clearly not software work even if they contain an IT-ish word ("A1 shop", "telecom technician").
# Matched against the accent-stripped title, so "čistačica" is "cistacica" and "čišćenje" is "ciscenje"
# (written out: a looser pattern would also match "Cisco").
NON_IT_TITLE = re.compile(
    r"prodaj|prodavac|prodava[cč]|\bsales\b(?![ -]?engineer)|trgovin|shop\b|konobar|kuhar|voza[cč]|\bcista[cč]|"
    r"\bciscenj|skladi[sš]t|blagajn|ra[cč]unovo|recepcion|call ?cent|customer (?:service|care)|korisni[cč]k|terenski|"
    r"tehni[cč]ar za telekomunikacije|tehni[cč]ar u proizvodnji|monter|elektri[cč]ar|bravar|zavariva|medicinsk|"
    r"njegovatelj|frizer|promotor|recruiter|regruter|electrical engineer|mechanical|hvac|strojar|gra[dđ]evin|"
    r"civil engineer|process engineer|vilic|cnc",
    re.I,
)
# "Projektant" is usually a civil or electrical designer, but Croatian software ads use it too
# (".NET programer / projektant", "Oracle projektant / programer"): those keep their software word.
DESIGNER_TITLE = re.compile(r"projektant", re.I)
SOFTWARE_WORD = re.compile(r"program|develop|softver|software|\.net|java|oracle|\bsql\b|aplikacij|informati", re.I)


_SCOPE_REJECTIONS = ("outside Croatia", "remote restricted", "on-site outside")


def is_scope_rejection(reason: str | None) -> bool:
    """A prefilter reason that came from scope_prefilter (where the job is), not from its title."""
    return bool(reason) and reason.startswith(_SCOPE_REJECTIONS)


def title_prefilter(title: str, tags: list[str] | None = None) -> tuple[bool, str]:
    t = strip_accents(title or "")
    if not t.strip():
        return False, "empty title"
    if NON_IT_TITLE.search(t) or (DESIGNER_TITLE.search(t) and not SOFTWARE_WORD.search(t)):
        return False, "non-software title"
    if IT_TITLE.search(t):
        return True, "it title"
    tag_blob = " ".join(tags or [])
    if tag_blob and IT_TITLE.search(strip_accents(tag_blob)):
        return True, "it tags"
    return False, "no IT keyword in title"


def scope_prefilter(*, country: str | None, remote_type: str, mode: str, profile_mode: str) -> tuple[bool, str]:
    """Location/eligibility rule for the search mode. Unknowns pass (triage reads the description).

    Croatia (or unknown) always passes. Remote roles pass only in remote-EU mode and only when the stated
    restriction is EU-compatible: EU/Europe, worldwide, unspecified, or an EU member state (triage then checks
    whether "Remote - Germany" really means "must live in Germany"). "Remote, USA only" never passes.
    """
    from jobradar.geo import EU_COUNTRIES

    if country == "Croatia" or (country is None and mode == "hr"):
        return True, "croatia/unknown"
    if profile_mode != "hr_plus_remote_eu":
        return False, f"outside Croatia ({country or 'remote'}) and remote-EU mode is off"
    if remote_type == "remote" or country in ("EU", "Worldwide"):
        if country is None or country in EU_COUNTRIES or country == "Worldwide":
            return True, "remote EU-compatible"
        return False, f"remote restricted to {country}"
    return False, f"on-site outside Croatia ({country})"
