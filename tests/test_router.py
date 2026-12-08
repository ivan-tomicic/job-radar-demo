from __future__ import annotations

from types import SimpleNamespace

import pytest

from jobradar.fetch.cache import FileCache
from jobradar.fetch.router import FetchRouter
from jobradar.fetch.types import FetchError, FetchResult
from jobradar.settings import config


class _BrightData:
    def fetch(self, url, **kw):
        raise FetchError("brightdata error 200: request timeout", provider="brightdata")


class _Firecrawl:
    def __init__(self):
        self.calls: list[str] = []

    def scrape(self, url, **kw):
        self.calls.append(url)
        return FetchResult(url=url, provider="firecrawl", status=200, text="<html>ok</html>")


class _Ledger:
    def ensure(self, *a, **kw):
        pass

    def record(self, *a, **kw):
        pass


def test_failed_brightdata_falls_back_to_firecrawl_except_where_firecrawl_refuses(tmp_path):
    keys = SimpleNamespace(brightdata_api_key="k", brightdata_zone="z", firecrawl_api_key="k")
    router = FetchRouter(keys, config(), ledger=_Ledger(), cache=FileCache(tmp_path))
    router._bd, router._fc = _BrightData(), _Firecrawl()

    assert router.get("https://www.example.hr/karijere", purpose="test").provider == "firecrawl"
    with pytest.raises(FetchError):  # Firecrawl answers 403 "we do not support this site": don't spend a credit on it
        router.get("https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/1", purpose="test")
    assert router._fc.calls == ["https://www.example.hr/karijere"]
