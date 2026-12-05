"""/api/v1/strategies: strategy registry, leaderboard (paper + backtest), versions and changes."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter
from retcom_market.advisor import db as adb
from retcom_market.advisor import perf as pf
from retcom_market.advisor import store
from sqlalchemy import select

from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep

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
