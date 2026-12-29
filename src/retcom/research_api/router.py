"""/api/v1/research/sessions: start, watch, cancel and retry a manual research session.

Reads are for any signed-in user (research is shared, like recommendations). Start, cancel and
retry are admin-only, CSRF-checked (CurrentUser), rate-limited and audited. Starting only writes
rows: the stock-market worker does the research. PAPER ONLY: nothing here places an order,
changes a strategy status or holds a model key."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict
from retcom_market.jobs.config import default_jobs
from retcom_market.research import phase, session, view
from sqlalchemy.exc import ProgrammingError

from retcom.auth.deps import CurrentUser
from retcom.auth.service import audit
from retcom.db import SessionDep, get_engine
from retcom.trading.bridge import RedisDep

router = APIRouter(prefix="/research/sessions", tags=["research"])
WRITES_PER_MINUTE = 6
SessionId = Annotated[uuid.UUID, Path()]


class StartIn(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    idempotency_key: uuid.UUID  # one per click; a repeated request returns the same session


async def _write(user: Any, r: Any) -> None:
    if getattr(user, "role", "user") != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an admin can run research.")
    key = f"research:w:{user.id}:{int(datetime.now(UTC).timestamp()) // 60}"
    n = await r.incr(key)
    if n == 1:
        await r.expire(key, 120)
    if int(n) > WRITES_PER_MINUTE:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests. Please wait.")


def _run[T](fn: Callable[[], T]) -> T:
    try:
        return fn()
    except LookupError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such research session.") from None
    except session.ResearchError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    except ProgrammingError:  # migration 0014 has not run on this database
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Research needs a database update first."
        ) from None


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def start(body: StartIn, user: CurrentUser, db: SessionDep, r: RedisDep) -> dict[str, Any]:
    await _write(user, r)
    now, eng = datetime.now(UTC), get_engine()
    sid, created = _run(
        lambda: session.create(
            eng, default_jobs(), user_id=user.id, key=str(body.idempotency_key), now=now
        )
    )
    if created:
        audit(db, user.id, "research_start", {"session_id": sid})
        db.commit()
    return {"id": sid, "created": created, "worker_alive": view.worker_alive(eng, now)}


@router.get("/current")
def current(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    """The running session or the last one, plus what the Start button needs to know."""
    now = datetime.now(UTC)
    m = phase.current(now)
    return {
        "session": _run(lambda: view.latest(db, now)),
        "worker_alive": view.worker_alive(get_engine(), now),
        "market": {
            "phase": m.phase,
            "label": phase.LABEL[m.phase],
            "session_day": m.session_day.isoformat(),
            "calendar_note": m.calendar_note,
            "watchlist_reason": m.publish_block() or "",
        },
    }


@router.get("")
def history(
    user: CurrentUser, db: SessionDep, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> dict[str, Any]:
    return {"items": _run(lambda: view.history(db, datetime.now(UTC), limit))}


@router.get("/{session_id}")
def detail(session_id: SessionId, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return _run(lambda: view.session(db, str(session_id), datetime.now(UTC)))


@router.get("/{session_id}/events")
def events(
    session_id: SessionId,
    user: CurrentUser,
    db: SessionDep,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict[str, Any]:
    return {"items": _run(lambda: view.events(db, str(session_id), after, limit))}


@router.post("/{session_id}/cancel")
async def cancel(
    session_id: SessionId, user: CurrentUser, db: SessionDep, r: RedisDep
) -> dict[str, Any]:
    await _write(user, r)
    sid = str(session_id)
    st = _run(lambda: session.cancel(get_engine(), default_jobs(), sid, datetime.now(UTC)))
    audit(db, user.id, "research_cancel", {"session_id": sid})
    db.commit()
    return {"id": sid, "status": st}


@router.post("/{session_id}/retry", status_code=status.HTTP_202_ACCEPTED)
async def retry(
    session_id: SessionId, user: CurrentUser, db: SessionDep, r: RedisDep
) -> dict[str, Any]:
    await _write(user, r)
    sid, now, eng = str(session_id), datetime.now(UTC), get_engine()
    _run(lambda: session.retry(eng, default_jobs(), sid, now))
    audit(db, user.id, "research_retry", {"session_id": sid})
    db.commit()
    return {"id": sid, "status": "running", "worker_alive": view.worker_alive(eng, now)}
