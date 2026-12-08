---
name: discover-companies
description: Add Croatian employers of software developers to Job Radar (seed list + careers-page discovery). Use when the user wants more companies tracked or asks which companies are covered.
---

# Add companies to track

1. Check coverage: `uv run jobradar companies --status active` (and `--status harvested` for companies seen on
   boards but not yet tracked).
2. Add rows to `data/seed_companies.yaml`: `{name, website, city}` (+ `careers` / verified `ats` if known).
   Only companies that hire developers in Croatia.
3. `uv run jobradar init` (loads seeds) → `uv run jobradar discover --company "<name>"` (≈2-3 proxy requests each)
   or `uv run jobradar discover --seed-only --limit N`.
4. Pages without a known ATS are queued for the recipe agent: `uv run jobradar learn --limit N`
   (Opus session each; see skill learn-careers-page for doing it interactively).
5. Monthly: `uv run jobradar discover --monthly` promotes companies harvested from the boards.
