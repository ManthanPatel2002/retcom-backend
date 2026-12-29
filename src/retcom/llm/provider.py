"""The provider interface the advisor orchestrator depends on, and its errors."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel

from retcom.llm.types import Effort, StreamEvent, ToolSpec, Usage

ErrorCode = Literal[
    "not_configured",
    "auth",
    "budget",  # today's request limit is used up
    "no_model",  # no configured model is available right now
    "rate_limited",
    "overloaded",
    "connection",
    "timeout",
    "provider_error",
    "refusal",
    "invalid_output",
    "max_tokens",
]

M = TypeVar("M", bound=BaseModel)


class LLMError(Exception):
    """A provider failure with a stable code. ``detail`` is for server logs only, never for users."""

    def __init__(self, code: ErrorCode, detail: str = "") -> None:
        super().__init__(code)
        self.code: ErrorCode = code
        self.detail = detail


class LLMProvider(Protocol):
    @property
    def model(self) -> str: ...

    def stream_turn(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: Sequence[ToolSpec],
        effort: Effort,
        max_tokens: int,
        allow_tools: bool = True,
    ) -> AsyncIterator[StreamEvent]:
        """Yield text deltas, then exactly one ``TurnResult``. Raise ``LLMError`` on failure.
        ``allow_tools=False`` keeps the tools described but asks for a written answer."""
        ...

    async def structured(
        self,
        *,
        system: str,
        prompt: str,
        output: type[M],
        effort: Effort,
        max_tokens: int,
    ) -> tuple[M, Usage]:
        """One JSON answer validated against ``output``. Raise ``LLMError`` on failure."""
        ...
