"""Tool registry for the advisor chat.

Every tool is read-only, typed and bounded:
- input: a pydantic model with ``extra="forbid"``; the JSON schema sent to the model is strict
  (``retcom.llm.schema``), and the input is validated again here before anything runs;
- identity: ``user_id`` and role come from the server-side ``ToolContext``, never from tool input;
- output: one ``ToolResult`` (data + snapshot id + sources + as_of + stale/missing flags);
- failures: a safe error code, never a stack trace or an internal message.
No tool places orders, calls a broker, runs SQL text, executes code or changes a strategy."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.orm import Session

from retcom.llm.types import ToolSpec

log = logging.getLogger(__name__)
ErrorCode = Literal[
    "unknown_tool",
    "forbidden",
    "invalid_input",
    "not_found",
    "ambiguous",
    "no_data",
    "unavailable",
    "rate_limited",
    "timeout",
    "internal_error",
]


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    ok: bool
    data: dict[str, Any] = {}
    snapshot_id: str | None = None
    as_of: datetime | None = None
    sources: list[str] = []
    stale: bool = False
    missing: list[str] = []
    error_code: ErrorCode | None = None
    message: str = ""  # safe, user-facing (never internal details)


class ToolError(Exception):
    def __init__(self, code: ErrorCode, message: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.message = message


@dataclass
class ToolContext:
    """Server-side context. Tools read identity and connections from here, never from input."""

    db: Session
    user_id: int
    role: Literal["user", "admin"]
    now: datetime
    redis: Any = None
    knowledge: Any = None  # retcom_market.rag.service.KnowledgeSearch (lazy, optional)
    md_data_dir: Path | None = None
    extras: dict[str, Any] = field(default_factory=dict)


Handler = Callable[[Any, ToolContext], Awaitable[ToolResult]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_model: type[ToolInput]
    handler: Handler
    admin_only: bool = False
    timeout_s: float = 15.0

    def spec(self) -> ToolSpec:
        return ToolSpec(name=self.name, description=self.description, input_model=self.input_model)


REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> Tool:
    if tool.name in REGISTRY:
        raise ValueError(f"duplicate tool {tool.name}")
    REGISTRY[tool.name] = tool
    return tool


def specs(role: str, allowed: frozenset[str] | None = None) -> list[ToolSpec]:
    """Tool specs for a role, in a fixed order (stable prompt cache)."""
    return [
        t.spec()
        for name, t in sorted(REGISTRY.items())
        if (role == "admin" or not t.admin_only) and (allowed is None or name in allowed)
    ]


def fail(tool: str, code: ErrorCode, message: str = "") -> ToolResult:
    return ToolResult(tool=tool, ok=False, error_code=code, message=message)


async def execute(name: str, raw: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
    """Validate, authorise and run one tool. Never raises."""
    tool = REGISTRY.get(name)
    if tool is None:
        return fail(name[:60], "unknown_tool", "This tool does not exist.")
    if tool.admin_only and ctx.role != "admin":
        return fail(name, "forbidden", "This action needs an admin account.")
    try:
        args = tool.input_model.model_validate(dict(raw))
    except ValidationError as e:
        fields = sorted({".".join(str(p) for p in err["loc"]) for err in e.errors()})[:8]
        return fail(name, "invalid_input", "Invalid input: " + ", ".join(fields))
    try:
        return await asyncio.wait_for(tool.handler(args, ctx), tool.timeout_s)
    except ToolError as e:
        return fail(name, e.code, e.message)
    except TimeoutError:
        log.warning("advisor tool %s timed out", name)
        return fail(name, "timeout", "The data source took too long.")
    except Exception as e:  # noqa: BLE001 - any bug becomes a safe code; the type goes to the log
        log.warning("advisor tool %s failed: %s", name, type(e).__name__)
        return fail(name, "internal_error", "The tool failed.")
