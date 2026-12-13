"""The provider interface the advisor orchestrator depends on, its errors, and the capabilities of each model."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Any, Literal, Protocol, TypeVar

from pydantic import BaseModel

from retcom.llm.types import Capabilities, Effort, StreamEvent, ToolSpec, Usage

ErrorCode = Literal[
    "not_configured",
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

    @property
    def capabilities(self) -> Capabilities: ...

    def stream_turn(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: Sequence[ToolSpec],
        effort: Effort,
        max_tokens: int,
    ) -> AsyncIterator[StreamEvent]:
        """Yield text deltas, then exactly one ``TurnResult``. Raise ``LLMError`` on failure."""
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


# Static capability table. Unknown models get the conservative row (no strict tools, no fallback).
_KNOWN: dict[str, Capabilities] = {
    prefix: Capabilities(
        tool_calling=True,
        strict_tools=True,
        structured_output=True,
        streaming=True,
        adaptive_thinking=True,
        server_fallback=fallback,
        max_context_tokens=1_000_000,
    )
    for prefix, fallback in (
        ("claude-opus-5-5", True),
        ("claude-opus-5", True),
        ("claude-sonnet-5-5", True),
        ("claude-fable-5", True),
        ("claude-sonnet-5", False),
        ("claude-haiku-5-5", False),
    )
}
_CONSERVATIVE = Capabilities(
    tool_calling=True,
    strict_tools=False,
    structured_output=False,
    streaming=True,
    adaptive_thinking=False,
    server_fallback=False,
    max_context_tokens=200_000,
)


def capabilities_of(model: str) -> Capabilities:
    """Longest matching prefix wins, so ``claude-sonnet-5-5`` is not read as ``claude-sonnet-5``."""
    best = max((p for p in _KNOWN if model == p or model.startswith(p + "-")), key=len, default="")
    return _KNOWN[best] if best else _CONSERVATIVE
