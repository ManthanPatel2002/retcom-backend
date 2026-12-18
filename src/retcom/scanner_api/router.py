"""/api/v1/scanner: opportunities found by the market-wide scan, their state trail, recent scan
runs and the universe snapshot (market-intelligence Phase 3). Read-only: the scanner never
submits or trades; a rec reaches the paper desk only through the existing pipeline."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query
from retcom_market.advisor import db as adb
from retcom_market.md import db as mdb
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep

router = APIRouter(prefix="/scanner", tags=["scanner"])

OppState = Literal[
    "research_idea",
    "watchlist",
    "forming",
    "confirmed",
    "paper_eligible",
    "paper_entered",
    "exit_signal",
    "invalidated",
    "expired",
]
StrategyId = Annotated[str, Query(pattern=r"^[a-z0-9_]{2,40}$")]


def _dec(v: Any) -> str | None:
    return None if v is None else format(v, "f")


def opp_out(o: adb.Opportunity) -> dict[str, Any]:
    return {
        "id": o.id,
        "strategy_id": o.strategy_id,
        "strategy_version": o.strategy_version,
        "agent": o.agent,
        "style": o.style,
        "symbol": o.symbol,
        "side": o.side,
        "state": o.state,
        "setup_day": o.setup_day.isoformat(),
        "last_seen_day": o.last_seen_day.isoformat(),
        "trigger": o.trigger or None,
        "trigger_level": _dec(o.trigger_level),
        "entry": _dec(o.entry),
        "stop": _dec(o.stop),
        "targets": [{"price": str(p), "pct_qty": int(q)} for p, q in (o.targets or [])],
        "valid_until": o.valid_until.isoformat() if o.valid_until else None,
        "reasons": list(o.reasons or []),
        "rec_id": o.rec_id,
        "updated_at": o.updated_at.isoformat(),
        "closed_at": o.closed_at.isoformat() if o.closed_at else None,
    }


@router.get("/opportunities")
def list_opportunities(
    user: CurrentUser,
    db: SessionDep,
    state: OppState | None = None,
    strategy: StrategyId | None = None,
    active: bool = True,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> dict[str, Any]:
    o = adb.Opportunity
    stmt = select(o)
    if state is not None:
        stmt = stmt.where(o.state == state)
    elif active:
        stmt = stmt.where(o.closed_at.is_(None))
    if strategy is not None:
        stmt = stmt.where(o.strategy_id == strategy)
    try:
        total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = db.scalars(stmt.order_by(o.updated_at.desc(), o.id).limit(limit).offset(offset))
        items = [opp_out(r) for r in rows]
        by_state = dict(
            db.execute(
                select(o.state, func.count()).where(o.closed_at.is_(None)).group_by(o.state)
            ).all()
        )
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "scanner data is not available") from None
    return {"total": total, "items": items, "active_by_state": by_state}


@router.get("/opportunities/{opp_id}")
def get_opportunity(
    user: CurrentUser,
    db: SessionDep,
    opp_id: Annotated[str, Path(pattern=r"^[0-9a-f-]{36}$")],
) -> dict[str, Any]:
    o = db.get(adb.Opportunity, opp_id)
    if o is None:
        raise HTTPException(404, "not found")
    ev = adb.OpportunityEvent
    events = db.scalars(select(ev).where(ev.opportunity_id == opp_id).order_by(ev.id)).all()
    return {
        **opp_out(o),
        "events": [
            {"at": e.at.isoformat(), "from": e.from_state or None, "to": e.to_state,
             "reason": e.reason}
            for e in events
        ],
    }  # fmt: skip


@router.get("/runs")
def scan_runs(
    user: CurrentUser,
    db: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    r = adb.ScanRun
    try:
        rows = db.scalars(select(r).order_by(r.started_at.desc(), r.id.desc()).limit(limit)).all()
    except SQLAlchemyError:
        db.rollback()
        return {"available": False, "items": []}
    return {
        "available": True,
        "items": [
            {
                "id": x.id, "mode": x.mode, "strategy_id": x.strategy_id,
                "strategy_version": x.strategy_version,
                "bar_day": x.bar_day.isoformat() if x.bar_day else None,
                "started_at": x.started_at.isoformat(),
                "finished_at": x.finished_at.isoformat() if x.finished_at else None,
                "status": x.status, "symbols": x.symbols, "forming": x.forming,
                "confirmed": x.confirmed, "note": x.note,
            }
            for x in rows
        ],
    }  # fmt: skip


@router.get("/universe")
def universe_snapshot(
    user: CurrentUser,
    db: SessionDep,
    day: date | None = None,
) -> dict[str, Any]:
    u = mdb.UniverseMember
    try:
        d = day or db.scalar(select(func.max(u.day)))
        if d is None:
            return {"day": None, "by_reason": {}, "included": 0, "fno_included": 0}
        rows = db.execute(
            select(u.reason, u.fno, func.count()).where(u.day == d).group_by(u.reason, u.fno)
        ).all()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "universe is not available") from None
    by_reason: dict[str, int] = {}
    for reason, _fno, n in rows:
        by_reason[reason] = by_reason.get(reason, 0) + int(n)
    return {
        "day": d.isoformat(),
        "by_reason": by_reason,
        "included": by_reason.get("ok", 0),
        "fno_included": sum(int(n) for reason, fno, n in rows if reason == "ok" and fno),
    }
