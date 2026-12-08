"""Database schema. SQLite by default, Postgres-compatible (only portable types are used).

Times are stored as naive UTC datetimes (see jobradar.util.utcnow).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from jobradar.util import utcnow


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


# ------------------------------------------------------------------ companies


class Company(TimestampMixin, Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    norm_name: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    aliases: Mapped[list[Any]] = mapped_column(JSON, default=list)
    domain: Mapped[str | None] = mapped_column(String(255), index=True)
    website: Mapped[str | None] = mapped_column(String(500))
    careers_url: Mapped[str | None] = mapped_column(String(1000))
    city: Mapped[str | None] = mapped_column(String(120))
    size: Mapped[str | None] = mapped_column(String(40))
    industry: Mapped[str | None] = mapped_column(String(200))
    # active = tracked; harvested = seen on a board, not yet triaged; ignored = not relevant
    status: Mapped[str] = mapped_column(String(20), default="harvested", index=True)
    relevance: Mapped[float | None] = mapped_column(Float)
    discovered_via: Mapped[str | None] = mapped_column(String(100))
    careers_checked_at: Mapped[datetime | None] = mapped_column(DateTime)
    notes: Mapped[str | None] = mapped_column(Text)

    channels: Mapped[list[CompanyChannel]] = relationship(back_populates="company", cascade="all, delete-orphan")


class CompanyChannel(Base):
    """Where a company publishes jobs (own page, an ATS, MojPosao, LinkedIn, Joberty...)."""

    __tablename__ = "company_channels"
    __table_args__ = (UniqueConstraint("company_id", "channel", "ref"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(40))
    ref: Mapped[str] = mapped_column(String(1000))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    postings_seen: Mapped[int] = mapped_column(Integer, default=0)

    company: Mapped[Company] = relationship(back_populates="channels")


# ------------------------------------------------------------------ sources


class Source(TimestampMixin, Base):
    """Anything we poll: a board query, an ATS board, a custom careers page, a remote board."""

    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(300))
    kind: Mapped[str] = mapped_column(String(20))  # board | ats | careers | remote
    adapter: Mapped[str] = mapped_column(String(60))
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"), index=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Learned scraping recipe + free-form "memory" written by the recipe agent.
    recipe: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    recipe_version: Mapped[int] = mapped_column(Integer, default=0)
    memory_notes: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(20), default="hr")  # hr | remote_eu
    priority: Mapped[int] = mapped_column(Integer, default=50)  # higher runs first / survives budget squeeze
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    cadence_minutes: Mapped[int] = mapped_column(Integer, default=24 * 60)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_full_listing_at: Mapped[datetime | None] = mapped_column(DateTime)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    # new | ok | degraded | broken | needs_learning | learning | no_jobs_page
    health: Mapped[str] = mapped_column(String(20), default="new", index=True)
    health_reason: Mapped[str | None] = mapped_column(Text)
    avg_items: Mapped[float | None] = mapped_column(Float)
    baseline_done: Mapped[bool] = mapped_column(Boolean, default=False)
    content_hash: Mapped[str | None] = mapped_column(String(64))

    company: Mapped[Company | None] = relationship()
    runs: Mapped[list[SourceRun]] = relationship(back_populates="source", cascade="all, delete-orphan")


class SourceRun(Base):
    __tablename__ = "source_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20), default="running")  # running | ok | error | skipped
    complete_listing: Mapped[bool] = mapped_column(Boolean, default=False)
    items_seen: Mapped[int] = mapped_column(Integer, default=0)
    items_new: Mapped[int] = mapped_column(Integer, default=0)
    items_closed: Mapped[int] = mapped_column(Integer, default=0)
    items_reopened: Mapped[int] = mapped_column(Integer, default=0)
    details_fetched: Mapped[int] = mapped_column(Integer, default=0)
    requests: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    log: Mapped[str | None] = mapped_column(Text)

    source: Mapped[Source] = relationship(back_populates="runs")


# ------------------------------------------------------------------ postings & jobs


class JobCluster(TimestampMixin, Base):
    """One real-world job, possibly posted in several places (deduplicated postings)."""

    __tablename__ = "job_clusters"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"), index=True)
    company_norm: Mapped[str] = mapped_column(String(300), index=True)
    title: Mapped[str] = mapped_column(String(500))
    title_norm: Mapped[str] = mapped_column(String(500))
    city: Mapped[str | None] = mapped_column(String(120))
    mode: Mapped[str] = mapped_column(String(20), default="hr")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(20), default="open", index=True)  # open | closed
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False)
    is_evergreen: Mapped[bool] = mapped_column(Boolean, default=False)
    reposted: Mapped[bool] = mapped_column(Boolean, default=False)
    best_posting_id: Mapped[int | None] = mapped_column(Integer)
    prefilter_pass: Mapped[bool | None] = mapped_column(Boolean, index=True)
    prefilter_reason: Mapped[str | None] = mapped_column(String(300))
    triage_score: Mapped[int | None] = mapped_column(Integer, index=True)
    overall_score: Mapped[float | None] = mapped_column(Float, index=True)
    verdict: Mapped[str | None] = mapped_column(String(20))
    # Your own tracking: new | seen | interested | applied | interview | offer | rejected | hidden
    user_status: Mapped[str] = mapped_column(String(20), default="new", index=True)
    user_notes: Mapped[str | None] = mapped_column(Text)
    user_status_at: Mapped[datetime | None] = mapped_column(DateTime)
    instant_notified_at: Mapped[datetime | None] = mapped_column(DateTime)
    digest_notified_at: Mapped[datetime | None] = mapped_column(DateTime)

    postings: Mapped[list[Posting]] = relationship(back_populates="cluster")
    company: Mapped[Company | None] = relationship()


class Posting(TimestampMixin, Base):
    """One listing on one source."""

    __tablename__ = "postings"
    __table_args__ = (
        UniqueConstraint("source_id", "external_id"),
        Index("ix_postings_source_status", "source_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    external_id: Mapped[str] = mapped_column(String(300))
    url: Mapped[str] = mapped_column(String(2000))
    apply_url: Mapped[str | None] = mapped_column(String(2000))
    title: Mapped[str] = mapped_column(String(500))
    company_name: Mapped[str | None] = mapped_column(String(300))
    company_id: Mapped[int | None] = mapped_column(ForeignKey("companies.id", ondelete="SET NULL"), index=True)
    location: Mapped[str | None] = mapped_column(String(500))
    city: Mapped[str | None] = mapped_column(String(120))
    country: Mapped[str | None] = mapped_column(String(80))
    remote_type: Mapped[str] = mapped_column(String(20), default="unknown")  # onsite | hybrid | remote | unknown
    employment_type: Mapped[str | None] = mapped_column(String(80))
    seniority: Mapped[str | None] = mapped_column(String(80))
    salary_min: Mapped[float | None] = mapped_column(Float)
    salary_max: Mapped[float | None] = mapped_column(Float)
    salary_currency: Mapped[str | None] = mapped_column(String(10))
    salary_period: Mapped[str | None] = mapped_column(String(20))
    salary_text: Mapped[str | None] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    description_hash: Mapped[str | None] = mapped_column(String(64))
    details_fetched: Mapped[bool] = mapped_column(Boolean, default=False)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    missing_runs: Mapped[int] = mapped_column(Integer, default=0)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | closed
    reopen_count: Mapped[int] = mapped_column(Integer, default=0)
    is_baseline: Mapped[bool] = mapped_column(Boolean, default=False)
    mode: Mapped[str] = mapped_column(String(20), default="hr")
    lang: Mapped[str | None] = mapped_column(String(10))
    tags: Mapped[list[Any]] = mapped_column(JSON, default=list)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    cluster_id: Mapped[int | None] = mapped_column(ForeignKey("job_clusters.id", ondelete="SET NULL"), index=True)

    source: Mapped[Source] = relationship()
    cluster: Mapped[JobCluster | None] = relationship(back_populates="postings")


# ------------------------------------------------------------------ Claude outputs


class TriageResult(Base):
    __tablename__ = "triage_results"

    id: Mapped[int] = mapped_column(primary_key=True)
    cluster_id: Mapped[int] = mapped_column(ForeignKey("job_clusters.id", ondelete="CASCADE"), index=True)
    model: Mapped[str] = mapped_column(String(80))
    prompt_version: Mapped[str] = mapped_column(String(20))
    profile_version: Mapped[str] = mapped_column(String(20))
    score: Mapped[int] = mapped_column(Integer)
    relevant: Mapped[bool] = mapped_column(Boolean)
    reason: Mapped[str | None] = mapped_column(Text)
    extracted: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Evaluation(Base):
    __tablename__ = "evaluations"

    id: Mapped[int] = mapped_column(primary_key=True)
    cluster_id: Mapped[int] = mapped_column(ForeignKey("job_clusters.id", ondelete="CASCADE"), index=True)
    model: Mapped[str] = mapped_column(String(80))
    prompt_version: Mapped[str] = mapped_column(String(20))
    profile_version: Mapped[str] = mapped_column(String(20))
    scores: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    overall: Mapped[float] = mapped_column(Float)
    verdict: Mapped[str] = mapped_column(String(20))
    summary: Mapped[str | None] = mapped_column(Text)
    red_flags: Mapped[list[Any]] = mapped_column(JSON, default=list)
    extracted: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CoverLetter(TimestampMixin, Base):
    """A cover letter for one job, in two versions: the body of an application email, and a letter for a PDF.

    Both texts are stored complete (greeting, paragraphs, sign-off; paragraphs separated by blank lines) so you can
    edit them on the dashboard; the PDF is rendered from `letter_text` whenever it's needed.
    """

    __tablename__ = "cover_letters"

    id: Mapped[int] = mapped_column(primary_key=True)
    cluster_id: Mapped[int] = mapped_column(ForeignKey("job_clusters.id", ondelete="CASCADE"), index=True)
    model: Mapped[str] = mapped_column(String(80))
    prompt_version: Mapped[str] = mapped_column(String(20))
    profile_version: Mapped[str] = mapped_column(String(20))
    origin: Mapped[str] = mapped_column(String(20), default="auto")  # auto | cli | dashboard
    email_subject: Mapped[str] = mapped_column(String(300))
    email_text: Mapped[str] = mapped_column(Text)
    letter_text: Mapped[str] = mapped_column(Text)
    # Sentences the fact-check still couldn't match to the CV after the rewrites: [{version, quote, issue}].
    issues: Mapped[list[Any]] = mapped_column(JSON, default=list)
    checks: Mapped[int] = mapped_column(Integer, default=0)  # fact-check passes made
    edited_at: Mapped[datetime | None] = mapped_column(DateTime)
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime)


class LLMTask(Base):
    """Persistent queue so usage-limit errors only defer work instead of losing it."""

    __tablename__ = "llm_queue"
    __table_args__ = (Index("ix_llm_queue_pick", "status", "kind", "not_before"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(30))  # triage | rating | learn | discover_triage | cover_letter
    ref_id: Mapped[int] = mapped_column(Integer, index=True)
    priority: Mapped[int] = mapped_column(Integer, default=50)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | running | done | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    not_before: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class AgentRun(Base):
    __tablename__ = "agent_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(30))  # triage | rating | learn | repair | discover | profile | doctor
    source_id: Mapped[int | None] = mapped_column(Integer, index=True)
    model: Mapped[str] = mapped_column(String(80))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    num_turns: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str | None] = mapped_column(String(30))  # ok | error | deferred | max_turns | budget
    summary: Mapped[str | None] = mapped_column(Text)
    items: Mapped[int | None] = mapped_column(Integer)


class Playbook(TimestampMixin, Base):
    """Cross-site scraping knowledge the recipe agent accumulates (e.g. how an ATS exposes JSON)."""

    __tablename__ = "playbook"

    id: Mapped[int] = mapped_column(primary_key=True)
    topic: Mapped[str] = mapped_column(String(120), index=True)
    content: Mapped[str] = mapped_column(Text)
    author: Mapped[str] = mapped_column(String(30), default="agent")


# ------------------------------------------------------------------ ops


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))  # instant | digest | baseline | market | test | alert
    subject: Mapped[str] = mapped_column(String(300))
    cluster_ids: Mapped[list[Any]] = mapped_column(JSON, default=list)
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    status: Mapped[str] = mapped_column(String(20), default="sent")  # sent | failed | skipped
    error: Mapped[str | None] = mapped_column(Text)


class MarketSnapshot(Base):
    __tablename__ = "market_snapshots"
    __table_args__ = (UniqueConstraint("day", "scope", "metric", "dimension"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    scope: Mapped[str] = mapped_column(String(100))  # "all" or a source key
    metric: Mapped[str] = mapped_column(String(60))  # open | new | closed | by_city | by_tech ...
    dimension: Mapped[str] = mapped_column(String(200), default="")
    value: Mapped[float] = mapped_column(Float)


class ProviderUsage(Base):
    __tablename__ = "provider_usage"
    __table_args__ = (Index("ix_usage_provider_ts", "provider", "ts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    provider: Mapped[str] = mapped_column(String(20))  # brightdata | firecrawl | direct | claude
    operation: Mapped[str] = mapped_column(String(30))  # request | scrape | map | search | triage | rating ...
    units: Mapped[float] = mapped_column(Float, default=1.0)  # requests or credits
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    status_code: Mapped[int | None] = mapped_column(Integer)
    url: Mapped[str | None] = mapped_column(String(2000))
    purpose: Mapped[str | None] = mapped_column(String(60))
    source_id: Mapped[int | None] = mapped_column(Integer)


class DiscoveryCandidate(TimestampMixin, Base):
    __tablename__ = "discovery_candidates"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(300))
    norm_name: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    website: Mapped[str | None] = mapped_column(String(500))
    origin: Mapped[str | None] = mapped_column(String(100))
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="new", index=True)  # new | accepted | rejected
    reason: Mapped[str | None] = mapped_column(Text)


class AppState(Base):
    """Tiny key/value store for one-off flags (e.g. baseline digest sent)."""

    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
