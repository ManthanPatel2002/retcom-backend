"""advisor-event.v1: the events one chat turn streams to the client (SSE ``event:`` = ``type``).

Order: meta, plan, (agent_status | tool_status)*, delta*, validation, cards, citations, done.
``error`` may replace everything after ``meta``. ``done.final_text`` is authoritative: the client
replaces the streamed deltas with it (the server may redact or rewrite after checks).
Money and prices are decimal strings. Nothing here carries tool payloads beyond what the UI shows."""

from __future__ import annotations

from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

SCHEMA: Final = "advisor-event.v1"
Verdict = Literal[
    "ok",
    "conditional",
    "no_suitable_setup",
    "conflicting_evidence",
    "insufficient_data",
    "rejected",
    "not_applicable",
]


class _Ev(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Meta(_Ev):
    type: Literal["meta"] = "meta"
    schema_version: Literal["advisor-event.v1"] = SCHEMA
    request_id: str
    conversation_id: str
    intent: str
    symbols: list[str] = []
    horizon: str | None = None


class PlanStep(_Ev):
    id: str
    label: str
    kind: Literal["specialist", "tool", "knowledge", "workflow"]


class Plan(_Ev):
    type: Literal["plan"] = "plan"
    steps: list[PlanStep]


class AgentStatus(_Ev):
    type: Literal["agent_status"] = "agent_status"
    step_id: str
    agent: str
    status: Literal[
        "running",
        "ok",
        "partial",
        "insufficient_data",
        "failed",
        "timeout",
        "cancelled",
        "not_applicable",
    ]
    duration_ms: int | None = None


class ToolStatus(_Ev):
    type: Literal["tool_status"] = "tool_status"
    step_id: str
    tool: str
    status: Literal["running", "ok", "failed"]
    error_code: str | None = None
    duration_ms: int | None = None


class Delta(_Ev):
    type: Literal["delta"] = "delta"
    text: str


class ValidationEv(_Ev):
    type: Literal["validation"] = "validation"
    verdict: Verdict
    reasons: list[str] = []
    contradictions: list[str] = []


class Card(_Ev):
    kind: Literal[
        "trade_plan",
        "metrics",
        "screen",
        "options",
        "portfolio",
        "strategy",
        "recommendations",
        "notice",
    ]
    title: str
    data: dict[str, Any]


class Cards(_Ev):
    type: Literal["cards"] = "cards"
    cards: list[Card]


class Citation(_Ev):
    id: str  # E1, E2, ...
    kind: str
    label: str
    ref: str
    as_of: str | None = None
    stale: bool = False
    url: str | None = None


class Citations(_Ev):
    type: Literal["citations"] = "citations"
    items: list[Citation]


class Done(_Ev):
    type: Literal["done"] = "done"
    final_text: str
    message_id: str | None = None
    analysis_id: str | None = None
    notices: list[str] = []
    usage: dict[str, Any] = {}
    degraded: bool = False


class ErrorEv(_Ev):
    type: Literal["error"] = "error"
    code: str
    message: str


Event = Annotated[
    Meta
    | Plan
    | AgentStatus
    | ToolStatus
    | Delta
    | ValidationEv
    | Cards
    | Citations
    | Done
    | ErrorEv,
    Field(discriminator="type"),
]
