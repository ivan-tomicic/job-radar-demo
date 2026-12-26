from __future__ import annotations

import asyncio

import pytest
from claude_agent_sdk import RateLimitEvent
from claude_agent_sdk.types import RateLimitInfo

from jobradar.agent import runner


def test_a_usage_limit_mid_stream_closes_the_sdk_stream_in_order(monkeypatch):
    """Regression: the abandoned SDK generators were closed concurrently at shutdown ("aclose(): asynchronous
    generator is already running" in the log), and the CLI subprocess was left to that race."""
    events: list[str] = []

    async def inner():  # stands in for the SDK's inner generator, whose cleanup stops the CLI subprocess
        try:
            yield RateLimitEvent(RateLimitInfo(status="allowed", utilization=0.5), uuid="1", session_id="s")
            yield RateLimitEvent(RateLimitInfo(status="rejected", resets_at=4102444800), uuid="2", session_id="s")
            yield "never reached"
        finally:
            events.append("inner closed")

    async def stream():  # stands in for InternalClient.process_query: closes its inner generator itself
        gen = inner()
        try:
            async for msg in gen:
                yield msg
        finally:
            await gen.aclose()
            events.append("stream closed")

    monkeypatch.setattr(runner, "_message_stream", lambda prompt, options: stream())
    with pytest.raises(runner.ClaudeDeferred) as e:
        asyncio.run(runner._run("hi", None, "triage"))
    assert e.value.retry_at.year == 2100
    assert events == ["inner closed", "stream closed"], "closed while the run is still going, inner first"


def _failed(result: str = "", *, status: int | None = None, subtype: str = "success", errors=None):
    from types import SimpleNamespace

    return SimpleNamespace(is_error=True, subtype=subtype, api_error_status=status, errors=errors, result=result,
                           total_cost_usd=None, usage={}, num_turns=1)


def test_claude_being_unavailable_defers_the_work_and_a_task_problem_does_not():
    """The login expired on 2026-12-19 ("Failed to authenticate") and the CLI failed to start on 2026-11-19. As task
    errors they counted as attempts of the tasks in the batch, and a third would have dropped their jobs for good."""
    expired = ("Failed to authenticate: this login reached its time limit and cannot be renewed. Run `claude auth "
               "login` to sign in again")
    for res in (_failed(expired), _failed("API Error: 529 Overloaded", status=529), _failed(status=401),
                _failed(errors=["API Error: Connection error."])):
        with pytest.raises(runner.ClaudeUnavailable) as e:
            runner._finish(res, "triage", [], [], None)
        assert isinstance(e.value, runner.ClaudeDeferred), "deferred: no task is charged an attempt"
    for res in (_failed(subtype="error_max_turns"), _failed("prompt is too long", status=400),
                _failed("Reached maximum budget ($1.5)"),
                _failed("The jobs are behind https://firma.hr/login, run /login there", subtype="error_max_turns")):
        with pytest.raises(runner.ClaudeError) as e:
            runner._finish(res, "learn", [], [], None)
        assert not isinstance(e.value, runner.ClaudeDeferred), "a problem with the task itself is still an error"


def test_a_cli_that_doesnt_start_is_unavailable_not_a_task_error(monkeypatch):
    from claude_agent_sdk._errors import ProcessError

    def failing(exc):
        async def stream():
            raise exc
            yield  # an async generator

        return lambda prompt, options: stream()

    for exc in (Exception("Control request timeout: initialize"), ProcessError("Command failed", exit_code=3221225794)):
        monkeypatch.setattr(runner, "_message_stream", failing(exc))
        with pytest.raises(runner.ClaudeUnavailable):
            asyncio.run(runner._run("hi", None, "extract"))
    monkeypatch.setattr(runner, "_message_stream", failing(KeyError("a bug of ours")))
    with pytest.raises(KeyError):
        asyncio.run(runner._run("hi", None, "extract"))

    from claude_agent_sdk import ResultMessage

    async def done_then_dies():  # the CLI reported its result, then exited badly: the result stands
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1,
                            session_id="s", result="ok", structured_output={"jobs": []}, usage={})
        raise ProcessError("Command failed", exit_code=1)

    monkeypatch.setattr(runner, "_message_stream", lambda prompt, options: done_then_dies())
    assert asyncio.run(runner._run("hi", None, "extract")).data == {"jobs": []}
