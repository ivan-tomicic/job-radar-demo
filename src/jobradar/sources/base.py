"""Source adapter contract.

An adapter turns a source (a board query, an ATS board, a careers page...) into `PostingDraft`s.
Adapters only fetch (through RunContext.fetch → FetchRouter) and parse; all DB work happens in the pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar

from jobradar.fetch.types import FetchResult


@dataclass
class PostingDraft:
    external_id: str
    url: str
    title: str
    company_name: str | None = None
    company_url: str | None = None  # company profile / website, used for discovery
    location: str | None = None
    city: str | None = None
    country: str | None = None
    remote_type: str = "unknown"  # onsite | hybrid | remote | unknown
    employment_type: str | None = None
    seniority: str | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: str | None = None
    salary_text: str | None = None
    description: str | None = None
    posted_at: datetime | None = None
    expires_at: datetime | None = None
    apply_url: str | None = None
    lang: str | None = None
    tags: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)
    details_complete: bool = False
    # Only says "this already-stored posting is still listed" (e.g. a link whose page wasn't fetched again): it keeps
    # the posting open but must not overwrite what was stored from the full page (title, location, country...).
    stub: bool = False
    # The list named no place, so the country is Croatia by assumption: it must not replace the place a posting
    # already knows (from the job's own page, or an earlier read).
    country_assumed: bool = False


@dataclass
class Listing:
    drafts: list[PostingDraft]
    # True when the listing enumerates *every* open posting of the source. Only complete listings may
    # close postings that disappeared; incremental listings (e.g. "posted in the last 24h") may not.
    complete: bool = False
    notes: list[str] = field(default_factory=list)
    # llm_extract recipes: the page didn't change since last run → what it listed then is still listed, and a posting
    # already missing from it is missing again (one more miss towards closing).
    unchanged: bool = False
    content_hash: str | None = None
    # The executor learned something about the recipe (e.g. "this page needs rendering"): merged into Source.recipe.
    recipe_patch: dict[str, Any] | None = None
    # An adapter learned something about the source (e.g. Workday's Croatia location facet): merged into Source.config,
    # so later runs skip the request that found it.
    config_patch: dict[str, Any] | None = None


@dataclass
class RunContext:
    router: Any  # FetchRouter (Any to avoid import cycles in tests)
    source_key: str
    source_id: int | None = None
    config: dict[str, Any] = field(default_factory=dict)
    known_ids: set[str] = field(default_factory=set)
    # The source's open postings, external id -> title: a careers page read by a model words a title differently from
    # run to run, and a new id with a known title is still that job (careers.executor.settle_ids).
    open_titles: dict[str, str] = field(default_factory=dict)
    priority: int = 50
    baseline: bool = False  # first ever run of the source: enumerate deeper
    full_listing: bool = False  # caller wants a complete enumeration this run (closing detection)
    requests: int = 0
    log: list[str] = field(default_factory=list)

    def fetch(self, url: str, **kw: Any) -> FetchResult:
        kw.setdefault("purpose", f"source:{self.source_key}")
        kw.setdefault("priority", self.priority)
        kw.setdefault("source_id", self.source_id)
        res = self.router.get(url, **kw)
        if not res.from_cache:
            self.requests += 1
        return res

    def note(self, msg: str) -> None:
        self.log.append(msg)


class SourceAdapter:
    name: ClassVar[str] = ""
    # Whether detail pages add something worth a request (descriptions etc.)
    has_details: ClassVar[bool] = False
    # An incremental source whose listing never says that a job closed (LinkedIn lists the last day's jobs): open
    # postings it hasn't listed for a while get their page checked by still_open (ingest._recheck_candidates).
    rechecks_open: ClassVar[bool] = False

    def listing(self, ctx: RunContext) -> Listing:  # pragma: no cover - interface
        raise NotImplementedError

    def needs_detail(self, draft: PostingDraft) -> bool:
        return self.has_details and not draft.details_complete

    def detail(self, ctx: RunContext, draft: PostingDraft) -> PostingDraft:
        return draft

    def still_open(self, ctx: RunContext, draft: PostingDraft) -> bool | None:
        """Whether the posting's own page still takes applications; None when the page doesn't say."""
        return None


ADAPTERS: dict[str, type[SourceAdapter]] = {}


def register(cls: type[SourceAdapter]) -> type[SourceAdapter]:
    if not cls.name:
        raise ValueError("adapter needs a name")
    ADAPTERS[cls.name] = cls
    return cls


ADAPTER_MODULES = (
    "jobradar.sources.boards",
    "jobradar.sources.remote",
    "jobradar.ats.adapters",
    "jobradar.careers.executor",
)


def load_adapters() -> None:
    """Import adapter modules so their @register decorators run."""
    import importlib

    for mod in ADAPTER_MODULES:
        try:
            importlib.import_module(mod)
        except ModuleNotFoundError as e:  # pragma: no cover - module not built yet
            if e.name != mod:
                raise


def get_adapter(name: str) -> SourceAdapter:
    load_adapters()
    if name not in ADAPTERS:
        raise KeyError(f"unknown adapter {name!r}")
    return ADAPTERS[name]()
