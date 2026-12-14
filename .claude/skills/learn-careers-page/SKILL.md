---
name: learn-careers-page
description: Learn or repair the scraping recipe for a company's careers page in Job Radar, using the jobradar MCP tools (memory, budgeted fetch, recipe test/save). Use when a careers source is needs_learning/degraded/broken or the user asks to track a company's own careers page.
---

# Learn / repair a careers-page recipe

1. `list_sources` (health filter) to pick the source, then **`source_memory(source_key)` first** — it holds the
   current recipe, notes from earlier sessions, recent run errors and the cross-site playbook. Most repairs are a
   one-line selector change described in those notes.
2. Inspect with `fetch_page(url, source_key=...)` (costs one proxy request; results are cached for 2h). Check
   `ats_detected`, `jsonld_jobpostings`, `api_urls` and `script_srcs` before reading HTML.
3. Prefer recipe types in this order: `ats` → `json_api` → `jsonld` → `html_css` → `llm_extract`
   (formats are documented at the top of `src/jobradar/careers/executor.py`). Use `render: true` only when the
   jobs are missing from raw HTML.
4. `test_recipe(source_key, recipe)` until the sample shows real job titles with working URLs.
5. `save_recipe(source_key, recipe, notes)` — notes are memory for the next repair: where jobs live, how they load,
   fragile selectors, language, typical count, evergreen posts.
6. Then `uv run jobradar run -s <source_key> --no-claude --no-notify` to ingest.

Never fetch pages with other tools (WebFetch, curl): all requests must go through the budgeted router.
