"""/api/v1/providers and /api/v1/coverage: the data-gateway registry, its stored health, and the
history coverage we really hold (market-intelligence Phase 2).

Read-only. Configuration comes from the stock-market package (``gateway/defaults/providers.toml``
plus the optional ``providers.local.toml`` in the md data dir); status and coverage come from
``md.provider_status`` and ``md.data_coverage``. Local process details of stdio MCP servers
(command, args, working dir, env) never leave the server.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query
from retcom_market.advisor.rules import default_rules
from retcom_market.gateway.calendar import calendar_status
from retcom_market.gateway.spec import LOCAL_FILE, ProvidersFile, load_specs
from retcom_market.md import db as mdb
from retcom_market.sim.rules import load_rules
from sqlalchemy import Integer, cast, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from retcom.auth.deps import CurrentUser
from retcom.config import get_settings
from retcom.db import SessionDep

log = logging.getLogger("retcom.providers")
router = APIRouter(tags=["providers"])

CoverageCategory = Literal["bars_1d", "bars_1m", "fundamentals", "option_chain"]
CoverageStatus = Literal["ok", "partial", "stale", "missing"]


def _specs() -> ProvidersFile:
    d = get_settings().advisor_md_data_dir
    try:
        return load_specs(local=d / LOCAL_FILE if d else None)
    except ValueError:
        log.warning("providers.local.toml rejected; serving packaged provider config")
        return load_specs()


def _status_rows(db: Session) -> dict[str, mdb.ProviderStatus] | None:
    try:
        return {r.provider: r for r in db.scalars(select(mdb.ProviderStatus)).all()}
    except SQLAlchemyError:
        db.rollback()
        return None


def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def provider_out(sp: Any, row: mdb.ProviderStatus | None) -> dict[str, Any]:
    mcp = sp.mcp
    configured_state = (
        "excluded"
        if sp.verification == "excluded"
        else ("unverified" if sp.verification != "verified" else "disabled")
    )
    return {
        "name": sp.name,
        "title": sp.title,
        "kind": sp.kind,
        "transport": mcp.transport if mcp else sp.kind,
        "endpoint": mcp.url if mcp and mcp.transport == "streamable_http" else None,
        "enabled": sp.enabled,
        "verification": sp.verification,
        "state": row.state
        if row is not None and sp.enabled
        else ("unknown" if sp.enabled else configured_state),
        "priority": sp.priority,
        "categories": list(sp.categories),
        "freshness": dict(sp.freshness),
        "history": dict(sp.history),
        "coverage": sp.coverage,
        "rate_limit": sp.rate_limit.model_dump(exclude_none=True),
        "daily_quota": sp.daily_quota,
        "cache_ttl": dict(sp.cache_ttl),
        "store_policy": sp.store_policy,
        "licence": sp.licence,
        "terms": sp.terms,
        "terms_url": sp.terms_url,
        "tools_allowed": list(mcp.allowed_tools) if mcp else [],
        "schema_pinned": bool(mcp and mcp.schema_sha256),
        "health": None
        if row is None
        else {
            "successes": int(row.successes),
            "failures": int(row.failures),
            "reliability": str(row.reliability),
            "latency_ms": None if row.latency_ms is None else str(row.latency_ms),
            "breaker": row.breaker,
            "last_success_at": _iso(row.last_success_at),
            "last_failure_at": _iso(row.last_failure_at),
            "last_error_code": row.last_error_code or None,
            "quota_used": row.quota_used,
            "schema_drift": row.schema_drift,
            "updated_at": _iso(row.updated_at),
        },
    }


@router.get("/providers")
def list_providers(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    rows = _status_rows(db)
    specs = _specs()
    cal = calendar_status(load_rules(), default_rules())
    return {
        "providers": [provider_out(sp, (rows or {}).get(sp.name)) for sp in specs.providers],
        "status_available": rows is not None,
        "calendar": cal.as_dict(),
        "generated_at": datetime.now(UTC).isoformat(),
    }


@router.get("/coverage")
def coverage_summary(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    t = mdb.DataCoverage
    try:
        rows = db.execute(
            select(
                t.category,
                t.status,
                func.count().label("n"),
                func.max(t.refreshed_at).label("refreshed"),
                func.max(t.last_date).label("newest"),
                func.sum(cast(t.years >= 5, Integer)).label("five_y"),
            ).group_by(t.category, t.status)
        ).all()
    except SQLAlchemyError:
        db.rollback()
        return {"available": False, "categories": {}}
    cats: dict[str, dict[str, Any]] = {}
    for r in rows:
        c = cats.setdefault(
            r.category,
            {"symbols": 0, "by_status": {}, "at_least_5y": 0, "refreshed_at": None, "newest": None},
        )
        c["symbols"] += int(r.n)
        c["by_status"][r.status] = int(r.n)
        c["at_least_5y"] += int(r.five_y or 0)
        c["refreshed_at"] = max(filter(None, (c["refreshed_at"], _iso(r.refreshed))), default=None)
        newest = r.newest.isoformat() if r.newest else None
        c["newest"] = max(filter(None, (c["newest"], newest)), default=None)
    return {"available": True, "categories": cats}


@router.get("/coverage/symbols")
def coverage_symbols(
    user: CurrentUser,
    db: SessionDep,
    category: CoverageCategory = "bars_1d",
    status: CoverageStatus | None = None,
    q: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9&\-_.]{1,40}$")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> dict[str, Any]:
    t = mdb.DataCoverage
    stmt = select(t).where(t.category == category)
    if status is not None:
        stmt = stmt.where(t.status == status)
    if q:
        stmt = stmt.where(t.symbol.startswith(q.upper(), autoescape=True))
    try:
        total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = db.scalars(stmt.order_by(t.symbol, t.source).limit(limit).offset(offset)).all()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "coverage is not available") from None
    return {
        "total": total,
        "items": [
            {
                "symbol": r.symbol,
                "category": r.category,
                "source": r.source,
                "exchange": r.exchange,
                "first_date": r.first_date.isoformat() if r.first_date else None,
                "last_date": r.last_date.isoformat() if r.last_date else None,
                "rows": r.rows,
                "expected": r.expected,
                "gaps": r.gaps,
                "years": None if r.years is None else str(r.years),
                "status": r.status,
                "refreshed_at": r.refreshed_at.isoformat(),
            }
            for r in rows
        ],
    }
