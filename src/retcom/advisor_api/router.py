"""/api/v1/advisor: Financial Advisor outputs (read-only here; writes come from the advisor CLI)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict

from retcom.advisor_api import scan
from retcom.advisor_api import service as svc
from retcom.agents_api.types import AgentId
from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep
from retcom.trading.bridge import RedisDep

router = APIRouter(prefix="/advisor", tags=["advisor"])
RecId = Annotated[str, Path(pattern=r"^[0-9a-f-]{36}$")]
Style = Literal["intraday", "swing", "long_term", "options"]


def _now() -> datetime:
    return datetime.now(UTC)


@router.get("/recommendations")
def recommendations(
    user: CurrentUser,
    db: SessionDep,
    style: Style | None = None,
    scope: Literal["live", "all"] = "live",
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    agent: AgentId | None = None,
    book: Literal["leader", "agent", "all"] = "leader",
) -> dict[str, Any]:
    now = _now()
    return {
        "as_of": now.isoformat(),
        "items": svc.list_recs(db, now, style, scope == "live", limit, agent, book),
    }


@router.get("/recommendations/summary")
def recommendations_summary(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return svc.summary(db, _now())


@router.get("/calibration")
def calibration_reports(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    """Latest calibration report per scope (all, agent:<id>, strategy:<id>): closed paper trades
    per confidence band. Read-only; computed weekly by the job worker."""
    return svc.calibration_reports(db)


@router.get("/recommendations/{rec_id}")
def recommendation(rec_id: RecId, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    d = svc.detail(db, rec_id, _now())
    if d is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recommendation not found.")
    return d


@router.get("/activity")
def activity(
    user: CurrentUser, db: SessionDep, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> dict[str, Any]:
    return {"items": svc.activity(db, limit)}


@router.get("/performance")
def performance(
    user: CurrentUser,
    db: SessionDep,
    window_days: Annotated[int | None, Query(ge=1, le=3650)] = 30,
) -> dict[str, Any]:
    return svc.performance(db, _now(), window_days)


@router.get("/risk/today")
def risk_today(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return svc.risk_today(db, _now())


@router.get("/overlays/{symbol}")
def overlays(
    user: CurrentUser,
    db: SessionDep,
    symbol: Annotated[str, Path(pattern=r"^[A-Za-z0-9&-]{1,40}$")],
) -> dict[str, Any]:
    return svc.overlays(db, symbol, _now())


@router.get("/regime")
def regime(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return {"latest": svc.regime(db)}


@router.get("/vetoes")
def vetoes(
    user: CurrentUser, db: SessionDep, limit: Annotated[int, Query(ge=1, le=100)] = 20
) -> dict[str, Any]:
    return {"items": svc.vetoes(db, limit)}


class ScanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    style: Literal["swing", "long_term"] = "swing"


@router.post("/scan", status_code=202)
async def rescan(body: ScanIn, user: CurrentUser, r: RedisDep) -> dict[str, Any]:
    """Deterministic scanner only (no LLM, no orders); at most once per 5 minutes app-wide."""
    out = await scan.start(r, user.id, body.style)
    if not out["started"]:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"A scan ran recently. Try again in {out['retry_after_s']} s.",
            headers={"Retry-After": str(out["retry_after_s"])},
        )
    return out


@router.get("/scan")
async def scan_state(user: CurrentUser, r: RedisDep) -> dict[str, Any]:
    return await scan.last(r)
