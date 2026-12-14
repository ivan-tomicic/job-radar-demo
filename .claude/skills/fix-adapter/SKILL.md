---
name: fix-adapter
description: Fix a broken built-in Job Radar adapter (LinkedIn, MojPosao, Posao.hr, Joberty, an ATS or a remote board) when a board changed its markup/API. Fixture first, then parser, then tests.
---

# Fix a board / ATS adapter

1. Find the failure: `uv run jobradar sources` (health, reason) and the last `source_runs` error.
2. Capture the current page/API through the router (costs one request):
   `uv run jobradar dev fetch "<url>" --out tests/fixtures/<board>/<name>.html` (POST APIs: `--method POST --body '{...}'`).
3. Compare with the old fixture; update the parser in `src/jobradar/sources/boards.py` / `ats/adapters.py` /
   `sources/remote.py`. Keep parsers tolerant (missing fields → None, not exceptions).
4. Add/adjust a test in `tests/` that loads the new fixture via `FakeRouter`; run `uv run pytest -q`.
5. Verify live once: `uv run jobradar run -s <key> --dry-run`.
