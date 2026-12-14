"""FetchRouter: the only way the app touches the network for scraping.

Picks a provider, enforces monthly budgets, caches responses and records every paid call.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from urllib.parse import urlsplit

from jobradar.fetch.cache import FileCache
from jobradar.fetch.ledger import Ledger
from jobradar.fetch.providers import BrightDataClient, DirectClient, FirecrawlClient
from jobradar.fetch.types import FetchError, FetchResult, ProviderNotConfigured
from jobradar.settings import AppConfig, EnvSettings, config, data_dir, env

log = logging.getLogger(__name__)

# Official, documented public job-board APIs. Only these may be called directly, and only when
# `fetch.allow_direct_public_apis` is enabled (off by default: everything goes through providers).
PUBLIC_API_HOSTS = (
    "boards-api.greenhouse.io",
    "api.lever.co",
    "api.eu.lever.co",
    "api.ashbyhq.com",
    "api.smartrecruiters.com",
    "remotive.com",
    "remoteok.com",
    "himalayas.app",
    "jobicy.com",
    "www.arbeitnow.com",
    "hn.algolia.com",
)
# Sites Firecrawl refuses outright (403 "we do not support this site"): falling back there only spends a credit.
FIRECRAWL_REFUSES = ("linkedin.com",)


def _host_in(url: str, hosts: tuple[str, ...]) -> bool:
    host = urlsplit(url).netloc.lower().split(":")[0]
    return any(host == h or host.endswith("." + h) for h in hosts)


class FetchRouter:
    def __init__(self, settings: EnvSettings, cfg: AppConfig, ledger: Ledger | None = None, cache: FileCache | None = None):
        self.settings = settings
        self.cfg = cfg
        self.ledger = ledger or Ledger(cfg)
        self.cache = cache or FileCache(data_dir() / "cache")
        self._bd: BrightDataClient | None = None
        self._fc: FirecrawlClient | None = None
        self._direct: DirectClient | None = None

    # ------------------------------------------------------------- clients
    @property
    def brightdata(self) -> BrightDataClient:
        if self._bd is None:
            if not (self.settings.brightdata_api_key and self.settings.brightdata_zone):
                raise ProviderNotConfigured("BRIGHTDATA_API_KEY / BRIGHTDATA_ZONE not set")
            self._bd = BrightDataClient(
                self.settings.brightdata_api_key,
                self.settings.brightdata_zone,
                timeout=self.cfg.fetch.timeout_seconds,
                max_retries=self.cfg.fetch.brightdata_max_retries,
            )
        return self._bd

    @property
    def firecrawl(self) -> FirecrawlClient:
        if self._fc is None:
            if not self.settings.firecrawl_api_key:
                raise ProviderNotConfigured("FIRECRAWL_API_KEY not set")
            self._fc = FirecrawlClient(
                self.settings.firecrawl_api_key,
                requests_per_minute=self.cfg.fetch.firecrawl_requests_per_minute,
                timeout=self.cfg.fetch.timeout_seconds,
            )
        return self._fc

    @property
    def direct(self) -> DirectClient:
        if self._direct is None:
            self._direct = DirectClient(timeout=self.cfg.fetch.timeout_seconds)
        return self._direct

    def direct_allowed(self, url: str) -> bool:
        return self.cfg.fetch.allow_direct_public_apis and _host_in(url, PUBLIC_API_HOSTS)

    # ------------------------------------------------------------- main API
    def get(
        self,
        url: str,
        *,
        purpose: str,
        priority: int = 50,
        render: bool = False,
        provider: str | None = None,
        method: str = "GET",
        body: str | dict | None = None,
        headers: dict[str, str] | None = None,
        cache_ttl_minutes: float | None = None,
        source_id: int | None = None,
        wait_for_ms: int | None = None,
        formats: list[str] | None = None,
        store: bool = True,
    ) -> FetchResult:
        """Fetch a URL. `render=True` means a real browser is needed (Firecrawl). `store=False` keeps the response out
        of the cache (bulk downloads read once, responses carrying credentials)."""
        chosen = provider or ("firecrawl" if render else ("direct" if self.direct_allowed(url) else "brightdata"))
        ttl = (self.cfg.fetch.cache_ttl_minutes if cache_ttl_minutes is None else cache_ttl_minutes) * 60
        body_key = body if isinstance(body, str) or body is None else str(sorted(body.items()))
        variant = f"{chosen}:{','.join(formats or [])}"
        key = FileCache.key(url, method, body_key, variant)
        if method == "GET" or ttl > 0:
            hit = self.cache.get(key, ttl)
            if hit is not None:
                return hit

        if chosen != "direct":
            self.ledger.ensure(chosen, 1.0, priority)

        try:
            if chosen == "brightdata":
                res = self.brightdata.fetch(url, method=method, body=body, headers=headers)
            elif chosen == "firecrawl":
                if method != "GET":
                    raise FetchError("firecrawl only supports GET scraping", provider="firecrawl")
                res = self.firecrawl.scrape(url, formats=formats or ["rawHtml"], wait_for_ms=wait_for_ms)
            elif chosen == "direct":
                res = self.direct.fetch(url, method=method, body=body, headers=headers)
            else:
                raise ValueError(f"unknown provider {chosen}")
        except FetchError as e:
            self.ledger.record(chosen, "request", units=1.0 if chosen == "firecrawl" else 0.0, ok=False,
                               status_code=e.status, url=url, purpose=purpose, source_id=source_id)
            # BrightData refuses some sites by policy ("requires KYC") and returns empty bodies for some bot-protected
            # sites even after retries. A real browser (Firecrawl) usually gets through: fall back once.
            if (chosen == "brightdata" and provider is None and method == "GET" and self.settings.firecrawl_api_key
                    and not render and not _host_in(url, FIRECRAWL_REFUSES)):
                log.info("brightdata failed for %s (%s); retrying via firecrawl", url, str(e)[:120])
                return self.get(url, purpose=purpose, priority=priority, provider="firecrawl", body=body, headers=headers,
                                cache_ttl_minutes=cache_ttl_minutes, source_id=source_id, wait_for_ms=wait_for_ms,
                                formats=formats)
            raise
        self.ledger.record(chosen, "scrape" if chosen == "firecrawl" else "request", units=res.units, ok=res.ok,
                           status_code=res.status, url=url, purpose=purpose, source_id=source_id)
        if res.ok and store:
            self.cache.put(key, res)
        return res

    def map_site(self, url: str, *, search: str | None = None, limit: int = 200, purpose: str = "discovery",
                 priority: int = 40) -> list[dict]:
        self.ledger.ensure("firecrawl", 1.0, priority)
        links, credits = self.firecrawl.map(url, search=search, limit=limit)
        self.ledger.record("firecrawl", "map", units=credits, url=url, purpose=purpose)
        return links

    def search(self, query: str, *, limit: int = 10, purpose: str = "discovery", priority: int = 40) -> list[dict]:
        self.ledger.ensure("firecrawl", 2.0, priority)
        results, credits = self.firecrawl.search(query, limit=limit)
        self.ledger.record("firecrawl", "search", units=credits, url=query, purpose=purpose)
        return results


@lru_cache
def default_router() -> FetchRouter:
    return FetchRouter(env(), config())
