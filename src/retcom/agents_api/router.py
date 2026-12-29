"""/api/v1/agents and /api/v1/skills (design boards 07-11). Reads are for any signed-in user;
writes (pause/resume, promote/retire a strategy version, research requests) are admin-only,
CSRF-checked (CurrentUser), rate-limited and audited. PAPER ONLY: nothing here places orders."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field
from retcom_market.advisor import db as adb
from retcom_market.agents import lifecycle
from retcom_market.agents import scoreboard as board
from retcom_market.agents import service as asvc
from retcom_market.agents.catalog import agent_for
from sqlalchemy import select

from retcom.agents_api import service as svc
from retcom.agents_api.types import AgentId, Horizon
from retcom.auth.deps import CurrentUser
from retcom.auth.service import audit
from retcom.db import SessionDep
from retcom.trading.bridge import RedisDep

router = APIRouter(tags=["agents"])
RunId = Annotated[str, Query(pattern=r"^[0-9a-f-]{36}$")]
StrategyId = Annotated[str, Path(pattern=r"^[a-z0-9_]{2,40}$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StatusIn(_Strict):
    status: Literal["active", "paused"]
    reason: str = Field(min_length=3, max_length=300)


class PromotionIn(_Strict):
    version: int = Field(ge=1, le=10_000)
    to: Literal["paper", "approved", "retired", "suspended"]
    note: str = Field(min_length=3, max_length=300)


class ResearchIn(_Strict):
    agent: AgentId
    horizon: Horizon | None = None
    text: str = Field(min_length=10, max_length=1000)


def _now() -> datetime:
    return datetime.now(UTC)


def _admin(user: Any) -> None:
    if getattr(user, "role", "user") != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an admin can change agents.")


async def _limit(r: Any, user_id: int, now: datetime) -> None:
    if not await svc.write_allowed(r, user_id, now):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many changes. Please wait.")


# ── reads ────────────────────────────────────────────────────────────────────────────────────
@router.get("/agents")
def agents(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return svc.agents(db, _now())


@router.get("/agents/leaderboard")
def leaderboard(
    user: CurrentUser,
    db: SessionDep,
    window_days: Annotated[int, Query(ge=1, le=3650)] = 30,
) -> dict[str, Any]:
    return asvc.leaderboard(db, window_days, _now())


@router.get("/agents/consensus")
def consensus(user: CurrentUser, db: SessionDep, run_id: RunId | None = None) -> dict[str, Any]:
    return svc.consensus(db, run_id)


@router.get("/agents/factory")
def factory(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return svc.factory(db, _now())


@router.get("/agents/scoreboard")
def scoreboard(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    """Every strategy's backtest beside its paper result, and versions waiting for a decision."""
    return board.board(db, _now())


@router.get("/agents/{agent}")
def workspace(agent: AgentId, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return svc.workspace(db, agent, _now())


@router.get("/skills")
def skills(user: CurrentUser) -> dict[str, Any]:
    return svc.skills()


# ── writes (admin) ──────────────────────────────────────────────────────────────────────────
@router.post("/agents/{agent}/status")
async def set_status(
    agent: AgentId, body: StatusIn, user: CurrentUser, db: SessionDep, r: RedisDep
) -> dict[str, Any]:
    """Pause (kill switch) or resume one trader agent. Its paper book stops taking new trades;
    open paper trades are managed to their stop/target as usual."""
    _admin(user)
    await _limit(r, user.id, _now())
    out = asvc.set_status(db, agent, body.status, body.reason, "user")
    audit(db, user.id, "agent_status", {"agent": agent, "status": body.status})
    db.commit()
    return out


@router.post("/agents/strategies/{sid}/promotion")
async def promote(
    sid: StrategyId, body: PromotionIn, user: CurrentUser, db: SessionDep, r: RedisDep
) -> dict[str, Any]:
    """Move a strategy version through the lifecycle. Approval needs Gate 6 (lifecycle rules);
    'approved' means it may feed published paper recommendations, never real orders."""
    _admin(user)
    await _limit(r, user.id, _now())
    if agent_for(sid) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")
    try:
        row = lifecycle.move(db, sid, body.version, body.to, actor="user", note=body.note)
    except LookupError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found.") from None
    except lifecycle.LifecycleError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    audit(
        db,
        user.id,
        "strategy_promotion",
        {"strategy_id": sid, "version": body.version, "to": body.to},
    )
    db.commit()
    return {"strategy_id": row.strategy_id, "version": row.version, "status": row.status}


@router.post("/agents/research", status_code=status.HTTP_201_CREATED)
async def research(
    body: ResearchIn, user: CurrentUser, db: SessionDep, r: RedisDep
) -> dict[str, Any]:
    """Queue a strategy idea for the agent's next weekly improvement run (it goes through the
    full backtest → paper → approval loop like any other candidate)."""
    _admin(user)
    await _limit(r, user.id, _now())
    row = svc.file_research(db, user.id, body.agent, body.horizon, body.text)
    return {"id": row.id, "status": row.status}


@router.get("/agents/research/list")
def research_list(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    rows = db.scalars(
        select(adb.ResearchRequest).order_by(adb.ResearchRequest.id.desc()).limit(50)
    ).all()
    return {
        "items": [
            {
                "id": x.id,
                "agent": x.agent,
                "horizon": x.horizon or None,
                "text": x.text,
                "status": x.status,
                "result": x.result,
                "created_at": x.created_at.isoformat(),
            }
            for x in rows
        ]
    }
