"""Provider-neutral types for the advisor's LLM calls.

The message history is a list of roles with content blocks (text, tool_use, tool_result); the provider adapter
translates it. Money here is the USD cost of API usage as the provider reports it, in Decimal."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel
from retcom_market.llm.openrouter import strict_schema

Effort = Literal["low", "medium", "high"]
StopReason = Literal["end_turn", "tool_use", "max_tokens", "refusal", "other"]


@dataclass(frozen=True)
class ToolSpec:
    """One tool the model may call. ``input_model`` validates every call on our side as well."""

    name: str
    description: str
    input_model: type[BaseModel]

    def to_api(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "strict": True,
                "parameters": strict_schema(self.input_model),
            },
        }


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: Decimal = Decimal(0)

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cost_usd += other.cost_usd


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class TurnResult:
    """The end of one model call. ``assistant_content`` goes back into the history unchanged."""

    stop_reason: StopReason
    assistant_content: list[Any]
    tool_calls: tuple[ToolCall, ...]
    text: str
    usage: Usage
    served_by: str


StreamEvent = TextDelta | TurnResult


@dataclass(frozen=True)
class ToolOutcome:
    """Our answer to one tool call: JSON text for the model, ``is_error`` for failures."""

    call_id: str
    content: str
    is_error: bool = False


@dataclass
class Transcript:
    """Messages of one chat turn's loop, as neutral content blocks; append-only."""

    messages: list[dict[str, Any]] = field(default_factory=list)

    def user_text(self, text: str) -> None:
        self.messages.append({"role": "user", "content": [{"type": "text", "text": text}]})

    def assistant(self, content: list[Any]) -> None:
        self.messages.append({"role": "assistant", "content": content})

    def tool_results(self, outcomes: list[ToolOutcome]) -> None:
        """All results of one assistant turn go back in ONE user message (keeps parallel tool use)."""
        self.messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": o.call_id,
                        "content": o.content,
                        **({"is_error": True} if o.is_error else {}),
                    }
                    for o in outcomes
                ],
            }
        )
