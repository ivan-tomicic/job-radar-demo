---
name: review-matches
description: Review the user's best Job Radar matches and update their tracking status/notes. Use when the user asks what's new, which jobs fit, or wants to mark jobs applied/rejected.
---

# Review matches

1. `search_jobs(min_score=6.5)` (MCP) for the shortlist; `search_jobs(status="applied")` for the pipeline.
2. For a promising job, `job_details(job_id)` — summary, per-metric scores, red flags, every place it's posted.
3. Discuss honestly against the user's profile (`uv run jobradar profile show`); point out red flags.
4. Record decisions with `set_job_status(job_id, status, notes)` — statuses: new, seen, interested, applied,
   interview, offer, rejected, hidden.
