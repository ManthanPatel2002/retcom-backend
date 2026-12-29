"""OpenRouter adapter for the advisor's tool loop.

``retcom_market.llm`` owns the key, the HTTP client, the model list (``llm.toml``), the shared daily
budget and the call log; research sessions use the same ones. This module only translates between
our neutral history blocks and the chat-completions format:
- one log row per request, written before it is sent, so every request counts against the budget;
- the model that answered first in a turn stays first for the rest of that turn;
- reasoning is used but not returned (``exclude``), so it is never shown, stored or sent back;
- tool input is only parsed here: the caller validates it with the tool's pydantic model.
Errors carry a stable code. Prompts, answers and the key are never logged."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar

from pydantic import BaseModel
from retcom_market.llm.config import Role
from retcom_market.llm.errors import Code, LlmError
from retcom_market.llm.openrouter import Reply, strict_schema
from retcom_market.llm.router import ModelRouter, parse

from retcom.llm.provider import ErrorCode, LLMError
from retcom.llm.types import (
    Effort,
    StopReason,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolSpec,
    TurnResult,
    Usage,
)

M = TypeVar("M", bound=BaseModel)
MAX_TOOL_CALLS = 16  # per answer; more is a broken model
_STOPS: dict[str, StopReason] = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "length": "max_tokens",
    "content_filter": "refusal",
}
_CODES: dict[Code, ErrorCode] = {
    "not_configured": "not_configured",
    "auth": "auth",
    "budget": "budget",
    "no_model": "no_model",
    "rate_limited": "rate_limited",
    "timeout": "timeout",
    "connection": "connection",
    "invalid_output": "invalid_output",
}  # everything else is "provider_error"


def map_error(e: LlmError) -> LLMError:
    status = "" if e.http_status is None else f" status={e.http_status}"
    return LLMError(_CODES.get(e.code, "provider_error"), f"{e.code}{status}")


def _text(blocks: list[dict[str, Any]]) -> str:
    return "\n\n".join(b["text"] for b in blocks if b.get("type") == "text")


def to_messages(system: str, messages: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Our history (role + text / tool_use / tool_result blocks) as chat-completions messages."""
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        content = m["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if m["role"] == "assistant":
            calls = [
                {
                    "id": b["id"],
                    "type": "function",
                    "function": {"name": b["name"], "arguments": json.dumps(b["input"])},
                }
                for b in blocks
                if b["type"] == "tool_use"
            ]
            msg: dict[str, Any] = {"role": "assistant", "content": _text(blocks)}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
            continue
        out += [
            {"role": "tool", "tool_call_id": b["tool_use_id"], "content": b["content"]}
            for b in blocks
            if b["type"] == "tool_result"
        ]
        text = _text(blocks)
        if text:
            out.append({"role": "user", "content": text})
    return out


def _count(v: Any) -> int:
    return v if isinstance(v, int) and v > 0 else 0


def _cost(v: Any) -> Decimal:
    try:
        d = Decimal(str(v)) if v is not None else Decimal(0)
    except InvalidOperation:
        return Decimal(0)
    return d if d.is_finite() and d > 0 else Decimal(0)


@dataclass
class _Answer:
    """One streamed answer, put together from its chunks."""

    text: list[str] = field(default_factory=list)
    calls: dict[int, dict[str, str]] = field(default_factory=dict)
    finish: str | None = None
    model: str = ""
    usage: Usage = field(default_factory=Usage)

    def add(self, chunk: dict[str, Any]) -> str:
        """Take in one chunk; returns its new text."""
        if isinstance(chunk.get("model"), str):
            self.model = chunk["model"][:100]
        if isinstance(u := chunk.get("usage"), dict):
            details = u.get("prompt_tokens_details")
            cached = _count(details.get("cached_tokens")) if isinstance(details, dict) else 0
            self.usage = Usage(
                input_tokens=max(0, _count(u.get("prompt_tokens")) - cached),
                output_tokens=_count(u.get("completion_tokens")),
                cache_read_tokens=cached,
                cost_usd=_cost(u.get("cost")),
            )
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            return ""
        choice = choices[0]
        if choice.get("finish_reason") == "error" or choice.get("error") is not None:
            raise LlmError("provider_error", 200)
        self.finish = choice.get("finish_reason") or self.finish
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return ""
        for part in delta.get("tool_calls") or []:
            self._tool_part(part)
        new = delta.get("content")
        if not isinstance(new, str) or not new:
            return ""
        self.text.append(new)
        return new

    def _tool_part(self, part: Any) -> None:
        if not isinstance(part, dict):
            raise LlmError("invalid_output", 200)
        i = part.get("index", len(self.calls))
        if not isinstance(i, int) or (i not in self.calls and len(self.calls) >= MAX_TOOL_CALLS):
            raise LlmError("invalid_output", 200)
        call = self.calls.setdefault(i, {"id": "", "name": "", "arguments": ""})
        fn = part.get("function") or {}
        call["id"] = call["id"] or str(part.get("id") or "")
        call["name"] = call["name"] or str(fn.get("name") or "")
        call["arguments"] += str(fn.get("arguments") or "")

    def tool_calls(self) -> tuple[ToolCall, ...]:
        out = []
        for i, c in sorted(self.calls.items()):
            try:
                args = json.loads(c["arguments"] or "{}")
            except ValueError:
                raise LlmError("invalid_output", 200) from None
            if not c["name"] or not isinstance(args, dict):
                raise LlmError("invalid_output", 200)
            out.append(ToolCall(id=c["id"] or f"call_{i}", name=c["name"], input=args))
        return tuple(out)

    def stop(self) -> StopReason:
        if self.finish is None:  # the stream ended without saying why: the answer is not complete
            raise LlmError("provider_error", 200)
        if self.finish == "stop" and self.calls:
            return "tool_use"
        return _STOPS.get(self.finish, "other")

    def reply(self) -> Reply | None:
        """Usage for the call log; None when nothing arrived."""
        if not self.model:
            return None
        u = self.usage
        return Reply(
            "", self.model, u.input_tokens + u.cache_read_tokens, u.output_tokens, u.cost_usd
        )


class OpenRouterProvider:
    def __init__(self, router: ModelRouter) -> None:
        if not router.client.configured:
            raise LLMError("not_configured")
        self._router = router
        self._served = ""

    @property
    def model(self) -> str:
        return self._served or self._router.cfg.roles["chat"].models[0]

    async def _stream(
        self, role: Role, body: dict[str, Any], max_tokens: int, answer: _Answer, *, tools: bool
    ) -> AsyncIterator[str]:
        """Send one request and yield its text; ``answer`` holds the rest. Raises ``LlmError``."""
        cfg = self._router.cfg
        prompt = json.dumps(body["messages"], ensure_ascii=False)
        if len(prompt) > cfg.limits.chat_prompt_chars:
            raise LlmError("prompt_too_large")
        # the model list may need a (blocking) catalogue download
        models = await asyncio.to_thread(self._router.usable, role, tools=tools)
        if not models:
            raise LlmError("no_model")
        if self._served in models:
            models = [self._served, *[m for m in models if m != self._served]]
        body = {**body, "models": models, "max_tokens": min(max_tokens, cfg.roles[role].max_tokens)}
        call_id = self._router.reserve(
            None, role, models, hashlib.sha256(prompt.encode()).hexdigest()
        )
        t0 = time.monotonic()
        error: LlmError | None = LlmError("cancelled")  # replaced unless the reader goes away
        try:
            async for chunk in self._router.client.stream(body):
                new = answer.add(chunk)
                if new:
                    yield new
            answer.stop()  # an incomplete or broken answer is an error in the log as well
            answer.tool_calls()
            self._served, error = answer.model, None
        except LlmError as e:
            error = e
            raise
        finally:
            self._router.record(call_id, t0, answer.reply(), error)

    async def stream_turn(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: Sequence[ToolSpec],
        effort: Effort,
        max_tokens: int,
        allow_tools: bool = True,
    ) -> AsyncIterator[StreamEvent]:
        body: dict[str, Any] = {
            "messages": to_messages(system, messages),
            "reasoning": {"effort": effort, "exclude": True},
        }
        if tools:
            body["tools"] = [t.to_api() for t in tools]
            body["tool_choice"] = "auto" if allow_tools else "none"
        answer = _Answer()
        try:
            async for new in self._stream("chat", body, max_tokens, answer, tools=bool(tools)):
                yield TextDelta(new)
            calls, stop = answer.tool_calls(), answer.stop()
        except LlmError as e:
            raise map_error(e) from e
        text = "".join(answer.text)
        content: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
        content += [
            {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls
        ]
        yield TurnResult(
            stop_reason=stop,
            assistant_content=content,
            tool_calls=calls,
            text=text,
            usage=answer.usage,
            served_by=answer.model,
        )

    async def structured(
        self, *, system: str, prompt: str, output: type[M], effort: Effort, max_tokens: int
    ) -> tuple[M, Usage]:
        body = {
            "messages": to_messages(system, [{"role": "user", "content": prompt}]),
            "reasoning": {"effort": effort, "exclude": True},
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": output.__name__,
                    "strict": True,
                    "schema": strict_schema(output),
                },
            },
        }
        answer = _Answer()
        try:
            async for _ in self._stream("chat_intent", body, max_tokens, answer, tools=False):
                pass
            stop = answer.stop()
            if stop in ("refusal", "max_tokens"):
                raise LLMError(stop)
            return parse("".join(answer.text), output), answer.usage
        except LlmError as e:
            raise map_error(e) from e
