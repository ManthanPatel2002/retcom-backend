"""Runs plan steps in parallel (bounded) and streams a status event per step.

Each step gets its own read-only DB session: one SQLAlchemy session must not be shared by
concurrent tasks. A step's failure never stops the others; statuses come from the real result,
so a failed or timed-out specialist is never shown as done."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace

from sqlalchemy.orm import Session

from retcom.advisor_chat import events as ev
from retcom.advisor_chat.planner import Step
from retcom.advisor_chat.tools import ToolContext, ToolResult, execute


@dataclass(frozen=True)
class TraceRow:
    step_id: str
    tool: str
    status: str
    error_code: str | None
    duration_ms: int


def specialist_status(r: ToolResult) -> str:
    if not r.ok:
        return "timeout" if r.error_code == "timeout" else "failed"
    st = r.data.get("status") if isinstance(r.data, dict) else None
    return st if st in ("ok", "partial", "insufficient_data", "not_applicable") else "ok"


def _running(s: Step) -> ev.AgentStatus | ev.ToolStatus:
    if s.agent:
        return ev.AgentStatus(step_id=s.id, agent=s.agent, status="running")
    return ev.ToolStatus(step_id=s.id, tool=s.tool, status="running")


def _finished(s: Step, r: ToolResult, ms: int) -> ev.AgentStatus | ev.ToolStatus:
    if s.agent:
        return ev.AgentStatus(
            step_id=s.id,
            agent=s.agent,
            status=specialist_status(r),
            duration_ms=ms,
        )
    return ev.ToolStatus(
        step_id=s.id,
        tool=s.tool,
        status="ok" if r.ok else "failed",
        error_code=r.error_code,
        duration_ms=ms,
    )


async def _one(s: Step, ctx: ToolContext, sem: asyncio.Semaphore) -> tuple[Step, ToolResult, int]:
    async with sem:
        t0 = time.monotonic()
        with Session(ctx.db.get_bind()) as db:
            r = await execute(s.tool, s.args, replace(ctx, db=db))
        return s, r, int((time.monotonic() - t0) * 1000)


async def run(
    steps: Sequence[Step],
    ctx: ToolContext,
    results: dict[str, ToolResult],
    trace: list[TraceRow],
    max_parallel: int,
) -> AsyncIterator[ev.AgentStatus | ev.ToolStatus]:
    """Run ``steps``; fill ``results`` (step id -> result) and ``trace``; yield status events."""
    if not steps:
        return
    for s in steps:
        yield _running(s)
    sem = asyncio.Semaphore(max_parallel)
    tasks = [asyncio.create_task(_one(s, ctx, sem)) for s in steps]
    try:
        for fut in asyncio.as_completed(tasks):
            s, r, ms = await fut
            results[s.id] = r
            fin = _finished(s, r, ms)
            trace.append(TraceRow(s.id, s.tool, fin.status, r.error_code, ms))
            yield fin
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
