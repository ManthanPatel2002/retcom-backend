"""/api/v1/paper-hub: the "Paper Trading" area (strategies/PLAN-5-STYLES.md P6).

Read-only views over the 5-style strategy library for the signed-in user:
- ``/overview``          5 strategy cards: rules, backtest + walk-forward summary, the user's own
                         auto paper account results (win rate with 95% CI, net P&L), today's picks
- ``/strategies/{id}``   one strategy: latest reports, backtest history, picks, auto trades
- ``/backtests/{id}``    a full saved report (equity, years, gates, windows, recent trades)
- ``/picks``             today's picks of all 5 strategies, for manual checking

Paper only: nothing here can place anything; accounts are filtered by owner on the server.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, status
from retcom_market.advisor import db as adb
from retcom_market.backtest import stats
from retcom_market.strategies.base import Strategy
from retcom_market.strategies.templates import REGISTRY
from sqlalchemy import select
from sqlalchemy.orm import Session

from retcom.advisor_api.service import card, card_extras
from retcom.agents_api.types import AgentId
from retcom.auth.deps import CurrentUser
from retcom.autopaper.models import AutoTrade
from retcom.autopaper.trader import account_id
from retcom.db import SessionDep
from retcom.paper import models as PM
from retcom.trading.router import journal_for

router = APIRouter(prefix="/paper-hub", tags=["paper-hub"])
NAMES = {
    "swing_ft": "Swing · fundamentals + technicals",
    "longterm_ft": "Long term · quality + momentum",
    "intraday_news": "Intraday · stock in the news",
    "options_intraday": "Options · intraday index",
    "options_weekly": "Options · weekly expiry",
}
SUMMARY_KEYS = (
    "trades",
    "synthetic",
    "expectancy_r",
    "profit_factor",
    "net_inr",
    "max_dd",
    "avg_win_r",
    "avg_loss_r",
    "technical_only",
)
StrategyId = Annotated[str, Path(pattern=r"^[a-z_]{3,40}$")]
BacktestId = Annotated[str, Path(pattern=r"^bt-[0-9]{14}-[0-9a-f]{6}$")]


def meta(s: Strategy) -> dict[str, Any]:
    return {
        "id": s.id,
        "name": NAMES.get(s.id, s.id),
        "agent": s.agent,
        "style": s.style,
        "timeframe": s.timeframe,
        "decides_at_ist": s.decide_at.strftime("%H:%M"),
        "uses": sorted(s.needs),
        "rules": " ".join((type(s).__doc__ or "").split()),
        "params": [
            {
                "name": p.name,
                "default": str(p.default),
                "min": str(p.lo),
                "max": str(p.hi),
                "note": p.note,
            }
            for p in s.params
        ],
    }


def report_summary(row: adb.StrategyBacktest | None) -> dict[str, Any] | None:
    if row is None:
        return None
    rep = row.report or {}
    g = rep.get("gates") or {}
    wf = rep.get("walk_forward") or {}
    return {
        "id": row.id,
        "kind": row.kind,
        "created_at": row.created_at.isoformat(),
        "start": row.start_day.isoformat(),
        "end": row.end_day.isoformat(),
        "params": row.params,
        **{k: rep.get(k) for k in SUMMARY_KEYS},
        "win_rate": g.get("win_rate"),
        "win_rate_ci95": g.get("win_rate_ci95"),
        "verdict": "pass" if g.get("passed") else "fail" if g else None,
        "gate_note": g.get("note"),
        "wfe": wf.get("wfe"),
        "pbo": wf.get("pbo"),
    }


def latest(db: Session, sid: str, kind: str) -> adb.StrategyBacktest | None:
    return db.scalars(
        select(adb.StrategyBacktest)
        .where(adb.StrategyBacktest.strategy_id == sid, adb.StrategyBacktest.kind == kind)
        .order_by(adb.StrategyBacktest.created_at.desc())
        .limit(1)
    ).first()


def paper_stats(db: Session, uid: int, sid: str) -> dict[str, Any]:
    """The user's own auto paper account for this strategy: closed round trips (90 days)."""
    aid = account_id(uid, sid)
    acc = db.get(PM.Account, aid)
    if acc is None or acc.owner_user_id != uid:
        return {"account_id": None, "trades": 0}
    rows = journal_for(db, aid, 90)
    pnl = [Decimal(r["net_pnl"]) for r in rows]
    wins = sum(1 for x in pnl if x > 0)
    ci = stats.wilson(wins, len(pnl))
    return {
        "account_id": aid,
        "account_name": acc.name,
        "active": acc.active,
        "capital_inr": str(acc.capital),
        "currency": "INR",
        "trades": len(pnl),
        "wins": wins,
        "win_rate": round(wins / len(pnl), 4) if pnl else None,
        "win_rate_ci95": None if ci is None else [round(ci[0], 4), round(ci[1], 4)],
        "net_pnl_inr": str(sum(pnl, Decimal(0))),
        "best_inr": str(max(pnl)) if pnl else None,
        "worst_inr": str(min(pnl)) if pnl else None,
    }


def auto_counts(db: Session, uid: int, sid: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for st in db.scalars(
        select(AutoTrade.status).where(AutoTrade.user_id == uid, AutoTrade.strategy_id == sid)
    ):
        out[st] = out.get(st, 0) + 1
    return out


def picks(db: Session, sids: list[str], since: datetime, now: datetime) -> list[dict[str, Any]]:
    R = adb.Recommendation
    rows = db.scalars(
        select(R)
        .where(R.strategy_id.in_(sids), R.created_at >= since)
        .order_by(R.created_at.desc())
        .limit(100)
    ).all()
    extras = card_extras(db, rows)
    return [{**card(r, now, extras.get(r.id)), "strategy_id": r.strategy_id} for r in rows]


@router.get("/overview")
def overview(user: CurrentUser, db: SessionDep, agent: AgentId | None = None) -> dict[str, Any]:
    now = datetime.now(UTC)
    cards = []
    since = now - timedelta(hours=24)
    for sid, s in REGISTRY.items():
        if agent and s.agent != agent:
            continue
        today = picks(db, [sid], since, now)
        cards.append(
            {
                **meta(s),
                "backtest": report_summary(latest(db, sid, "backtest")),
                "walk_forward": report_summary(latest(db, sid, "walk_forward")),
                "paper": paper_stats(db, user.id, sid),
                "auto": auto_counts(db, user.id, sid),
                "picks_24h": len(today),
            }
        )
    return {
        "as_of": now.isoformat(),
        "strategies": cards,
        "note": "Paper trading only. Win rate is shown with its 95% range; net expectancy decides.",
    }


@router.get("/strategies/{sid}")
def strategy(sid: StrategyId, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    s = REGISTRY.get(sid)
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Strategy not found.")
    now = datetime.now(UTC)
    history = db.scalars(
        select(adb.StrategyBacktest)
        .where(adb.StrategyBacktest.strategy_id == sid)
        .order_by(adb.StrategyBacktest.created_at.desc())
        .limit(30)
    ).all()
    trades = db.scalars(
        select(AutoTrade)
        .where(AutoTrade.user_id == user.id, AutoTrade.strategy_id == sid)
        .order_by(AutoTrade.created_at.desc())
        .limit(50)
    ).all()
    bt, wf = latest(db, sid, "backtest"), latest(db, sid, "walk_forward")
    return {
        **meta(s),
        "backtest": None if bt is None else {**(report_summary(bt) or {}), "report": bt.report},
        "walk_forward": None if wf is None else {**(report_summary(wf) or {}), "report": wf.report},
        "history": [report_summary(h) for h in history],
        "paper": paper_stats(db, user.id, sid),
        "auto": auto_counts(db, user.id, sid),
        "auto_trades": [
            {
                "rec_id": t.rec_id,
                "symbol": t.symbol,
                "side": t.side,
                "qty": t.qty,
                "status": t.status,
                "reason": t.reason,
                "legs": len(t.legs or []),
                "created_at": t.created_at.isoformat(),
            }
            for t in trades
        ],
        "picks": picks(db, [sid], now - timedelta(days=14), now),
    }


@router.get("/backtests/{bt_id}")
def backtest(bt_id: BacktestId, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    row = db.get(adb.StrategyBacktest, bt_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Backtest not found.")
    return {**(report_summary(row) or {}), "strategy_id": row.strategy_id, "report": row.report}


@router.get("/picks")
def todays_picks(
    user: CurrentUser,
    db: SessionDep,
    hours: Annotated[int, Query(ge=1, le=168)] = 24,
    agent: AgentId | None = None,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    sids = [k for k, s in REGISTRY.items() if not agent or s.agent == agent]
    return {
        "as_of": now.isoformat(),
        "items": picks(db, sids, now - timedelta(hours=hours), now),
    }
