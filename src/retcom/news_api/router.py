"""/api/v1/news: tagged news items and the economic calendar (from the news-sync service)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from retcom_market.news import db as ndb
from sqlalchemy import select

from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep

router = APIRouter(prefix="/news", tags=["news"])
SAFE_TAG = r"^[A-Za-z0-9&_-]{1,40}$"


@router.get("")
def news(
    user: CurrentUser,
    db: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    impact: Literal["high", "medium", "low"] | None = None,
    symbol: Annotated[str | None, Query(pattern=SAFE_TAG)] = None,
    sector: Annotated[str | None, Query(pattern=SAFE_TAG)] = None,
    region: Literal["IN", "US", "GLOBAL"] | None = None,
) -> dict[str, Any]:
    it, src = ndb.Item, ndb.Source
    q = (
        select(it, src.name)
        .join(src, src.id == it.source_id)
        .where(it.duplicate_of.is_(None))
        .order_by(it.published_at.desc())
        .limit(limit)
    )
    if impact:
        q = q.where(it.impact == impact)
    if symbol:
        q = q.where(it.symbols.contains([symbol.upper()]))
    if sector:
        q = q.where(it.sectors.contains([sector.lower()]))
    if region:
        q = q.where(it.region == region)
    rows = db.execute(q).all()
    return {
        "items": [
            {
                "id": i.id,
                "title": i.title,
                "summary": i.summary[:400],
                "url": i.url if i.url.startswith("https://") else None,
                "source": name,
                "published_at": i.published_at.isoformat(),
                "published_estimated": i.published_estimated,
                "region": i.region,
                "impact": i.impact,
                "impact_reason": i.impact_reason,
                "categories": i.categories,
                "sectors": i.sectors,
                "symbols": i.symbols,
            }
            for i, name in rows
        ]
    }


@router.get("/calendar")
def calendar(
    user: CurrentUser,
    db: SessionDep,
    days: Annotated[int, Query(ge=1, le=60)] = 14,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    ev = ndb.CalendarEvent
    rows = db.scalars(
        select(ev)
        .where(
            ev.scheduled_at >= now - timedelta(days=1),
            ev.scheduled_at <= now + timedelta(days=days),
        )
        .order_by(ev.scheduled_at)
        .limit(200)
    ).all()
    return {
        "items": [
            {
                "id": e.id,
                "title": e.title,
                "country": e.country,
                "category": e.category,
                "impact": e.impact,
                "scheduled_at": e.scheduled_at.isoformat(),
                "status": e.status,
                "period": e.period,
                "unit": e.unit,
                "consensus": None if e.consensus is None else str(e.consensus),
                "actual": None if e.actual is None else str(e.actual),
                "previous": None if e.previous is None else str(e.previous),
                "source": e.source,
            }
            for e in rows
        ]
    }
