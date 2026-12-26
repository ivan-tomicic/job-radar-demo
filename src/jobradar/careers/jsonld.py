"""schema.org JobPosting extraction from JSON-LD (used by Google for Jobs, so many careers pages have it)."""

from __future__ import annotations

import html as htmllib
import json
import re
from typing import Any

from jobradar.geo import detect_city, detect_country, detect_remote
from jobradar.sources.base import PostingDraft
from jobradar.util import canonical_url, html_to_text, join_url, parse_dt, sha

_LD_RE = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)


def _iter_objects(obj: Any):
    if isinstance(obj, list):
        for o in obj:
            yield from _iter_objects(o)
    elif isinstance(obj, dict):
        yield obj
        for key in ("@graph", "itemListElement", "mainEntity", "item"):
            if key in obj:
                yield from _iter_objects(obj[key])


def _is_job(o: dict) -> bool:
    t = o.get("@type")
    return t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t)


def job_postings(html: str) -> list[dict]:
    out: list[dict] = []
    for block in _LD_RE.findall(html or ""):
        raw = block.strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            try:  # some sites put raw newlines / control chars inside strings
                data = json.loads(re.sub(r"[\x00-\x1f]", " ", raw))
            except json.JSONDecodeError:
                continue
        out.extend(o for o in _iter_objects(data) if _is_job(o))
    return out


def _location_text(loc: Any) -> str:
    parts: list[str] = []
    for item in loc if isinstance(loc, list) else [loc]:
        if not isinstance(item, dict):
            continue
        addr = item.get("address") or {}
        if isinstance(addr, str):
            parts.append(addr)
            continue
        country = addr.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        seg = ", ".join(str(x) for x in (addr.get("addressLocality"), addr.get("addressRegion"), country) if x)
        if seg:
            parts.append(seg)
    return " / ".join(dict.fromkeys(parts))


_NO_ID = {"null", "none", "n/a", "na", "undefined", "nan", "0"}


def _identifier(ident: Any) -> str | None:
    """The job's own identifier; None for a placeholder (Acronis gave all 45 jobs "~", so they were stored as one)."""
    if isinstance(ident, dict):
        ident = ident.get("value") or ident.get("@id")
    if not isinstance(ident, (str, int)) or isinstance(ident, bool):
        return None
    s = str(ident).strip()
    return s if re.search(r"[A-Za-z0-9]", s) and s.lower() not in _NO_ID else None


def draft_from_jobposting(o: dict, page_url: str, company_fallback: str | None = None) -> PostingDraft:
    own = o.get("url")
    url = (join_url(page_url, own) if isinstance(own, str) and own else None) or page_url  # a typo'd url: the page's
    ext = _identifier(o.get("identifier"))
    title = htmllib.unescape(str(o.get("title") or "")).strip()
    org = o.get("hiringOrganization")
    company = org.get("name") if isinstance(org, dict) else (org if isinstance(org, str) else None)
    loc = _location_text(o.get("jobLocation"))
    remote = "remote" if str(o.get("jobLocationType", "")).upper() == "TELECOMMUTE" else detect_remote(title, loc)
    sal = o.get("baseSalary") if isinstance(o.get("baseSalary"), dict) else {}
    val = sal.get("value") if isinstance(sal.get("value"), dict) else {}
    emp = o.get("employmentType")
    return PostingDraft(
        external_id=str(ext or sha(canonical_url(url) + title, 20)),
        url=url,
        title=title,
        company_name=company or company_fallback,
        location=loc or None,
        city=detect_city(loc),
        country=detect_country(loc),
        remote_type=remote,
        employment_type=", ".join(emp) if isinstance(emp, list) else emp,
        salary_min=_num(val.get("minValue") or val.get("value")),
        salary_max=_num(val.get("maxValue")),
        salary_currency=sal.get("currency"),
        salary_period=(val.get("unitText") or "").lower() or None,
        description=html_to_text(htmllib.unescape(o.get("description") or "")) or None,
        posted_at=parse_dt(str(o.get("datePosted") or "")),
        expires_at=parse_dt(str(o.get("validThrough") or "")),
        details_complete=bool(o.get("description")),
        raw={"jsonld": True},
    )


def _num(v: Any) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None
