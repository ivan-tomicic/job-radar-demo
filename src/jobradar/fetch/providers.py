"""Thin clients for the scraping providers. No budgeting/caching here — that's the router's job."""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

from jobradar.fetch.ratelimit import TokenBucket
from jobradar.fetch.types import FetchError, FetchResult

log = logging.getLogger(__name__)

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0 Safari/537.36"
)


POLICY_MARKERS = ("bad_endpoint", "KYC", "not available for immediate", "Access denied", "usage polic",
                  "blocked by Bright Data")


class BrightDataClient:
    """Web Unlocker REST API: POST https://api.brightdata.com/request (pay per successful request)."""

    ENDPOINT = "https://api.brightdata.com/request"
    API = "https://api.brightdata.com"

    def account(self) -> dict:
        """Prepaid balance plus free-tier status. Needs an Admin or Finance key (raises HTTPStatusError otherwise)."""
        bal = self._http.get(f"{self.API}/customer/balance", timeout=20)
        bal.raise_for_status()
        free = self._http.get(f"{self.API}/trials/free_tier", timeout=20)
        return {**bal.json(), "free_tier": free.json() if free.status_code == 200 else {}}

    def __init__(self, api_key: str, zone: str, *, timeout: float = 120.0, max_retries: int = 3):
        self.zone = zone
        self.max_retries = max_retries
        self._http = httpx.Client(
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )

    def fetch(
        self,
        url: str,
        *,
        method: str = "GET",
        body: str | dict | None = None,
        headers: dict[str, str] | None = None,
        country: str | None = None,
    ) -> FetchResult:
        payload: dict[str, Any] = {"zone": self.zone, "url": url, "format": "raw"}
        if method.upper() != "GET":
            payload["method"] = method.upper()
        if body is not None:
            # BrightData validates `body` as a string (an object is rejected with a 400): serialize JSON ourselves.
            if not isinstance(body, str):
                body = json.dumps(body)
                headers = {"Content-Type": "application/json", **(headers or {})}
            payload["body"] = body
        if headers:
            payload["headers"] = headers
        if country:
            payload["country"] = country

        last_err: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            t0 = time.monotonic()
            try:
                r = self._http.post(self.ENDPOINT, json=payload)
            except httpx.HTTPError as e:
                last_err = FetchError(f"brightdata transport error: {e}", provider="brightdata", retryable=True)
            else:
                elapsed = int((time.monotonic() - t0) * 1000)
                brd_err = r.headers.get("x-brd-error") or r.headers.get("x-luminati-error")
                target_status = int(r.headers.get("x-brd-status-code") or r.status_code)
                if r.status_code in (401, 403) and brd_err is None and "x-brd-status-code" not in r.headers:
                    raise FetchError(f"brightdata auth/zone error {r.status_code}: {r.text[:200]}", provider="brightdata", status=r.status_code)
                if r.status_code >= 500 or brd_err:
                    msg = f"brightdata error {r.status_code}: {brd_err or r.text[:200]}"
                    # Policy blocks (site category not allowed without KYC) and navigation timeouts won't get
                    # better by retrying: fail fast so the router can fall back to a real browser.
                    if any(x in msg for x in POLICY_MARKERS) or "Navigation timeout" in msg:
                        raise FetchError(msg, provider="brightdata", status=r.status_code, retryable=False)
                    last_err = FetchError(msg, provider="brightdata", status=r.status_code, retryable=True)
                elif target_status < 400 and not r.content:
                    # Seen in practice: 200 with an empty body. Retrying usually works.
                    last_err = FetchError("brightdata returned an empty body", provider="brightdata", status=200, retryable=True)
                else:
                    return FetchResult(
                        url=url,
                        provider="brightdata",
                        status=target_status,
                        text=r.text,
                        content_type=r.headers.get("content-type"),
                        elapsed_ms=elapsed,
                        units=1.0,
                    )
            if attempt < self.max_retries:
                time.sleep(2**attempt)
        assert last_err is not None
        raise last_err


class FirecrawlClient:
    """Firecrawl v2: scrape (JS rendering), map (URL discovery) and search."""

    BASE = "https://api.firecrawl.dev/v2"

    def __init__(self, api_key: str, *, requests_per_minute: int = 8, timeout: float = 120.0):
        self.bucket = TokenBucket(requests_per_minute, capacity=max(1, requests_per_minute // 2))
        self._http = httpx.Client(
            timeout=timeout,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )

    def _post(self, path: str, payload: dict, *, attempts: int = 4) -> dict:
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            self.bucket.acquire()
            try:
                r = self._http.post(f"{self.BASE}{path}", json=payload)
            except httpx.HTTPError as e:
                last = FetchError(f"firecrawl transport error: {e}", provider="firecrawl", retryable=True)
                time.sleep(2**attempt)
                continue
            if r.status_code == 429:
                self.bucket.drain()
                m = re.search(r"retry after (\d+)", r.text, re.I)
                wait = int(m.group(1)) if m else 20
                log.info("firecrawl rate limited; sleeping %ss", wait)
                time.sleep(min(wait, 90))
                last = FetchError("firecrawl rate limited", provider="firecrawl", status=429, retryable=True)
                continue
            if r.status_code >= 500:
                last = FetchError(f"firecrawl {r.status_code}: {r.text[:200]}", provider="firecrawl", status=r.status_code, retryable=True)
                time.sleep(2**attempt)
                continue
            try:
                data = r.json()
            except json.JSONDecodeError as e:
                raise FetchError(f"firecrawl non-JSON response {r.status_code}", provider="firecrawl", status=r.status_code) from e
            if r.status_code >= 400 or not data.get("success", False):
                raise FetchError(f"firecrawl {r.status_code}: {str(data)[:300]}", provider="firecrawl", status=r.status_code)
            return data
        assert last is not None
        raise last

    def scrape(
        self,
        url: str,
        *,
        formats: list[str | dict] | None = None,
        wait_for_ms: int | None = None,
        only_main_content: bool = False,
        timeout_ms: int = 60000,
        max_age_ms: int | None = 0,
    ) -> FetchResult:
        payload: dict[str, Any] = {
            "url": url,
            "formats": formats or ["rawHtml"],
            "onlyMainContent": only_main_content,
            "timeout": timeout_ms,
        }
        if wait_for_ms:
            payload["waitFor"] = wait_for_ms
        if max_age_ms is not None:
            payload["maxAge"] = max_age_ms
        t0 = time.monotonic()
        data = self._post("/scrape", payload)["data"]
        meta = data.get("metadata") or {}
        return FetchResult(
            url=url,
            provider="firecrawl",
            status=int(meta.get("statusCode") or 200),
            text=data.get("rawHtml") or data.get("html") or data.get("markdown") or "",
            content_type=meta.get("contentType"),
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            units=float(meta.get("creditsUsed") or 1),
            markdown=data.get("markdown"),
            links=list(data.get("links") or []),
            metadata={k: v for k, v in meta.items() if k in ("title", "description", "sourceURL", "url", "statusCode", "proxyUsed")},
        )

    def map(self, url: str, *, search: str | None = None, limit: int = 200) -> tuple[list[dict], float]:
        payload: dict[str, Any] = {"url": url, "limit": limit}
        if search:
            payload["search"] = search
        data = self._post("/map", payload)
        links = [x if isinstance(x, dict) else {"url": x} for x in data.get("links", [])]
        return links, float(data.get("creditsUsed") or 1)

    def search(self, query: str, *, limit: int = 10, location: str | None = None) -> tuple[list[dict], float]:
        payload: dict[str, Any] = {"query": query, "limit": limit}
        if location:
            payload["location"] = location
        data = self._post("/search", payload)
        d = data.get("data") or {}
        results = d.get("web", []) if isinstance(d, dict) else list(d)
        return results, float(data.get("creditsUsed") or max(1, limit // 5))

    def credit_usage(self) -> dict:
        r = self._http.get(f"{self.BASE}/team/credit-usage")
        r.raise_for_status()
        return r.json().get("data", {})


class DirectClient:
    """Plain HTTP for official public JSON APIs only (opt-in via fetch.allow_direct_public_apis)."""

    def __init__(self, timeout: float = 60.0):
        self._http = httpx.Client(timeout=timeout, headers={"User-Agent": BROWSER_UA}, follow_redirects=True)

    def fetch(self, url: str, *, method: str = "GET", body: str | dict | None = None, headers: dict | None = None) -> FetchResult:
        t0 = time.monotonic()
        try:
            if isinstance(body, dict):
                r = self._http.request(method, url, json=body, headers=headers)
            else:
                r = self._http.request(method, url, content=body, headers=headers)
        except httpx.HTTPError as e:
            raise FetchError(f"direct transport error: {e}", provider="direct", retryable=True) from e
        return FetchResult(
            url=url,
            provider="direct",
            status=r.status_code,
            text=r.text,
            content_type=r.headers.get("content-type"),
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            units=0,
        )
