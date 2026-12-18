"""Admin: system health and the job queue (market-intelligence Phase 5).

``GET /system/health``: host load/memory (the API runs on the same machine as the worker), queue
depth, worker liveness, scanner/backtest/provider/coverage status. ``/system/jobs``: list,
enqueue a whitelisted kind, cancel/pause/resume/retry. The queue is the stock-market
``jobs.queue`` (one authority); payloads are validated by its handler models before queuing."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from retcom_market.advisor import db as adb
from retcom_market.jobs import queue, resources
from retcom_market.jobs.config import default_jobs
from retcom_market.jobs.handlers import validate_payload
from retcom_market.md import db as mdb
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from retcom.auth.deps import CurrentUser
from retcom.config import get_settings
from retcom.db import SessionDep, get_engine
from retcom.trading.bridge import RedisDep

log = logging.getLogger("retcom.system.jobs")
router = APIRouter(prefix="/system", tags=["system"])

WORKER_STALE = timedelta(seconds=60)
ENQUEUE_PER_MINUTE = 6
JobStatus = Literal["queued", "running", "paused", "done", "failed", "cancelled"]
Action = Literal["cancel", "pause", "resume", "retry"]
# what the UI may queue; prune and opp_monitor stay scheduler-only
UiKind = Literal["backtest", "scan_eod", "universe", "coverage_refresh", "provider_health"]


def _admin(user: Any) -> None:
    if getattr(user, "role", "user") != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an admin can see or change jobs.")


def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def job_out(j: adb.Job) -> dict[str, Any]:
    return {
        "id": j.id, "kind": j.kind, "klass": j.klass, "priority": j.priority, "status": j.status,
        "progress": j.progress, "progress_note": j.progress_note, "attempts": j.attempts,
        "max_attempts": j.max_attempts, "payload": j.payload, "result": j.result,
        "error": j.error or None, "requested_by": j.requested_by, "cancel_requested":
        j.cancel_requested, "created_at": _iso(j.created_at), "run_after": _iso(j.run_after),
        "started_at": _iso(j.started_at), "finished_at": _iso(j.finished_at),
    }  # fmt: skip


def _section(db: Session, fn: Any) -> dict[str, Any]:
    """One health section; a missing table (old DB) or DB error reports unavailable."""
    try:
        out: dict[str, Any] = fn(db)
        return {"available": True, **out}
    except SQLAlchemyError as e:
        db.rollback()
        log.info("health section unavailable: %s", type(e).__name__)
        return {"available": False}


def _queue(db: Session) -> dict[str, Any]:
    j = adb.Job
    rows = db.execute(
        select(j.status, j.klass, func.count())
        .where(j.status.in_(queue.ACTIVE))
        .group_by(j.status, j.klass)
    ).all()
    depth: dict[str, dict[str, int]] = {}
    for st, kl, n in rows:
        depth.setdefault(st, {})[kl] = int(n)
    since = datetime.now(UTC) - timedelta(days=1)
    failed = db.scalar(select(func.count()).where(j.status == "failed", j.finished_at >= since))
    return {"depth": depth, "failed_24h": int(failed or 0)}


def _workers(db: Session) -> dict[str, Any]:
    now = datetime.now(UTC)
    rows = db.scalars(select(adb.JobWorker).order_by(adb.JobWorker.heartbeat_at.desc()).limit(10))
    items = [
        {"name": w.name.split(":")[0], "state": w.state, "running": w.running, "note": w.note,
         "heartbeat_at": _iso(w.heartbeat_at), "started_at": _iso(w.started_at),
         "alive": w.state != "stopped" and now - w.heartbeat_at < WORKER_STALE}
        for w in rows
    ]  # fmt: skip
    return {"items": items, "alive": sum(1 for x in items if x["alive"])}


def _scanner(db: Session) -> dict[str, Any]:
    r = db.scalars(select(adb.ScanRun).order_by(adb.ScanRun.id.desc()).limit(1)).first()
    o = adb.Opportunity
    active = db.scalar(select(func.count()).where(o.closed_at.is_(None)))
    return {
        "last_run": None if r is None else {
            "strategy_id": r.strategy_id, "status": r.status, "bar_day": _iso_d(r.bar_day),
            "started_at": _iso(r.started_at), "note": r.note,
        },
        "active_opportunities": int(active or 0),
    }  # fmt: skip


def _iso_d(d: Any) -> str | None:
    return d.isoformat() if d else None


def _backtests(db: Session) -> dict[str, Any]:
    j = adb.Job
    running = db.scalar(select(func.count()).where(j.kind == "backtest", j.status == "running"))
    last = db.scalars(
        select(j).where(j.kind == "backtest", j.finished_at.is_not(None))
        .order_by(j.finished_at.desc()).limit(1)
    ).first()  # fmt: skip
    return {
        "running": int(running or 0),
        "last": None if last is None else {"status": last.status,
                                           "finished_at": _iso(last.finished_at)},
    }  # fmt: skip


def _providers(db: Session) -> dict[str, Any]:
    p = mdb.ProviderStatus
    rows = db.execute(select(p.state, func.count()).group_by(p.state)).all()
    return {"by_state": {s: int(n) for s, n in rows}}


def _coverage(db: Session) -> dict[str, Any]:
    c = mdb.DataCoverage
    rows = db.execute(select(c.status, func.count()).group_by(c.status)).all()
    return {"by_status": {s: int(n) for s, n in rows},
            "refreshed_at": _iso(db.scalar(select(func.max(c.refreshed_at))))}  # fmt: skip


@router.get("/health")
def system_health(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    _admin(user)
    try:
        host: dict[str, Any] = {"available": True, **resources.read().as_dict()}
    except (OSError, ValueError):
        host = {"available": False}
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "trading_mode": get_settings().trading_mode,
        "host": host,
        "queue": _section(db, _queue),
        "workers": _section(db, _workers),
        "scanner": _section(db, _scanner),
        "backtests": _section(db, _backtests),
        "providers": _section(db, _providers),
        "coverage": _section(db, _coverage),
    }


@router.get("/jobs")
def list_jobs(
    user: CurrentUser,
    db: SessionDep,
    status_: Annotated[JobStatus | None, Query(alias="status")] = None,
    kind: Annotated[str | None, Query(pattern=r"^[a-z][a-z0-9_]{1,31}$")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    _admin(user)
    j = adb.Job
    q = select(j)
    if status_ is not None:
        q = q.where(j.status == status_)
    if kind is not None:
        q = q.where(j.kind == kind)
    try:
        rows = db.scalars(q.order_by(j.id.desc()).limit(limit)).all()
    except SQLAlchemyError:
        db.rollback()
        return {"available": False, "items": []}
    return {"available": True, "items": [job_out(r) for r in rows]}


class EnqueueIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: UiKind
    payload: dict[str, Any] = Field(default_factory=dict)


@router.post("/jobs", status_code=status.HTTP_201_CREATED)
async def enqueue_job(body: EnqueueIn, user: CurrentUser, r: RedisDep) -> dict[str, Any]:
    _admin(user)
    now = datetime.now(UTC)
    key = f"jobs:enq:{user.id}:{int(now.timestamp()) // 60}"
    n = await r.incr(key)
    if n == 1:
        await r.expire(key, 120)
    if int(n) > ENQUEUE_PER_MINUTE:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many jobs. Please wait.")
    try:
        validate_payload(body.kind, body.payload)
    except ValidationError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid job settings."
        ) from None
    if body.kind == "backtest":
        from retcom_market.strategies.templates import REGISTRY

        if body.payload.get("strategy_id") not in REGISTRY:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown strategy.")
    jid = queue.enqueue(
        get_engine(), default_jobs(), body.kind, body.payload, now=now,
        requested_by=f"api:{user.id}", dedupe_key=f"ui:{body.kind}:{_payload_key(body.payload)}",
    )  # fmt: skip
    if jid is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The same job is already queued or running.")
    return {"id": jid}


def _payload_key(p: dict[str, Any]) -> str:
    import hashlib
    import json

    return hashlib.sha256(json.dumps(p, sort_keys=True, default=str).encode()).hexdigest()[:24]


@router.post("/jobs/{job_id}/{action}")
def job_action(
    job_id: Annotated[int, Path(ge=1)], action: Action, user: CurrentUser
) -> dict[str, Any]:
    _admin(user)
    eng, now = get_engine(), datetime.now(UTC)
    try:
        if action == "cancel":
            st = queue.cancel(eng, job_id, now)
        elif action == "pause":
            st = queue.pause(eng, job_id)
        elif action == "resume":
            st = queue.resume(eng, job_id, now)
        else:
            st = queue.retry(eng, job_id, now)
    except queue.JobError as e:
        code = status.HTTP_404_NOT_FOUND if str(e) == "no such job" else status.HTTP_409_CONFLICT
        raise HTTPException(code, str(e)) from None
    return {"id": job_id, "status": st}
