"""Scripted provider for tests and offline evaluation. It never calls a network service.

A script is a list of turns. Each turn streams its text in small pieces and then requests its tool calls (or ends).
``structured`` answers come from a separate queue. Every request is recorded so tests can check what the model saw."""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from retcom.llm.provider import LLMError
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


@dataclass(frozen=True)
class FakeTurn:
    text: str = ""
    tool_calls: tuple[tuple[str, dict[str, Any]], ...] = ()
    stop_reason: StopReason | None = None  # default: tool_use when there are calls, else end_turn
    error: LLMError | None = None
    usage: Usage = field(
        default_factory=lambda: Usage(
            input_tokens=100, output_tokens=20, cost_usd=Decimal("0.0001")
        )
    )


@dataclass
class Recorded:
    system: str
    messages: list[dict[str, Any]]
    tools: list[str]
    effort: str
    allow_tools: bool = True


# A turn may be a callable that builds the turn from the request (for data-dependent answers).
Script = list[FakeTurn | Callable[[Recorded], FakeTurn]]


class FakeProvider:
    def __init__(
        self,
        turns: Script | None = None,
        structured: list[BaseModel | dict[str, Any] | LLMError] | None = None,
        model: str = "fake-model",
    ) -> None:
        self._turns = list(turns or [])
        self._structured = list(structured or [])
        self._model = model
        self.requests: list[Recorded] = []
        self.structured_prompts: list[str] = []
        self._n = 0

    @property
    def model(self) -> str:
        return self._model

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
        rec = Recorded(
            system, copy.deepcopy(messages), [t.name for t in tools], effort, allow_tools
        )
        self.requests.append(rec)
        if not self._turns:
            raise LLMError("provider_error", "fake script exhausted")
        step = self._turns.pop(0)
        turn = step(rec) if callable(step) else step
        if turn.error is not None:
            raise turn.error
        for i in range(0, len(turn.text), 40):
            yield TextDelta(turn.text[i : i + 40])
        calls = []
        content: list[Any] = []
        if turn.text:
            content.append({"type": "text", "text": turn.text})
        for name, inp in turn.tool_calls:
            self._n += 1
            cid = f"toolu_fake_{self._n:04d}"
            calls.append(ToolCall(id=cid, name=name, input=inp))
            content.append({"type": "tool_use", "id": cid, "name": name, "input": inp})
        stop: StopReason = turn.stop_reason or ("tool_use" if calls else "end_turn")
        yield TurnResult(
            stop_reason=stop,
            assistant_content=content,
            tool_calls=tuple(calls),
            text=turn.text,
            usage=turn.usage,
            served_by=self._model,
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
        self.structured_prompts.append(prompt)
        if not self._structured:
            raise LLMError("provider_error", "fake structured queue empty")
        item = self._structured.pop(0)
        if isinstance(item, LLMError):
            raise item
        data = item.model_dump() if isinstance(item, BaseModel) else item
        try:
            parsed = output.model_validate(data)
        except ValidationError as e:  # same mapping as the real provider
            raise LLMError("invalid_output", type(e).__name__) from e
        return parsed, Usage(input_tokens=50, output_tokens=10)
