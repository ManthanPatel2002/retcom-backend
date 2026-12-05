"""Re-scan (PLAN D5): run the deterministic scanner (`python -m retcom_market.advisor scan`) as a
background subprocess. No LLM, no orders. At most one scan per 5 minutes for the whole app (Redis
lock). The result summary goes to Redis and is pushed to the user's ``jobs`` channel."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, Literal

from redis import asyncio as aioredis

from retcom.system import events as E

log = logging.getLogger(__name__)
LOCK_KEY = "advisor:scan:lock"
LAST_KEY = "advisor:scan:last"
COOLDOWN_S = 300
TIMEOUT_S = 600
ScanStyle = Literal["swing", "long_term"]
_tasks: set[asyncio.Task[None]] = set()  # keep references so tasks are not garbage-collected


def summarize(raw: bytes, style: str, at: datetime) -> dict[str, Any]:
    """Short, UI-safe summary of the scanner's JSON output (candidates kept with their levels)."""
    try:
        doc = json.loads(raw)
    except ValueError:
        return {"status": "failed", "style": style, "at": at.isoformat(), "reason": "bad output"}
    if not isinstance(doc, dict):
        return {"status": "failed", "style": style, "at": at.isoformat(), "reason": "bad output"}
    raw_c = doc.get("candidates")
    cands: list[Any] = raw_c if isinstance(raw_c, list) else []
    top = []
    for c in cands[:15]:
        if isinstance(c, dict):
            top.append(
                {k: c.get(k) for k in ("symbol", "side", "setup", "entry", "stop_loss", "targets")}
            )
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


async def _run(r: aioredis.Redis, uid: int, style: ScanStyle, started: datetime) -> None:
    result: dict[str, Any]
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "retcom_market.advisor",
            "scan",
            "--style",
            style,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), TIMEOUT_S)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            out = b""
            result = {"status": "failed", "style": style, "reason": "timed out"}
        else:
            if proc.returncode == 0:
                result = summarize(out, style, started)
            else:
                result = {"status": "failed", "style": style, "reason": "scanner error"}
    except OSError as e:
        log.warning("scan could not start: %s", type(e).__name__)
        result = {"status": "failed", "style": style, "reason": "could not start"}
    result.setdefault("at", started.isoformat())
    result["finished"] = datetime.now(UTC).isoformat()
    await r.set(LAST_KEY, json.dumps(result), ex=7 * 86400)
    await E.publish(r, E.jobs_channel(uid), {"type": "scan", **result})


async def start(r: aioredis.Redis, uid: int, style: ScanStyle) -> dict[str, Any]:
    """Start a scan unless one ran in the last 5 minutes. Returns the state for the UI."""
    now = datetime.now(UTC)
    got = await r.set(LOCK_KEY, now.isoformat(), nx=True, ex=COOLDOWN_S)
    if not got:
        ttl = await r.ttl(LOCK_KEY)
        return {"started": False, "retry_after_s": max(int(ttl), 1)}
    t = asyncio.create_task(_run(r, uid, style, now))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return {"started": True, "style": style, "at": now.isoformat()}


async def last(r: aioredis.Redis) -> dict[str, Any]:
    raw = await r.get(LAST_KEY)
    ttl = await r.ttl(LOCK_KEY)
    out: dict[str, Any] = {"last": json.loads(raw) if raw else None}
    out["retry_after_s"] = max(int(ttl), 0) if ttl and ttl > 0 else 0
    return out
