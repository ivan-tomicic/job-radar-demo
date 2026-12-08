"""Detect which applicant-tracking system (ATS) a careers page uses, from its links/HTML.

Returns an `AtsRef` that maps 1:1 to an ATS adapter config, e.g. AtsRef("greenhouse", {"token": "microblink"}).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(frozen=True)
class AtsRef:
    ats: str
    config: dict = field(default_factory=dict, hash=False, compare=False)

    @property
    def key_suffix(self) -> str:
        c = self.config
        if self.ats == "talentlyft":  # the board's subdomain, or the widget's company id
            return c.get("subdomain") or (c.get("company_id") or "")[:8] or "?"
        site = c.get("site", "")
        if site.startswith("http"):  # teamtailor custom domains
            site = site.split("//", 1)[1].split(".")[0]
        return c.get("token") or site or c.get("subdomain") or c.get("company") or c.get("name") or c.get("tenant") or "?"


_RULES: list[tuple[str, re.Pattern, Callable[[re.Match], dict]]] = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([A-Za-z0-9_-]+)"),
     lambda m: {"token": m.group(1)}),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_-]+)"), lambda m: {"token": m.group(1)}),
    ("lever", re.compile(r"jobs\.(eu\.)?lever\.co/([A-Za-z0-9_.-]+)"),
     lambda m: {"site": m.group(2), "region": "eu" if m.group(1) else "global"}),
    ("workable", re.compile(r"apply\.workable\.com/(?!api|j/)([A-Za-z0-9_-]+)"), lambda m: {"subdomain": m.group(1)}),
    ("workable", re.compile(r"([A-Za-z0-9-]+)\.workable\.com"), lambda m: {"subdomain": m.group(1)}),
    ("bamboohr", re.compile(r"([A-Za-z0-9-]+)\.bamboohr\.com/(?:careers|jobs|js/embed)"), lambda m: {"subdomain": m.group(1)}),
    ("teamtailor", re.compile(r"([A-Za-z0-9-]+)\.teamtailor\.com"), lambda m: {"site": f"https://{m.group(1)}.teamtailor.com"}),
    ("recruitee", re.compile(r"([A-Za-z0-9-]+)\.recruitee\.com"), lambda m: {"subdomain": m.group(1)}),
    ("smartrecruiters", re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)"), lambda m: {"company": m.group(1)}),
    ("personio", re.compile(r"([A-Za-z0-9-]+)\.jobs\.personio\.(de|com)"), lambda m: {"subdomain": m.group(1), "tld": m.group(2)}),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)"), lambda m: {"name": m.group(1)}),
    ("workday", re.compile(r"([A-Za-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)"),
     lambda m: {"tenant": m.group(1), "wd": m.group(2), "site": m.group(3)}),
    ("breezy", re.compile(r"([A-Za-z0-9-]+)\.breezy\.hr"), lambda m: {"subdomain": m.group(1)}),
    ("pinpoint", re.compile(r"([A-Za-z0-9-]+)\.pinpointhq\.com"), lambda m: {"subdomain": m.group(1)}),
    # TalentLyft's JS widget names the company (window.tlOptions = {companyId: '<uuid>'}); boards are
    # <sub>.talentlyft.com, and their custom domains still name it (window.tlApp appPath 'https://<sub>.talentlyft.com').
    ("talentlyft", re.compile(r"tlOptions\s*=\s*\{[^}]*?companyId\s*:\s*['\"]([0-9a-fA-F-]{36})['\"]", re.S),
     lambda m: {"company_id": m.group(1).lower()}),
    ("talentlyft", re.compile(r"api\.talentlyft\.com/public/convert/job_ads\?[^\"'\s<>]*?companyId=([0-9a-fA-F-]{36})"),
     lambda m: {"company_id": m.group(1).lower()}),
    ("talentlyft", re.compile(r"([A-Za-z0-9-]+)\.talentlyft\.com"), lambda m: {"subdomain": m.group(1).lower()}),
]

# Path segments and hosts that are never tenant names.
_JUNK = {"embed", "api", "v1", "jobs", "j", "careers", "en", "hr", "static", "assets", "www", "app", "help", "cdn", "apply",
         "boards", "job-boards", "widget", "blog", "docs", "developers", "support", "status", "academy"}


def detect_ats(*texts: str | None) -> AtsRef | None:
    """Scan URLs / HTML for a known ATS. The first confident match wins (order of _RULES)."""
    blob = "\n".join(t for t in texts if t)
    if not blob:
        return None
    for ats, rx, build in _RULES:
        for m in rx.finditer(blob):
            cfg = build(m)
            vals = [v for k, v in cfg.items() if k not in ("region", "tld", "wd")]
            if any(not v or v.lower() in _JUNK for v in vals):
                continue
            if ats == "workday" and cfg["site"].lower() in ("wday", "cxs"):
                continue
            return AtsRef(ats, cfg)
    return None


def detect_all(*texts: str | None) -> list[AtsRef]:
    blob = "\n".join(t for t in texts if t)
    found: dict[tuple, AtsRef] = {}
    for ats, rx, build in _RULES:
        for m in rx.finditer(blob):
            cfg = build(m)
            if any(not v or str(v).lower() in _JUNK for k, v in cfg.items() if k not in ("region", "tld", "wd")):
                continue
            found.setdefault((ats, tuple(sorted(cfg.items()))), AtsRef(ats, cfg))
    return list(found.values())
