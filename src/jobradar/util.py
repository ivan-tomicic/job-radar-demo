"""Small shared helpers: time, text normalisation, hashing."""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from datetime import UTC, datetime
from urllib.parse import SplitResult, parse_qsl, urlencode, urljoin, urlsplit, urlunsplit


def utcnow() -> datetime:
    """Naive UTC 'now' (the DB stores naive UTC everywhere)."""
    return datetime.now(UTC).replace(tzinfo=None)


def parse_dt(value: str | None) -> datetime | None:
    """Parse ISO-ish timestamps from APIs into naive UTC. Returns None on garbage."""
    if not value:
        return None
    v = value.strip()
    try:
        if v.endswith("Z"):
            v = v[:-1] + "+00:00"
        dt = datetime.fromisoformat(v)
    except ValueError:
        v = re.sub(r"(\d)\.\s+(?=\d)", r"\1.", v)  # Croatian "20. 11. 2026."
        for fmt in ("%Y-%m-%d", "%d.%m.%Y.", "%d.%m.%Y", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y", "%d %B %Y", "%d %b %Y",
                    "%B %d, %Y", "%b %d, %Y"):
            try:
                dt = datetime.strptime(v, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def sha(text: str, n: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:n]


def strip_accents(text: str) -> str:
    # Croatian đ/Đ have no decomposition; map explicitly before NFKD.
    text = text.replace("đ", "d").replace("Đ", "D")
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


_COMPANY_SUFFIXES = re.compile(
    r"\b(d\.?\s?o\.?\s?o\.?|j\.?\s?d\.?\s?o\.?\s?o\.?|d\.?\s?d\.?|dionicko drustvo|drustvo s ogranicenom odgovornoscu|"
    r"gmbh|ltd\.?|llc|inc\.?|s\.?r\.?l\.?|b\.?v\.?|ag|plc|oy|ab|as|sa|s\.a\.|corp\.?|corporation|limited|"
    r"croatia|hrvatska|zagreb|podruznica.*|ogranak.*|obrt.*)\b",
    re.I,
)


def norm_company(name: str | None) -> str:
    """Normalise a company name for matching ('INFOBIP d.o.o.' -> 'infobip')."""
    if not name:
        return ""
    s = strip_accents(html.unescape(name)).lower()
    s = s.replace("&", " and ")
    s = _COMPANY_SUFFIXES.sub(" ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_TITLE_NOISE = re.compile(
    r"\((?:m\s*/\s*[zžfw](?:\s*/\s*[a-z])*|[zžfw]\s*/\s*m(?:\s*/\s*[a-z])*|all genders?|f/m/x|m/f/d|m/w/d)\)|"
    r"\b(?:m\s*/\s*[zžfw]|[zžfw]\s*/\s*m|m/f/d|m/w/d|f/m/x)\b",
    re.I,
)


def norm_title(title: str | None) -> str:
    """Normalise a job title for dedup ('Senior Java Developer (m/ž)' -> 'senior java developer')."""
    if not title:
        return ""
    s = _TITLE_NOISE.sub(" ", html.unescape(title))
    s = strip_accents(s).lower()
    s = re.sub(r"[^a-z0-9+#.]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def slug_like(title: str | None) -> bool:
    """'prodajni-savjetnik-u-t-centru-mz': a title taken from a URL, not written by a person."""
    t = (title or "").strip()
    return bool(t) and " " not in t and "-" in t


def clean_text(text: str | None, limit: int | None = None) -> str:
    if not text:
        return ""
    s = html.unescape(text).replace("\r", "")
    s = re.sub(r"[ \t ]+", " ", s)
    s = re.sub(r"\n\s*\n\s*\n+", "\n\n", s).strip()
    if limit and len(s) > limit:
        s = s[:limit].rsplit(" ", 1)[0] + " …"
    return s


def html_to_text(fragment: str | None) -> str:
    """Readable plain text from an HTML fragment (keeps list items and paragraphs on lines)."""
    if not fragment:
        return ""
    from selectolax.lexbor import LexborHTMLParser as HTMLParser

    s = re.sub(r"(?is)<(style|script)\b[^>]*>.*?</\1\s*>", "\n", fragment)  # an ad's CSS and code: nothing to read
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|li|h[1-6]|tr|ul|ol|section|article)>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "\n• ", s)
    s = re.sub(r"(?i)(<(?:p|div|h[1-6]|tr|ul|ol|section|article)(?:\s[^>]*)?>)", r"\n\1", s)
    tree = HTMLParser(s)
    text = tree.text(separator=" ") if tree.body is None else tree.body.text(separator=" ")
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.split("\n")]
    out: list[str] = []
    for i, ln in enumerate(lines):
        if ln == "•":  # a list item whose text starts on the next line (<li><p>…), or one with none (an image)
            if i + 1 < len(lines) and lines[i + 1] and not lines[i + 1].startswith("•"):
                lines[i + 1] = f"• {lines[i + 1]}"
            continue
        if ln or (out and out[-1]):
            out.append(ln)
    return clean_text("\n".join(out))


_TRACKING_PARAMS = {
    "source", "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "refid", "trackingid",
    "trk", "jmsearchid", "searchid", "searchsource", "position", "pagenum", "ref", "gh_src", "lever-source",
}


def join_url(base: str, href: str) -> str | None:
    """`href` resolved against `base`, or None when it can't be: a page's typo like "http://example.hr]" must not
    stop the whole page from being read (urljoin raises ValueError on it)."""
    try:
        return urljoin(base, href)
    except ValueError:
        return None


def split_url(url: str) -> SplitResult | None:
    """urlsplit, or None for a link it can't read. A typo like "http://example.hr]" (an employer's link on MojPosao, a
    company's website) makes urlsplit raise ValueError; without the stray bracket it reads as the address meant."""
    try:
        return urlsplit(url)
    except ValueError:
        pass
    try:
        return urlsplit(url.replace("[", "").replace("]", ""))
    except ValueError:
        return None


def canonical_url(url: str) -> str:
    """Strip tracking params and fragments so the same posting maps to one key. Never raises: until 2026-12-25 one
    stored link with a stray bracket could make the clustering of later postings raise, on any source."""
    parts = split_url(url.strip())
    if parts is None:  # unreadable even without stray brackets: compared as written
        return url.strip()
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if k.lower() not in _TRACKING_PARAMS]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower() or "https", parts.netloc.lower(), path, urlencode(query), ""))


def domain_of(url: str | None) -> str | None:
    if not url:
        return None
    parts = split_url(url if "//" in url else "https://" + url)
    if parts is None:
        return None
    netloc = parts.netloc.lower().split("@")[-1].split(":")[0]
    return netloc[4:] if netloc.startswith("www.") else netloc or None
