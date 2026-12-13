"""Claude Messages API adapter (anthropic SDK), used by the advisor's manual tool loop.

Rules from the current API (see docs/advisor-chat/ARCHITECTURE.md §LLM):
- adaptive thinking, with effort set explicitly; ``tool_choice`` stays ``auto`` (forced choice is a 400 on Opus 5.5);
- strict tools with eager input streaming, so the input is NOT validated by the server: the caller validates
  every call with the tool's pydantic model and never runs a tool from a ``max_tokens`` or ``refusal`` turn;
- the whole ``response.content`` goes back into the history unchanged (thinking and fallback blocks);
- server-side fallback on refusals (beta), the same setting Ask uses;
- automatic prompt caching (top-level ``cache_control``); the system prompt and tool list must stay byte-stable.
The API key is read from settings only and is never logged."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any, TypeVar

import anthropic
from pydantic import BaseModel, ValidationError

from retcom.llm.provider import LLMError, capabilities_of
from retcom.llm.schema import strict_schema
from retcom.llm.types import (
    Capabilities,
    Effort,
    StopReason,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolSpec,
    TurnResult,
    Usage,
)

log = logging.getLogger(__name__)
FALLBACK_BETA = "server-side-fallback-2026-07-01"
_STOPS: dict[str, StopReason] = {
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "refusal": "refusal",
    "pause_turn": "pause_turn",
}
M = TypeVar("M", bound=BaseModel)


def _usage(u: Any) -> Usage:
    return Usage(
        input_tokens=int(getattr(u, "input_tokens", 0) or 0),
        output_tokens=int(getattr(u, "output_tokens", 0) or 0),
        cache_read_tokens=int(getattr(u, "cache_read_input_tokens", 0) or 0),
        cache_write_tokens=int(getattr(u, "cache_creation_input_tokens", 0) or 0),
    )


def map_error(e: Exception) -> LLMError:
    """SDK exception -> stable code. Most specific first; the payload stays out of the message."""
    name = type(e).__name__
    if isinstance(e, anthropic.RateLimitError):
        return LLMError("rate_limited", name)
    if isinstance(e, anthropic.APITimeoutError):
        return LLMError("timeout", name)
    if isinstance(e, anthropic.APIConnectionError):
        return LLMError("connection", name)
    if isinstance(e, anthropic.InternalServerError):
        return LLMError("overloaded", name)
    if isinstance(e, anthropic.APIStatusError):
        return LLMError("provider_error", f"{name} status={e.status_code}")
    return LLMError("provider_error", name)


class AnthropicProvider:
    def __init__(self, api_key: str, model: str, timeout_s: float = 90.0) -> None:
        if not api_key:
            raise LLMError("not_configured")
        self._model = model
        self._caps = capabilities_of(model)
        self._client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout_s, max_retries=2)

    @property
    def model(self) -> str:
        return self._model

    @property
    def capabilities(self) -> Capabilities:
        return self._caps

    def _common(self, effort: Effort) -> dict[str, Any]:
        kw: dict[str, Any] = {"model": self._model}
        if self._caps.adaptive_thinking:
            kw["thinking"] = {"type": "adaptive"}
        if self._caps.server_fallback:
            kw["betas"] = [FALLBACK_BETA]
            kw["fallbacks"] = "default"
        kw["output_config"] = {"effort": effort}
        return kw

    async def stream_turn(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: Sequence[ToolSpec],
        effort: Effort,
        max_tokens: int,
    ) -> AsyncIterator[StreamEvent]:
        kw = self._common(effort)
        api_tools = [t.to_api() for t in tools]
        if not self._caps.strict_tools:
            for t in api_tools:
                t.pop("strict", None)
        try:
            async with self._client.beta.messages.stream(
                max_tokens=max_tokens,
                system=system,
                messages=messages,  # type: ignore[arg-type]  # API-format dicts
                tools=api_tools,  # type: ignore[arg-type]
                tool_choice={"type": "auto"},
                cache_control={"type": "ephemeral"},
                **kw,
            ) as stream:
                async for event in stream:
                    if event.type == "text":
                        yield TextDelta(event.text)
                final = await stream.get_final_message()
        except ValueError as e:  # tool-input JSON the SDK could not parse at all
            raise LLMError("invalid_output", type(e).__name__) from e
        except anthropic.AnthropicError as e:
            raise map_error(e) from e
        calls: list[ToolCall] = []
        texts: list[str] = []
        for block in final.content:
            if block.type == "tool_use":
                inp = block.input if isinstance(block.input, dict) else {}
                calls.append(ToolCall(id=block.id, name=block.name, input=dict(inp)))
            elif block.type == "text":
                texts.append(block.text)
        yield TurnResult(
            stop_reason=_STOPS.get(str(final.stop_reason), "other"),
            assistant_content=list(final.content),
            tool_calls=tuple(calls),
            text="".join(texts),
            usage=_usage(final.usage),
            served_by=str(final.model),
        )

    async def structured(
        self,
        *,
        system: str,
        prompt: str,
        output: type[M],
        effort: Effort,
        max_tokens: int,
    ) -> tuple[M, Usage]:
        kw = self._common(effort)
        kw["output_config"] = {
            "effort": effort,
            "format": {"type": "json_schema", "schema": strict_schema(output)},
        }
        try:
            msg = await self._client.beta.messages.create(
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                **kw,
            )
        except anthropic.AnthropicError as e:
            raise map_error(e) from e
        usage = _usage(msg.usage)
        if msg.stop_reason == "refusal":
            raise LLMError("refusal")
        if msg.stop_reason == "max_tokens":
            raise LLMError("max_tokens")
        text = next((b.text for b in msg.content if b.type == "text"), "")
        try:
            return output.model_validate(json.loads(text)), usage
        except (ValueError, ValidationError) as e:
            raise LLMError("invalid_output", type(e).__name__) from e
