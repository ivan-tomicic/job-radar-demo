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
