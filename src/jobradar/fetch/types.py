from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class FetchError(RuntimeError):
    """A provider failed to deliver the page (after retries)."""

    def __init__(self, message: str, *, provider: str = "", status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.provider = provider
        self.status = status
        self.retryable = retryable


class BudgetExceeded(RuntimeError):
    """The monthly cap for a provider (or the soft cap for low-priority work) is reached."""

    def __init__(self, provider: str, used: float, cap: float, *, soft: bool, message: str | None = None):
        kind = "soft" if soft else "hard"
        super().__init__(message or f"{provider} {kind} budget reached: {used:g}/{cap:g} this month")
        self.provider = provider
        self.soft = soft


class ProviderNotConfigured(RuntimeError):
    pass


@dataclass
class FetchResult:
    url: str
    provider: str
    status: int
    text: str
    content_type: str | None = None
    from_cache: bool = False
    elapsed_ms: int = 0
    units: float = 1.0
    markdown: str | None = None
    links: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and bool(self.text)

    def json(self) -> Any:
        import json

        return json.loads(self.text)
