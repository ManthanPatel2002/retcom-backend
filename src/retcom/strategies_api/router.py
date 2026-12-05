"""/api/v1/strategies: strategy registry, leaderboard (paper + backtest), versions and changes."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from retcom_market.advisor import db as adb
from retcom_market.advisor import perf as pf
from retcom_market.advisor import store
from sqlalchemy import select

from retcom.advisor_api import jobs
from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep
from retcom.trading.bridge import RedisDep

router = APIRouter(prefix="/strategies", tags=["strategies"])


def leaderboard_rows(db: Any) -> list[dict[str, Any]]:
    """One row per strategy: latest non-retired version + its backtest OOS metrics, plus paper
    results from closed advisor trades. Sorted by paper net P&L, then backtest PF; nothing is
    dropped for being negative."""
    paper = pf.by_group(store.closed_outcomes(db))
    versions = db.scalars(
        select(adb.StrategyVersion)
        .where(adb.StrategyVersion.status != "retired")
        .order_by(adb.StrategyVersion.strategy_id, adb.StrategyVersion.version.desc())
    ).all()
    latest: dict[str, adb.StrategyVersion] = {}
    for v in versions:
        latest.setdefault(v.strategy_id, v)
    ids = sorted(set(latest) | set(paper))
    rows = []
    for sid in ids:
        v = latest.get(sid)
        m = paper.get(sid)
        oos = ((v.metrics or {}).get("out_of_sample") if v else None) or {}
        rows.append(
            {
                "strategy_id": sid,
                "version": v.version if v else None,
                "status": v.status if v else "paper_only",
                "paper": m.as_dict() if m else None,
                "backtest_oos": oos or None,
                "passed_backtest_gates": bool((v.metrics or {}).get("passed_backtest_gates"))
                if v
                else False,
            }
        )

    def key(r: dict[str, Any]) -> tuple[Decimal, Decimal]:
        pn = (r["paper"] or {}).get("net_pnl_inr")
        pfac = (r["backtest_oos"] or {}).get("profit_factor")
        return (Decimal(str(pn)) if pn else Decimal(0), Decimal(str(pfac)) if pfac else Decimal(0))

    rows.sort(key=key, reverse=True)
    return rows


@router.get("/leaderboard")
def leaderboard(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return {"as_of": datetime.now(UTC).isoformat(), "items": leaderboard_rows(db)}


@router.get("/registry")
def registry(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    """Every strategy version (newest first per strategy), with its stored backtest metrics."""
    rows = db.scalars(
        select(adb.StrategyVersion).order_by(
            adb.StrategyVersion.strategy_id, adb.StrategyVersion.version.desc()
        )
    ).all()
    return {
        "items": [
            {
                "strategy_id": v.strategy_id,
                "version": v.version,
                "status": v.status,
                "created_at": v.created_at.isoformat(),
                "params": v.params,
                "metrics": v.metrics or {},
            }
            for v in rows
        ]
    }


@router.get("/changes")
def changes(
    user: CurrentUser, db: SessionDep, limit: Annotated[int, Query(ge=1, le=100)] = 30
) -> dict[str, Any]:
    """Improvement proposals and their outcomes (proposed / shadow / adopted / rejected / rolled back)."""
    rows = db.scalars(select(adb.Change).order_by(adb.Change.created_at.desc()).limit(limit)).all()
    return {
        "items": [
            {
                "id": c.id,
                "created_at": c.created_at.isoformat(),
                "kind": c.kind,
                "target": c.target,
                "hypothesis": c.hypothesis,
                "before": c.before,
                "after": c.after,
                "before_metrics": c.before_metrics,
                "after_metrics": c.after_metrics,
                "status": c.status,
                "evidence": c.evidence,
                "rollback_of": c.rollback_of,
            }
            for c in rows
        ]
    }


class BacktestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step: int = Field(default=5, ge=1, le=20)


BACKTEST = jobs.JobSpec(kind="backtest", cooldown_s=600, timeout_s=1800)


def summarize_backtest(raw: bytes, at: datetime) -> dict[str, Any]:
    doc = jobs.parse_json_doc(raw)
    if doc is None or not isinstance(doc.get("setups"), dict):
        return {"status": "failed", "reason": "bad output"}
    return {
        "status": "done",
        "universe": doc.get("universe"),
        "total_trades": doc.get("total_trades"),
        "setups": doc["setups"],
        "params": doc.get("params"),
        "note": doc.get("note"),
        "dry_run": doc.get("dry_run"),
    }


@router.post("/backtest", status_code=202)
async def start_backtest(body: BacktestIn, user: CurrentUser, r: RedisDep) -> dict[str, Any]:
    """Walk-forward swing backtest, read-only (--dry-run: never changes the registry);
    at most once per 10 minutes app-wide."""
    out = await jobs.start(
        r,
        BACKTEST,
        user.id,
        ["backtest", "--step", str(body.step), "--dry-run"],
        summarize_backtest,
        {"step": body.step},
    )
    if not out["started"]:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"A backtest ran recently. Try again in {out['retry_after_s']} s.",
            headers={"Retry-After": str(out["retry_after_s"])},
        )
    return out


@router.get("/backtest")
async def backtest_state(user: CurrentUser, r: RedisDep) -> dict[str, Any]:
    return await jobs.last(r, BACKTEST)
