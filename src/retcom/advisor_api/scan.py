"""Re-scan (PLAN D5): run the deterministic scanner (`advisor scan --style ...`) as a background job.
No LLM, no orders. At most one scan per 5 minutes app-wide."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from redis import asyncio as aioredis

from retcom.advisor_api import jobs

SPEC = jobs.JobSpec(kind="scan", cooldown_s=300, timeout_s=600)
ScanStyle = Literal["swing", "long_term"]


def summarize(raw: bytes, style: str, at: datetime) -> dict[str, Any]:
    """Short, UI-safe summary of the scanner's JSON output (candidates kept with their levels)."""
    doc = jobs.parse_json_doc(raw)
    if doc is None:
        return {"status": "failed", "style": style, "at": at.isoformat(), "reason": "bad output"}
    raw_c = doc.get("candidates")
    cands: list[Any] = raw_c if isinstance(raw_c, list) else []
    top = [
        {k: c.get(k) for k in ("symbol", "side", "setup", "entry", "stop_loss", "targets")}
        for c in cands[:15]
        if isinstance(c, dict)
    ]
    return {
        "status": "done",
        "style": style,
        "at": at.isoformat(),
        "as_of": doc.get("as_of"),
        "universe_size": doc.get("universe_size"),
        "n_candidates": len(cands),
        "candidates": top,
        "rejected_counts": doc.get("rejected_counts") or {},
        "disabled": doc.get("disabled"),
    }


async def start(r: aioredis.Redis, uid: int, style: ScanStyle) -> dict[str, Any]:
    return await jobs.start(
        r,
        SPEC,
        uid,
        ["scan", "--style", style],
        lambda raw, at: summarize(raw, style, at),
        {"style": style},
    )


async def last(r: aioredis.Redis) -> dict[str, Any]:
    return await jobs.last(r, SPEC)
