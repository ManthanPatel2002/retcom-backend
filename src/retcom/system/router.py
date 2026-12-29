"""/api/v1/system + /api/v1/market/status: health of every moving part, without secret values.

Only booleans, counts and timestamps leave this module. Missing schemas (advisor/news not migrated
in this database) are reported as ``available: false`` instead of an error."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from redis.exceptions import RedisError
from retcom_market.advisor import db as adb
from retcom_market.md import bus
from retcom_market.news import db as ndb
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from retcom.auth.deps import CurrentUser
from retcom.config import get_settings
from retcom.db import SessionDep
from retcom.llm import chat_model, configured
from retcom.system.health import feed_out, feed_state, market_now, market_out
from retcom.trading.bridge import RedisDep

log = logging.getLogger("retcom.system")
router = APIRouter(tags=["system"])


def advisor_status(db: Session) -> dict[str, Any]:
    try:
        run = db.scalars(select(adb.Run).order_by(adb.Run.started_at.desc()).limit(1)).first()
    except SQLAlchemyError:
        db.rollback()
        return {"available": False}
    if run is None:
        return {"available": True, "last_run": None}
    return {
        "available": True,
        "last_run": {
            "id": run.id,
            "type": run.type,
            "status": run.status,
            "started_at": run.started_at.isoformat(),
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        },
    }


def news_status(db: Session) -> dict[str, Any]:
    try:
        last = db.scalar(select(func.max(ndb.FetchRun.started_at)))
    except SQLAlchemyError:
        db.rollback()
        return {"available": False}
    return {"available": True, "last_fetch": last.isoformat() if last else None}


async def snapshot(db: Session, r: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    m = market_now(now)
    try:
        raw = await r.hgetall(bus.STATUS)
    except (RedisError, OSError):  # Redis down: report, never crash the status page
        log.warning("redis unavailable for md status")
        raw = {}
    f = feed_state(dict(raw or {}), m.is_live, now)
    settings = get_settings()
    return {
        "market": market_out(m),
        "feed": feed_out(f),
        "broker": {"provider": "angel_one", "session_ok": f.connected > 0, "mode": "paper_only"},
        "trading_mode": settings.trading_mode,
        "advisor": advisor_status(db),
        "news": news_status(db),
        "ai": {"provider": "openrouter", "configured": configured(), "model": chat_model()},
    }


@router.get("/system/status")
async def system_status(user: CurrentUser, db: SessionDep, r: RedisDep) -> dict[str, Any]:
    return await snapshot(db, r)


@router.get("/market/status")
def market_status(user: CurrentUser) -> dict[str, Any]:
    return market_out(market_now())
