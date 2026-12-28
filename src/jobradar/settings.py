"""Configuration: secrets from .env, behaviour from config.yaml, the user from profile.yaml.

Every value has a sensible default, so a fresh clone works with only a .env and a profile.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class EnvSettings(BaseSettings):
    """Secrets and deployment-specific values (read from the environment / .env)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    brightdata_api_key: str | None = None
    brightdata_zone: str | None = None
    firecrawl_api_key: str | None = None
    # Optional. When unset, Claude calls use the local Claude Code login (personal use only).
    anthropic_api_key: str | None = None
    # Optional: the court register's open-data API (free registration at https://sudreg-data.gov.hr/), used by
    # `jobradar discover --import-register` to find small IT companies.
    sudreg_client_id: str | None = None
    sudreg_client_secret: str | None = None

    smtp_host: str | None = None
    smtp_port: int = 465
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_starttls: bool = False  # False = implicit TLS (port 465); True = STARTTLS (port 587)
    alert_email_to: str | None = None
    # Gmail shortcut: an address + app password is all that's needed (fills in the SMTP_* settings above).
    gmail_address: str | None = None
    gmail_app_password: str | None = None

    @model_validator(mode="after")
    def _gmail_defaults(self) -> EnvSettings:
        """GMAIL_ADDRESS + GMAIL_APP_PASSWORD → Gmail SMTP (implicit TLS on 465). Explicit SMTP_* settings win."""
        if self.gmail_address and self.gmail_app_password and not self.smtp_host:
            self.smtp_host, self.smtp_port, self.smtp_starttls = "smtp.gmail.com", 465, False
            self.smtp_user = self.gmail_address
            # Google shows app passwords as "abcd efgh ijkl mnop"; the spaces aren't part of it.
            self.smtp_password = self.gmail_app_password.replace(" ", "")
            self.smtp_from = self.smtp_from or f"Job Radar <{self.gmail_address}>"
            self.alert_email_to = self.alert_email_to or self.gmail_address
        return self

    database_url: str = "sqlite:///data/jobradar.db"
    jobradar_config: str = "config.yaml"
    jobradar_profile: str = "profile.yaml"
    jobradar_data_dir: str = "data"
    base_url: str = "http://localhost:8765"


# ---------------------------------------------------------------- config.yaml


class BudgetConfig(BaseModel):
    brightdata_monthly_requests: int = 5000
    firecrawl_monthly_credits: int = 900
    # Firecrawl stops when the account itself has this many credits left, read live from Firecrawl (so it also sees
    # credits used outside the app). While that reading works, firecrawl_monthly_credits and the soft limit don't
    # apply to Firecrawl; they are the fallback when it can't be read. 0 = always use the monthly cap instead.
    firecrawl_reserve_credits: int = 100
    # At this share of a monthly cap, low-priority work (careers pages, discovery) is deferred.
    soft_limit_ratio: float = 0.8
    # BrightData pay-as-you-go price above the monthly free tier, and the balance below which you get a warning.
    brightdata_price_per_1k: float = 1.5
    brightdata_low_balance_usd: float = 5.0
    # Email when the BrightData balance lasts only this many days at the last 7 days' pace. Once, and again after you
    # have added funds and it runs low again; 0 = off.
    balance_alert_days: float = 7.0
    # Other apps that spend the same balance: name -> their SQLite database, whose `usage` table (ts in UTC, units) is
    # read (never written) to know the whole pace.
    brightdata_shared_with: dict[str, str] = Field(default_factory=dict)
    # Email when another provider limit (the free requests, the app's caps, the Firecrawl reserve) is reached within
    # this many days, before it resets. Once per limit and period; 0 = off.
    runout_alert_days: float = 5.0


class ClaudeConfig(BaseModel):
    triage_model: str = "claude-haiku-5-5"
    rating_model: str = "claude-opus-5-5"
    agent_model: str = "claude-opus-5-5"
    triage_effort: Literal["low", "medium", "high"] = "low"
    rating_effort: Literal["low", "medium", "high", "xhigh"] = "medium"
    agent_effort: Literal["low", "medium", "high", "xhigh"] = "high"
    triage_batch_size: int = 20
    rating_batch_size: int = 6
    max_triage_calls_per_day: int = 40
    max_ratings_per_day: int = 40
    max_agent_sessions_per_day: int = 12
    # Stop starting new Claude work when the subscription window is this full.
    defer_at_utilization: float = 0.85
    agent_max_turns: int = 30
    agent_max_budget_usd: float = 1.5


class FetchConfig(BaseModel):
    allow_direct_public_apis: bool = False
    cache_ttl_minutes: int = 30
    firecrawl_requests_per_minute: int = 8
    brightdata_max_retries: int = 3
    timeout_seconds: float = 120.0


class ThresholdConfig(BaseModel):
    triage_shortlist_min: int = 5
    instant_alert_min: float = 8.0
    digest_min: float = 6.5
    # Claude's verdict bounds the weighted score: a job it says to skip (e.g. "8+ years required" with a perfect stack)
    # stays out of the digest, and a "maybe" gets no instant alert or cover letter.
    skip_score_cap: float = 5.9
    maybe_score_cap: float = 7.9
    evergreen_days: int = 75
    close_after_missing_runs: int = 2
    dedup_window_days: int = 45
    # Two titles spelled almost alike (rapidfuzz token_sort_ratio at least this) name the same job; see dedup.title_match.
    dedup_title_score: int = 92


class ScheduleConfig(BaseModel):
    tick_minutes: int = 10
    digest_hour: int = 18
    market_snapshot_hour: int = 0  # 0 = first tick of the day; a late hour is missed whenever the laptop sleeps
    market_email_weekday: int = 0  # Monday
    market_email_hour: int = 8
    discovery_day_of_month: int = 1
    timezone: str = "Europe/Zagreb"


class DiscoveryConfig(BaseModel):
    # Companies imported from lists (Joberty's directory, the court register) wait as "candidate" until Claude triages
    # them (Haiku, ~30 per call); the ones it keeps get their careers page looked up (~2-3 proxy requests each). Both run
    # a little at a time from the background job, only when no job is waiting for Claude, so regular work comes first.
    triage_batches_per_day: int = 40
    companies_per_day: int = 80
    # The court register is imported again this often (needs SUDREG_CLIENT_ID/SECRET); 0 turns it off.
    register_every_days: int = 21


class CoverLetterConfig(BaseModel):
    # Opus writes a cover letter for every open job rated at least min_score: an email version (the body of an
    # application email) and a PDF letter, always in English. A second Opus pass checks every claim against your CV.
    # The letters arrive with the job's alert email (or in their own email if the alert went out first).
    enabled: bool = True
    min_score: float = 8.0
    model: str = "claude-opus-5-5"
    effort: Literal["low", "medium", "high", "xhigh"] = "high"
    max_per_day: int = 10  # written by the background job; ones you ask for (dashboard, `letters --job`) don't count
    max_revisions: int = 2  # rewrites when the fact-check finds a claim the CV doesn't support
    # Cover letters you wrote yourself (.tex, .md or .txt): they set the tone and length. Facts come only from the CV.
    examples_dir: str = "cover_letter_examples"
    # A .ttf/.ttc font for the PDF; empty = Times New Roman (Windows, macOS) or Liberation/DejaVu Serif (Linux).
    font: str = ""
    font_size: float = 11.0


class BackupConfig(BaseModel):
    # Folder for database backups; empty = data/backups. Point it at a synced folder (iCloud Drive, Google Drive,
    # Dropbox, OneDrive) and every backup also lands off this machine.
    dir: str = ""
    every_days: int = 7  # automatic backup from the background job; 0 = off
    keep: int = 8  # newest backups kept in the folder


class MarketEvent(BaseModel):
    """A change in what Job Radar tracks, drawn as a dashed line on the market page's "Open IT jobs" chart."""

    day: date
    label: str  # short: the key under the chart
    detail: str = ""  # the tooltip of that day


class AppConfig(BaseModel):
    backup: BackupConfig = Field(default_factory=BackupConfig)
    budgets: BudgetConfig = Field(default_factory=BudgetConfig)
    claude: ClaudeConfig = Field(default_factory=ClaudeConfig)
    cover_letters: CoverLetterConfig = Field(default_factory=CoverLetterConfig)
    discovery: DiscoveryConfig = Field(default_factory=DiscoveryConfig)
    fetch: FetchConfig = Field(default_factory=FetchConfig)
    # Sources added or retired in bulk move the open-jobs count while the market itself stays put; each one listed
    # here is marked on that chart so the jump isn't read as hiring.
    market_events: list[MarketEvent] = Field(default_factory=list)
    thresholds: ThresholdConfig = Field(default_factory=ThresholdConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    # Per-source overrides keyed by source key, merged into the source's config at sync time.
    sources: dict[str, dict] = Field(default_factory=dict)


# ---------------------------------------------------------------- profile.yaml


class Preferences(BaseModel):
    target_roles: list[str] = Field(default_factory=lambda: ["backend developer", "full-stack developer"])
    seniority: list[str] = Field(default_factory=lambda: ["junior", "medior"])
    years_experience: float = 1.0
    preferred_stack: list[str] = Field(default_factory=list)
    open_to_learn: list[str] = Field(default_factory=list)
    avoid_stack: list[str] = Field(default_factory=list)
    home_city: str = "Zagreb"
    onsite_ok_cities: list[str] = Field(default_factory=lambda: ["Zagreb"])
    work_modes: list[str] = Field(default_factory=lambda: ["remote", "hybrid", "onsite"])
    min_salary_eur_net_month: float | None = None
    current_salary_eur_net_month: float | None = None  # what you earn now; stated salaries are rated against it
    languages: list[str] = Field(default_factory=lambda: ["Croatian", "English"])
    dealbreakers: list[str] = Field(default_factory=list)
    notes: str = ""


def approx_gross_eur(net: float) -> int:
    """Monthly gross pay that gives `net` in Zagreb, so Claude can compare ads quoting gross (bruto).

    Approximate, 2025 rules: 20% pension contributions, 600 EUR personal allowance, income tax 23.6% up to 5,000 EUR
    taxable a month and 35.4% above; ignores dependants and other reliefs.
    """
    gross = (net - 0.236 * 600) / (0.8 * (1 - 0.236))
    if 0.8 * gross - 600 > 5000:
        gross = (net + 0.236 * 5000 - 0.354 * 5600) / (0.8 * (1 - 0.354))
    return round(gross / 10) * 10


DEFAULT_WEIGHTS: dict[str, float] = {
    "tech_fit": 0.22,
    "role_fit": 0.15,
    "seniority_fit": 0.15,
    "location_fit": 0.12,
    "remote_fit": 0.06,
    "compensation": 0.08,
    "company_quality": 0.10,
    "growth": 0.07,
    "language_fit": 0.05,
}


class Profile(BaseModel):
    name: str = "Candidate"
    full_name: str = ""  # how you sign letters; empty = `name`
    mode: Literal["hr_only", "hr_plus_remote_eu"] = "hr_only"
    cv_markdown: str = ""
    preferences: Preferences = Field(default_factory=Preferences)
    weights: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_WEIGHTS))

    @property
    def signature(self) -> str:
        return self.full_name or self.name

    @property
    def version(self) -> str:
        """Short content hash; evaluations remember which profile they were made against."""
        blob = json.dumps(self.model_dump(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode()).hexdigest()[:12]

    def summary_for_prompt(self) -> str:
        p = self.preferences
        lines = [
            f"Candidate: {self.name}",
            f"Search mode: {'Croatia only' if self.mode == 'hr_only' else 'Croatia + remote roles open to EU residents'}",
            f"Target roles: {', '.join(p.target_roles)}",
            f"Wanted seniority: {', '.join(p.seniority)} (about {p.years_experience:g} years of professional experience)",
            f"Preferred stack: {', '.join(p.preferred_stack) or '-'}",
            f"Open to learning: {', '.join(p.open_to_learn) or '-'}",
            f"Avoid: {', '.join(p.avoid_stack) or '-'}",
            f"Home city: {p.home_city}; on-site OK in: {', '.join(p.onsite_ok_cities)}; work modes OK: {', '.join(p.work_modes)}",
            f"Minimum net salary: {str(p.min_salary_eur_net_month) + ' EUR/month' if p.min_salary_eur_net_month else 'not set'}",
            (f"Current net salary: {p.current_salary_eur_net_month:g} EUR/month (about "
             f"{approx_gross_eur(p.current_salary_eur_net_month)} EUR gross in Zagreb); a new job should pay more"
             if p.current_salary_eur_net_month else "Current net salary: not set"),
            f"Languages: {', '.join(p.languages)}",
            f"Dealbreakers: {'; '.join(p.dealbreakers) or '-'}",
        ]
        if p.notes:
            lines.append(f"Notes: {p.notes}")
        return "\n".join(lines)


# ---------------------------------------------------------------- loading


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return data


def env_file() -> Path:
    import os

    # JOBRADAR_ENV_FILE lets tests (and alternate setups) point away from the real .env.
    return Path(os.environ.get("JOBRADAR_ENV_FILE", ".env"))


@lru_cache
def env() -> EnvSettings:
    return EnvSettings(_env_file=env_file())


@lru_cache
def config() -> AppConfig:
    return AppConfig.model_validate(_read_yaml(Path(env().jobradar_config)))


def load_profile(path: str | Path | None = None) -> Profile:
    p = Path(path or env().jobradar_profile)
    if not p.exists():
        example = Path("profile.example.yaml")
        if example.exists():
            return Profile.model_validate(_read_yaml(example))
        return Profile()
    return Profile.model_validate(_read_yaml(p))


def data_dir() -> Path:
    d = Path(env().jobradar_data_dir)
    d.mkdir(parents=True, exist_ok=True)
    return d


def reset_caches() -> None:
    """For tests: forget cached env/config after changing environment variables."""
    env.cache_clear()
    config.cache_clear()
