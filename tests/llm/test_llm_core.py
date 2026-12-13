from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any, Literal

import pytest
from pydantic import BaseModel, ConfigDict, Field

from retcom.llm.fake import FakeProvider, FakeTurn
from retcom.llm.pricing import Price, cost_usd
from retcom.llm.provider import LLMError, capabilities_of
from retcom.llm.schema import strict_schema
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


def test_strict_schema_objects_closed_and_all_required() -> None:
    s = strict_schema(Args)
    assert s["additionalProperties"] is False
    assert set(s["required"]) == {"symbol", "kind", "limit", "items"}
    inner = s["$defs"]["Inner"]
    assert inner["additionalProperties"] is False
    assert set(inner["properties"]) == {"title", "n"}  # property named "title" kept
    assert set(inner["required"]) == {"title", "n"}


def test_strict_schema_drops_unsupported_keywords() -> None:
    s = strict_schema(Args)
    banned = {"minLength", "maxLength", "minimum", "maximum", "pattern", "default", "maxItems"}
    for node in _walk(s):
        keys = set(node) - {"properties", "$defs"}
        # keyword positions only: property maps are checked separately above
        if "type" in node or "anyOf" in node or "$ref" in node:
            assert not (keys & banned), node
    assert s["properties"]["kind"]["enum"] == ["a", "b"]


def test_tool_spec_to_api() -> None:
    api = ToolSpec("get_x", "Get x.", Args).to_api()
    assert api["strict"] is True and api["eager_input_streaming"] is True
    assert api["input_schema"]["additionalProperties"] is False


def test_cost_usd_known_answer_and_rounding() -> None:
    p = Price(Decimal(4), Decimal(20), Decimal("0.20"), Decimal(5))
    u = Usage(
        input_tokens=10_000, output_tokens=1_000, cache_read_tokens=50_000, cache_write_tokens=2_000
    )
    # 0.04 + 0.02 + 0.01 + 0.01
    assert cost_usd(p, u) == Decimal("0.080000")
    assert cost_usd(p, Usage()) == Decimal("0.000000")
    assert cost_usd(p, Usage(input_tokens=1)) == Decimal("0.000004")
    assert cost_usd(
        Price(Decimal("0.1"), Decimal(0), Decimal(0), Decimal(0)), Usage(input_tokens=5)
    ) == Decimal("0.000001")  # 0.0000005 rounds half up


def test_cost_usd_rejects_negative() -> None:
    p = Price(Decimal(4), Decimal(20), Decimal("0.20"), Decimal(5))
    with pytest.raises(ValueError):
        cost_usd(p, Usage(input_tokens=-1))
    with pytest.raises(ValueError):
        Price(Decimal(-1), Decimal(0), Decimal(0), Decimal(0))


def test_capabilities_longest_prefix() -> None:
    assert capabilities_of("claude-opus-5-5").server_fallback is True
    assert capabilities_of("claude-sonnet-5-5").server_fallback is True
    assert capabilities_of("claude-sonnet-5").server_fallback is False
    unknown = capabilities_of("some-other-model")
    assert unknown.strict_tools is False and unknown.max_context_tokens == 200_000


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
