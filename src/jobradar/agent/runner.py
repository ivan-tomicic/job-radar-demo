"""ClaudeRunner: every Claude call goes through here (Claude Agent SDK = Claude Code as a library).

* Auth: ANTHROPIC_API_KEY when configured, otherwise the local Claude Code login (personal use only —
  Anthropic requires API keys for agents you deploy or share).
* Isolation: built-in tools disabled, no user/project settings, hooks or plugins loaded, neutral cwd.
  The only tools Claude can use are the in-process MCP tools we pass (the recipe agent's fetch tools),
  so it can never make network requests from this machine except through our FetchRouter.
* Politeness on a subscription: rate-limit events are watched; when the window is nearly used up the
  runner raises ClaudeDeferred and the queue retries after the reset.
* An expired login, an API outage or a CLI that doesn't start raises ClaudeUnavailable (a ClaudeDeferred): the work
  waits for Claude to be back, and no task is charged an attempt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from jobradar.db.models import AgentRun
from jobradar.db.session import session_scope
from jobradar.settings import config, data_dir, env
from jobradar.util import utcnow

log = logging.getLogger(__name__)


class ClaudeError(RuntimeError):
    def __init__(self, message: str, *, cost_usd: float | None = None, usage: dict | None = None, num_turns: int | None = None):
        super().__init__(message)
        self.cost_usd, self.usage, self.num_turns = cost_usd, usage or {}, num_turns


class ClaudeDeferred(ClaudeError):
    """Usage limit reached (or close to it): retry after `retry_at`."""

    def __init__(self, message: str, retry_at: datetime):
        super().__init__(message)
        self.retry_at = retry_at


class ClaudeUnavailable(ClaudeDeferred):
    """Claude can't be used right now, whatever the task: the login expired, the API is overloaded or down, the CLI
    didn't start. Deferred like a usage limit, so no task is charged an attempt for it. Until 2026-12-25 these counted
    as task errors: an outage that outlasted a task's three attempts would have marked its jobs `failed` for good (the
    login did expire on 2026-12-19)."""


UNAVAILABLE_RETRY = timedelta(minutes=30)
_UNAVAILABLE_STATUS = (401, 403, 408, 500, 502, 503, 504, 529)
_AUTH_HINTS = ("failed to authenticate", "claude auth login", "run /login", "setup-token", "invalid api key",
               "oauth token has expired", "authentication_error", "credit balance is too low")
_OUTAGE_HINTS = ("overloaded", "api error: 5", "connection error", "request timed out", "econnreset", "econnrefused",
                 "etimedout", "fetch failed", "service unavailable", "bad gateway", "internal server error")


def _unavailable(status: int | None, detail: str, subtype: str | None = "success") -> bool:
    """A failed run that says Claude can't be used right now (as opposed to a problem with this task: max turns, the
    budget, a prompt the API refuses). By its words only when an API error ended the run (subtype "success" with
    is_error): the last answer of an agent that ran out of turns may well quote a page's "/login"."""
    if status in _UNAVAILABLE_STATUS:
        return True
    return subtype in (None, "success") and any(h in detail.lower() for h in _AUTH_HINTS + _OUTAGE_HINTS)


@dataclass
class ClaudeResult:
    data: Any
    text: str
    cost_usd: float | None
    num_turns: int | None
    input_tokens: int | None = None
    output_tokens: int | None = None
    utilization: float | None = None
    tool_calls: list[str] = field(default_factory=list)


_last_utilization: dict[str, Any] = {"value": None, "resets_at": None, "status": None}


def last_rate_limit() -> dict[str, Any]:
    return dict(_last_utilization)


def _cli_env() -> dict[str, str]:
    # Keep the user's claude.ai connectors (Notion, Gmail, ...) out of the app's sessions: they connect in the
    # background and would inject ~100k tokens of tool schemas into every multi-turn call.
    e: dict[str, str] = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
    key = env().anthropic_api_key
    if key:
        e["ANTHROPIC_API_KEY"] = key
    return e


def _scrub_nested_session_env() -> None:
    # When launched from inside a Claude Code session (e.g. during development), the CLI refuses nested
    # sessions. The app is its own process tree, so these markers are irrelevant to it.
    for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"):
        os.environ.pop(k, None)


def _message_stream(prompt: str, options):
    """The SDK's message stream, as an async generator we can close ourselves.

    `claude_agent_sdk.query()` wraps the client's generator without ever closing it. When we stop early (a usage
    limit raises ClaudeDeferred mid-stream), asyncio closed the abandoned generators all at once at shutdown and the
    SDK's cleanup failed with "aclose(): asynchronous generator is already running" (a traceback in the log each
    time). Closing the client's own generator runs its cleanup in order: the CLI subprocess is stopped right away."""
    try:
        from claude_agent_sdk._internal.client import InternalClient
    except ImportError:  # pragma: no cover - a future SDK moved it: the public API still works
        from claude_agent_sdk import query

        return query(prompt=prompt, options=options)
    return InternalClient().process_query(prompt=prompt, options=options)


async def _run(prompt: str, options, kind: str) -> ClaudeResult:
    from claude_agent_sdk import ResultMessage
    from claude_agent_sdk._errors import CLIConnectionError, ProcessError, ResultError

    result: ResultMessage | None = None
    texts: list[str] = []
    tools: list[str] = []
    util: float | None = None
    try:
        async with aclosing(_message_stream(prompt, options)) as stream:
            async for msg in _iterate(stream, kind, texts, tools):
                if isinstance(msg, ResultMessage):
                    result = msg
                elif isinstance(msg, float):
                    util = msg
    except ResultError as e:
        # The CLI yields the error ResultMessage and then exits non-zero; we already captured it above.
        if result is None:
            if _unavailable(e.api_error_status, " ".join([str(e), e.result or "", *e.errors]), e.subtype):
                raise ClaudeUnavailable(f"Claude unavailable ({kind}): {e}"[:500], utcnow() + UNAVAILABLE_RETRY) from e
            raise ClaudeError(f"Claude {kind} failed: {e}") from e
    except (CLIConnectionError, ProcessError) as e:  # the CLI didn't start or died (not a result it reported)
        if result is None:  # dying after its result changes nothing: the work is done
            raise ClaudeUnavailable(f"Claude Code couldn't run ({kind}): {e}"[:500], utcnow() + UNAVAILABLE_RETRY) from e
    except Exception as e:
        if "control request timeout" in str(e).lower():  # the CLI didn't answer its start-up handshake
            msg = f"Claude Code didn't start ({kind}): {e}"[:500]
            raise ClaudeUnavailable(msg, utcnow() + UNAVAILABLE_RETRY) from e
        raise
    return _finish(result, kind, texts, tools, util)


async def _iterate(stream, kind: str, texts: list[str], tools: list[str]):
    from claude_agent_sdk import AssistantMessage, RateLimitEvent, ResultMessage, ToolUseBlock

    async for msg in stream:
        if isinstance(msg, RateLimitEvent):
            info = msg.rate_limit_info
            util = getattr(info, "utilization", None)
            _last_utilization.update(value=util, resets_at=getattr(info, "resets_at", None), status=info.status)
            if info.status == "rejected":
                resets = getattr(info, "resets_at", None)
                retry = datetime.fromtimestamp(resets, UTC).replace(tzinfo=None) if resets else utcnow() + timedelta(hours=1)
                raise ClaudeDeferred(f"Claude usage limit reached ({kind})", retry)
            if util is not None:
                yield float(util)
        elif isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, ToolUseBlock):
                    tools.append(block.name)
                elif hasattr(block, "text"):
                    texts.append(block.text)
        elif isinstance(msg, ResultMessage):
            yield msg


def _finish(result, kind: str, texts: list[str], tools: list[str], util: float | None) -> ClaudeResult:
    if result is None:
        raise ClaudeError("no result message from Claude")
    if result.is_error or result.subtype != "success":
        status = getattr(result, "api_error_status", None)
        detail = "; ".join(map(str, result.errors or [])) or (result.result or "")
        if status == 429 or "rate limit" in detail.lower() or "usage limit" in detail.lower():
            raise ClaudeDeferred(f"Claude rate limited: {detail[:200]}", utcnow() + timedelta(minutes=30))
        if _unavailable(status, detail, result.subtype):
            raise ClaudeUnavailable(f"Claude unavailable ({kind}): {detail[:300]}", utcnow() + UNAVAILABLE_RETRY)
        raise ClaudeError(f"Claude {kind} failed: {result.subtype} {detail[:300]}", cost_usd=result.total_cost_usd,
                          usage=result.usage, num_turns=result.num_turns)
    usage = result.usage or {}
    return ClaudeResult(
        data=result.structured_output,
        text=result.result or "\n".join(texts),
        cost_usd=result.total_cost_usd,
        num_turns=result.num_turns,
        input_tokens=(usage.get("input_tokens") or 0) + (usage.get("cache_read_input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0),
        output_tokens=usage.get("output_tokens"),
        utilization=util,
        tool_calls=tools,
    )


def _check_headroom(kind: str) -> None:
    lim = _last_utilization
    if lim["value"] is not None and lim["value"] >= config().claude.defer_at_utilization and kind != "doctor":
        resets = lim["resets_at"]
        retry = datetime.fromtimestamp(resets, UTC).replace(tzinfo=None) if resets else utcnow() + timedelta(hours=1)
        if retry > utcnow():
            raise ClaudeDeferred(f"subscription window {lim['value']:.0%} used; deferring {kind}", retry)


def run_claude(
    prompt: str,
    *,
    kind: str,
    model: str,
    system: str,
    schema: dict | None = None,
    effort: str | None = None,
    max_turns: int = 3,
    max_budget_usd: float | None = None,
    mcp_servers: dict | None = None,
    allowed_tools: list[str] | None = None,
    source_id: int | None = None,
    items: int | None = None,
) -> ClaudeResult:
    """Run one Claude task synchronously and log it to agent_runs."""
    from claude_agent_sdk import ClaudeAgentOptions

    _check_headroom(kind)
    _scrub_nested_session_env()
    cwd = data_dir() / "claude_cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    opts: dict[str, Any] = {
        "model": model,
        "system_prompt": system,
        "tools": [],
        "allowed_tools": allowed_tools or [],
        "setting_sources": [],
        "strict_mcp_config": True,  # only our in-process MCP tools, never the user's configured servers
        "permission_mode": "dontAsk",
        "max_turns": max_turns,
        "cwd": str(cwd),
        "env": _cli_env(),
    }
    if schema is not None:
        opts["output_format"] = {"type": "json_schema", "schema": schema}
    if effort:
        opts["effort"] = effort
    if max_budget_usd:
        opts["max_budget_usd"] = max_budget_usd
    if mcp_servers:
        opts["mcp_servers"] = mcp_servers
    options = ClaudeAgentOptions(**opts)

    run = AgentRun(kind=kind, model=model, source_id=source_id, started_at=utcnow(), items=items)
    try:
        res = asyncio.run(_run(prompt, options, kind))
    except ClaudeUnavailable as e:  # deferred like a usage limit, but it's an error to see on the Usage page
        _log_run(run, outcome="error", summary=f"{type(e).__name__}: {e}"[:2000])
        raise
    except ClaudeDeferred as e:
        _log_run(run, outcome="deferred", summary=str(e))
        raise
    except ClaudeError as e:
        run.cost_usd, run.num_turns = e.cost_usd, e.num_turns
        run.input_tokens = sum(int(e.usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")) or None
        run.output_tokens = e.usage.get("output_tokens")
        _log_run(run, outcome="error", summary=f"{type(e).__name__}: {e}"[:2000])
        raise
    except Exception as e:
        _log_run(run, outcome="error", summary=f"{type(e).__name__}: {e}"[:2000])
        raise
    _log_run(run, outcome="ok", res=res)
    return res


def _log_run(run: AgentRun, *, outcome: str, summary: str | None = None, res: ClaudeResult | None = None) -> None:
    run.finished_at = utcnow()
    run.outcome = outcome
    run.summary = summary or (json.dumps(res.data)[:2000] if res and res.data is not None else (res.text[:2000] if res else None))
    if res is not None:
        run.cost_usd, run.num_turns = res.cost_usd, res.num_turns
        run.input_tokens, run.output_tokens = res.input_tokens, res.output_tokens
    with session_scope() as s:
        s.add(run)


def runs_today(kind: str) -> int:
    from sqlalchemy import func, select

    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    with session_scope() as s:
        return int(s.scalar(select(func.count()).select_from(AgentRun).where(
            AgentRun.kind == kind, AgentRun.started_at >= start, AgentRun.outcome == "ok")) or 0)


def items_today(kind: str) -> int:
    from sqlalchemy import func, select

    start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    with session_scope() as s:
        return int(s.scalar(select(func.coalesce(func.sum(AgentRun.items), 0)).where(
            AgentRun.kind == kind, AgentRun.started_at >= start, AgentRun.outcome == "ok")) or 0)
