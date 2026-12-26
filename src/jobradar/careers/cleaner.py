"""Shrink HTML for the recipe agent: keep structure, classes, links and embedded data; drop the noise.

Typical careers pages go from 200-400 KB to 15-40 KB, which keeps agent sessions cheap.
"""

from __future__ import annotations

import re

from selectolax.lexbor import LexborHTMLParser

from jobradar.util import join_url

KEEP_SCRIPT_TYPES = ("application/ld+json", "application/json")
_API_RE = re.compile(r"""["'`](https?://[^"'`\s]{6,200}|/[a-zA-Z0-9_\-/]*(?:api|graphql|jobs?|careers?|positions?|openings?|vacanc|karijer|posao|oglasi)[a-zA-Z0-9_\-/.?=&{}$]*)["'`]""", re.I)


def clean_html(html: str, base_url: str = "", *, max_embedded: int = 3000) -> dict:
    tree = LexborHTMLParser(html)
    script_srcs: list[str] = []
    api_urls: set[str] = set()
    for s in tree.css("script"):
        src = s.attributes.get("src")
        if src:
            if (url := join_url(base_url, src)) is not None:
                script_srcs.append(url)
            s.decompose()
            continue
        typ = (s.attributes.get("type") or "").lower()
        body = s.text() or ""
        for m in _API_RE.finditer(body):
            api_urls.add(m.group(1))
        sid = s.attributes.get("id") or ""
        if typ in KEEP_SCRIPT_TYPES or sid in ("__NEXT_DATA__", "__NUXT_DATA__"):
            if len(body) > max_embedded:
                s.replace_with(f"[embedded {typ or sid} JSON, {len(body)} chars, truncated] {body[:max_embedded]}")
            continue
        if "window.__" in body or "initialData" in body or "__INITIAL_STATE__" in body:
            s.replace_with(f"[inline state script, {len(body)} chars] {body[:max_embedded]}")
            continue
        s.decompose()
    for sel in ("style", "noscript", "svg", "iframe[src*='google']", "link", "meta", "picture source", "path", "canvas"):
        for n in tree.css(sel):
            n.decompose()
    for n in tree.css("*"):
        attrs = dict(n.attributes)  # read-only copy; mutations go through n.attrs
        for k in attrs:
            if k.startswith(("data-v-", "aria-", "on")) or k in ("style", "srcset", "sizes", "loading", "decoding", "tabindex", "role", "width", "height"):
                del n.attrs[k]
        if n.tag == "img" and attrs.get("src"):
            n.attrs["src"] = attrs["src"][:80]
    for n in tree.css("iframe"):
        api_urls.add(n.attributes.get("src") or "")
    text = tree.html or ""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"\n\s*\n+", "\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return {"html": text, "script_srcs": script_srcs[:20], "api_urls": sorted(u for u in api_urls if u)[:40]}


def links(html: str, base_url: str, contains: str | None = None, limit: int = 150) -> list[dict]:
    tree = LexborHTMLParser(html)
    out: dict[str, str] = {}
    for a in tree.css("a[href]"):
        href = join_url(base_url, a.attributes.get("href") or "")
        if href is None or href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        text = re.sub(r"\s+", " ", a.text(separator=" ")).strip()
        if contains and contains.lower() not in (href + " " + text).lower():
            continue
        out.setdefault(href, text[:120])
    return [{"href": h, "text": t} for h, t in list(out.items())[:limit]]
