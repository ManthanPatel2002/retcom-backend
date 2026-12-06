"""Background CLI jobs for the UI (Re-scan, Lab backtest): run a fixed ``retcom_market.advisor``
command as a subprocess (argument list, no shell, no user text in argv), at most once per cooldown
app-wide (Redis lock), store a UI-safe summary in Redis and push it to the user's ``jobs`` channel."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from redis import asyncio as aioredis

from retcom.system import events as E

log = logging.getLogger(__name__)
_tasks: set[asyncio.Task[None]] = set()  # keep references so tasks are not garbage-collected
Summarize = Callable[[bytes, datetime], dict[str, Any]]


@dataclass(frozen=True)
class JobSpec:
    kind: str  # "scan" | "backtest"
    cooldown_s: int
    timeout_s: int

    @property
    def lock_key(self) -> str:
        return f"advisor:{self.kind}:lock"

    @property
    def last_key(self) -> str:
        return f"advisor:{self.kind}:last"


def parse_json_doc(raw: bytes) -> dict[str, Any] | None:
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


async def _run(
    r: aioredis.Redis,
    spec: JobSpec,
    uid: int,
    argv: list[str],
    summarize: Summarize,
    started: datetime,
    label: dict[str, Any],
) -> None:
    result: dict[str, Any]
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "retcom_market.advisor",
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), spec.timeout_s)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
            result = {"status": "failed", "reason": "timed out"}
        else:
            if proc.returncode == 0:
                result = summarize(out, started)
            else:
                result = {"status": "failed", "reason": "command error"}
    except OSError as e:
        log.warning("%s could not start: %s", spec.kind, type(e).__name__)
        result = {"status": "failed", "reason": "could not start"}
    result = {**label, **result}
    result.setdefault("at", started.isoformat())
    result["finished"] = datetime.now(UTC).isoformat()
    await r.set(spec.last_key, json.dumps(result, default=str), ex=7 * 86400)
    await E.publish(r, E.jobs_channel(uid), {"type": spec.kind, **result})


async def start(
    r: aioredis.Redis,
    spec: JobSpec,
    uid: int,
    argv: list[str],
    summarize: Summarize,
    label: dict[str, Any],
) -> dict[str, Any]:
    """Start the job unless it ran within the cooldown. Returns the state for the UI."""
    now = datetime.now(UTC)
    got = await r.set(spec.lock_key, now.isoformat(), nx=True, ex=spec.cooldown_s)
    if not got:
        ttl = await r.ttl(spec.lock_key)
        return {"started": False, "retry_after_s": max(int(ttl), 1)}
    t = asyncio.create_task(_run(r, spec, uid, argv, summarize, now, label))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return {"started": True, "at": now.isoformat(), **label}


async def last(r: aioredis.Redis, spec: JobSpec) -> dict[str, Any]:
    raw = await r.get(spec.last_key)
    ttl = await r.ttl(spec.lock_key)
    return {
        "last": json.loads(raw) if raw else None,
        "retry_after_s": max(int(ttl), 0) if ttl and ttl > 0 else 0,
    }


async def run_once(argv: list[str], timeout_s: float = 60) -> tuple[int, dict[str, Any] | None]:
    """Run a short advisor command and wait for it (fixed argv, no shell, no user text).
    Returns (exit code, parsed JSON stdout or None); -1 when it could not run or timed out."""
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "retcom_market.advisor",
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as e:
        log.warning("advisor command could not start: %s", type(e).__name__)
        return -1, None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return -1, None
    return int(proc.returncode or 0), parse_json_doc(out)
