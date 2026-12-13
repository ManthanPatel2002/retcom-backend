"""AnthropicProvider against a stub SDK client: request shape, result mapping, error mapping. No network."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Self

import anthropic
import httpx
import pytest
from pydantic import BaseModel, ConfigDict

from retcom.llm.anthropic_provider import FALLBACK_BETA, AnthropicProvider, map_error
from retcom.llm.provider import LLMError
from retcom.llm.types import TextDelta, ToolSpec, TurnResult


class Q(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str


def _final(stop: str = "tool_use") -> Any:
    return SimpleNamespace(
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text="Checking."),
            SimpleNamespace(
                type="tool_use", id="toolu_1", name="get_quote", input={"symbol": "TCS"}
            ),
        ],
        stop_reason=stop,
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=5,
            cache_read_input_tokens=7,
            cache_creation_input_tokens=None,
        ),
        model="claude-opus-5-5",
    )


class _Stream:
    def __init__(
        self, final: Any, events: list[Any], raise_in_iter: Exception | None = None
    ) -> None:
        self._final, self._events, self._raise = final, events, raise_in_iter

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *a: object) -> None:
        return None

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Any:
        if self._raise is not None:
            raise self._raise
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)

    async def get_final_message(self) -> Any:
        return self._final


class _Messages:
    def __init__(
        self, stream: _Stream | None = None, created: Any = None, exc: Exception | None = None
    ) -> None:
        self.kwargs: dict[str, Any] = {}
        self._stream, self._created, self._exc = stream, created, exc

    def stream(self, **kw: Any) -> _Stream:
        self.kwargs = kw
        if self._exc is not None:
            raise self._exc
        assert self._stream is not None
        return self._stream

    async def create(self, **kw: Any) -> Any:
        self.kwargs = kw
        if self._exc is not None:
            raise self._exc
        return self._created


def _provider(msgs: _Messages, model: str = "claude-opus-5-5") -> AnthropicProvider:
    p = AnthropicProvider("sk-test-not-real", model)
    p._client = SimpleNamespace(beta=SimpleNamespace(messages=msgs))  # type: ignore[assignment]
    return p


async def _run(p: AnthropicProvider) -> list[Any]:
    return [
        e
        async for e in p.stream_turn(
            system="sys",
            messages=[{"role": "user", "content": "q"}],
            tools=[ToolSpec("get_quote", "Quote.", Q)],
            effort="medium",
            max_tokens=1000,
        )
    ]


def test_stream_turn_request_shape_and_result() -> None:
    msgs = _Messages(
        _Stream(
            _final(), [SimpleNamespace(type="text", text="Check"), SimpleNamespace(type="thinking")]
        )
    )
    events = asyncio.run(_run(_provider(msgs)))
    kw = msgs.kwargs
    assert kw["model"] == "claude-opus-5-5" and kw["thinking"] == {"type": "adaptive"}
    assert kw["tool_choice"] == {"type": "auto"} and kw["cache_control"] == {"type": "ephemeral"}
    assert kw["output_config"] == {"effort": "medium"}
    assert kw["betas"] == [FALLBACK_BETA] and kw["fallbacks"] == "default"
    assert kw["tools"][0]["strict"] is True
    assert events[0] == TextDelta("Check")
    end = events[-1]
    assert isinstance(end, TurnResult)
    assert end.stop_reason == "tool_use" and end.text == "Checking."
    assert end.tool_calls[0].input == {"symbol": "TCS"}
    assert len(end.assistant_content) == 3  # thinking block kept for the history
    assert end.usage.cache_read_tokens == 7 and end.usage.cache_write_tokens == 0


def test_no_fallback_beta_on_models_without_it() -> None:
    msgs = _Messages(_Stream(_final("end_turn"), []))
    asyncio.run(_run(_provider(msgs, "claude-sonnet-5")))
    assert "betas" not in msgs.kwargs and "fallbacks" not in msgs.kwargs


def test_unparseable_tool_json_maps_to_invalid_output() -> None:
    msgs = _Messages(_Stream(_final(), [], raise_in_iter=ValueError("bad json")))
    with pytest.raises(LLMError) as e:
        asyncio.run(_run(_provider(msgs)))
    assert e.value.code == "invalid_output"


def _status_error(cls: type[anthropic.APIStatusError], code: int) -> anthropic.APIStatusError:
    req = httpx.Request("POST", "https://api.invalid/v1/messages")
    return cls("x", response=httpx.Response(code, request=req), body=None)


def test_error_mapping() -> None:
    req = httpx.Request("POST", "https://api.invalid/v1/messages")
    assert map_error(_status_error(anthropic.RateLimitError, 429)).code == "rate_limited"
    assert map_error(_status_error(anthropic.InternalServerError, 500)).code == "overloaded"
    assert map_error(_status_error(anthropic.BadRequestError, 400)).code == "provider_error"
    assert map_error(anthropic.APIConnectionError(request=req)).code == "connection"
    assert map_error(anthropic.APITimeoutError(request=req)).code == "timeout"
    msgs = _Messages(exc=_status_error(anthropic.RateLimitError, 429))
    with pytest.raises(LLMError) as e:
        asyncio.run(_run(_provider(msgs)))
    assert e.value.code == "rate_limited" and "sk-" not in str(e.value) + e.value.detail


def test_structured_parses_and_maps_stops() -> None:
    ok = SimpleNamespace(
        content=[SimpleNamespace(type="text", text='{"symbol": "TCS"}')],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=3, output_tokens=2),
    )
    msgs = _Messages(created=ok)
    out, usage = asyncio.run(
        _provider(msgs).structured(system="s", prompt="p", output=Q, effort="low", max_tokens=100)
    )
    assert out.symbol == "TCS" and usage.input_tokens == 3
    fmt = msgs.kwargs["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["additionalProperties"] is False
    for stop, code in (("refusal", "refusal"), ("max_tokens", "max_tokens")):
        bad = SimpleNamespace(
            content=[], stop_reason=stop, usage=SimpleNamespace(input_tokens=1, output_tokens=1)
        )
        with pytest.raises(LLMError) as e:
            asyncio.run(
                _provider(_Messages(created=bad)).structured(
                    system="s", prompt="p", output=Q, effort="low", max_tokens=9
                )
            )
        assert e.value.code == code
    junk = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="not json")],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=1, output_tokens=1),
    )
    with pytest.raises(LLMError) as e:
        asyncio.run(
            _provider(_Messages(created=junk)).structured(
                system="s", prompt="p", output=Q, effort="low", max_tokens=9
            )
        )
    assert e.value.code == "invalid_output"


def test_missing_key_is_not_configured() -> None:
    with pytest.raises(LLMError) as e:
        AnthropicProvider("", "claude-opus-5-5")
    assert e.value.code == "not_configured"
