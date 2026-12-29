from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any, Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field

from retcom.llm.fake import FakeProvider, FakeTurn
from retcom.llm.provider import LLMError
from retcom.llm.types import TextDelta, ToolOutcome, ToolSpec, Transcript, TurnResult, Usage


class Inner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=40)  # a property NAMED "title" must survive
    n: int = Field(default=3, ge=1, le=10)


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=r"^[A-Z]{1,20}$")
    kind: Literal["a", "b"]
    limit: int | None = None
    items: list[Inner] = Field(default_factory=list, max_length=5)


def _walk(node: Any) -> list[dict[str, Any]]:
    out = []
    if isinstance(node, dict):
        out.append(node)
        for v in node.values():
            out.extend(_walk(v))
    elif isinstance(node, list):
        for v in node:
            out.extend(_walk(v))
    return out


def test_tool_spec_is_a_strict_function() -> None:
    api = ToolSpec("get_x", "Get x.", Args).to_api()
    fn = api["function"]
    assert api["type"] == "function" and fn["name"] == "get_x" and fn["strict"] is True
    p = fn["parameters"]
    assert p["additionalProperties"] is False
    assert set(p["required"]) == {"symbol", "kind", "limit", "items"}
    assert p["properties"]["kind"]["enum"] == ["a", "b"]
    inner = p["properties"]["items"]["items"]  # inlined: not every provider follows $ref
    assert inner["additionalProperties"] is False and set(inner["properties"]) == {"title", "n"}
    banned = {"minLength", "maxLength", "minimum", "maximum", "pattern", "default", "maxItems"}
    for node in _walk(p):
        if "type" in node or "anyOf" in node:  # keyword positions, not property names
            assert not ((set(node) - {"properties"}) & banned), node


def test_usage_adds_tokens_and_cost() -> None:
    u = Usage(input_tokens=1, output_tokens=2, cache_read_tokens=3, cost_usd=Decimal("0.01"))
    u.add(Usage(input_tokens=10, output_tokens=20, cache_read_tokens=30, cost_usd=Decimal("0.02")))
    assert (u.input_tokens, u.output_tokens, u.cache_read_tokens) == (11, 22, 33)
    assert u.cost_usd == Decimal("0.03")


def test_transcript_tool_results_in_one_message() -> None:
    t = Transcript()
    t.user_text("hi")
    t.assistant([{"type": "text", "text": "x"}])
    t.tool_results([ToolOutcome("a", "{}"), ToolOutcome("b", "err", is_error=True)])
    last = t.messages[-1]
    assert last["role"] == "user" and len(last["content"]) == 2
    assert "is_error" not in last["content"][0] and last["content"][1]["is_error"] is True


async def _collect(p: FakeProvider) -> list[Any]:
    return [
        e
        async for e in p.stream_turn(
            system="s",
            messages=[{"role": "user", "content": "q"}],
            tools=[],
            effort="low",
            max_tokens=100,
        )
    ]


def test_fake_provider_streams_then_result() -> None:
    p = FakeProvider([FakeTurn(text="x" * 90, tool_calls=(("get_quote", {"symbol": "TCS"}),))])
    events = asyncio.run(_collect(p))
    assert all(isinstance(e, TextDelta) for e in events[:-1]) and len(events) == 4
    end = events[-1]
    assert isinstance(end, TurnResult) and end.stop_reason == "tool_use"
    assert end.tool_calls[0].name == "get_quote" and end.tool_calls[0].input == {"symbol": "TCS"}
    assert p.requests[0].effort == "low"


def test_fake_provider_scripted_error_and_exhaustion() -> None:
    p = FakeProvider([FakeTurn(error=LLMError("rate_limited"))])
    with pytest.raises(LLMError) as e:
        asyncio.run(_collect(p))
    assert e.value.code == "rate_limited"
    with pytest.raises(LLMError):
        asyncio.run(_collect(p))


def test_fake_structured_validates() -> None:
    class Out(BaseModel):
        intent: Literal["x", "y"]

    p = FakeProvider(structured=[{"intent": "x"}, {"intent": "bad"}])
    out, _ = asyncio.run(
        p.structured(system="", prompt="p", output=Out, effort="low", max_tokens=10)
    )
    assert out.intent == "x"
    with pytest.raises(LLMError) as e:  # same mapping as the real provider
        asyncio.run(p.structured(system="", prompt="p", output=Out, effort="low", max_tokens=10))
    assert e.value.code == "invalid_output"
