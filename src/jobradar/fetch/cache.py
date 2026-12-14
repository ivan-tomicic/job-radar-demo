"""Small on-disk response cache so retries, re-runs and the agent don't pay twice for a page."""

from __future__ import annotations

import gzip
import json
import time
from pathlib import Path

from jobradar.fetch.types import FetchResult
from jobradar.util import sha


class FileCache:
    def __init__(self, root: Path):
        self.root = root

    @staticmethod
    def key(url: str, method: str = "GET", body: str | None = None, variant: str = "") -> str:
        return sha(f"{method} {url} {body or ''} {variant}", 32)

    def _path(self, key: str) -> Path:
        return self.root / key[:2] / f"{key}.json.gz"

    def get(self, key: str, ttl_seconds: float) -> FetchResult | None:
        if ttl_seconds <= 0:
            return None
        p = self._path(key)
        if not p.exists() or time.time() - p.stat().st_mtime > ttl_seconds:
            return None
        try:
            data = json.loads(gzip.decompress(p.read_bytes()))
        except (OSError, ValueError):
            return None
        res = FetchResult(**data)
        res.from_cache = True
        res.units = 0
        return res

    def put(self, key: str, result: FetchResult) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "url": result.url,
            "provider": result.provider,
            "status": result.status,
            "text": result.text,
            "content_type": result.content_type,
            "markdown": result.markdown,
            "links": result.links,
            "metadata": result.metadata,
        }
        p.write_bytes(gzip.compress(json.dumps(payload).encode()))

    def prune(self, older_than_seconds: float) -> int:
        removed = 0
        cutoff = time.time() - older_than_seconds
        for f in self.root.glob("*/*.json.gz"):
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
                removed += 1
        return removed
