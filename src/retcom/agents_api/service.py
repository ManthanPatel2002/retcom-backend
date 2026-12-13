"""Read models for the agent screens (design boards 07-11). Logic lives in retcom_market.agents;
this module only shapes it for the UI. Every number comes from the engines, never from an LLM."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from retcom_market.advisor import db as adb
from retcom_market.advisor import perf as pf
from retcom_market.agents import gates, lifecycle
from retcom_market.agents import service as asvc
from retcom_market.agents.catalog import agent_for, meta, strategies_of
from retcom_market.agents.registry import AGENTS, GLOBAL_SKILLS, SKILLS, TRADERS, skills_of
from retcom_market.strategies.templates import REGISTRY
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

IST = ZoneInfo("Asia/Kolkata")
WRITES_PER_MINUTE = 10


async def write_allowed(r: Any, user_id: int, now: datetime) -> bool:
    """Per-user budget for agent writes (shared by the API and the advisor chat)."""
    key = f"agents:w:{user_id}:{int(now.timestamp()) // 60}"
    n = await r.incr(key)
    if n == 1:
        await r.expire(key, 120)
    return int(n) <= WRITES_PER_MINUTE


def file_research(
    db: Session, user_id: int, agent: str, horizon: str | None, text: str
) -> adb.ResearchRequest:
    """Queue a strategy idea for the agent's next improvement run (open status; it then goes
    through backtest, paper and user approval like any candidate). Audited and committed.
    Never changes a strategy status. Used by the API and the advisor chat."""
    from retcom.auth.service import audit

    row = adb.ResearchRequest(agent=agent, horizon=horizon or "", text=text)
    db.add(row)
    db.flush()
    audit(db, user_id, "research_request", {"id": row.id, "agent": agent})
    db.commit()
    return row


def _today_start(now: datetime) -> datetime:
    return datetime.combine(now.astimezone(IST).date(), time(0), IST).astimezone(UTC)


def _version_row(v: adb.StrategyVersion) -> dict[str, Any]:
    m = v.metrics or {}
    oos = m.get("out_of_sample") or {}
    return {
        "version": v.version,
        "status": v.status,
        "status_note": v.status_note,
        "status_at": v.status_at.isoformat() if v.status_at else None,
        "params": v.params,
        "backtest_pf": (m.get("in_sample") or {}).get("profit_factor"),
        "oos_pf": oos.get("profit_factor"),
        "max_dd_pct": oos.get("max_drawdown_pct"),
        "gate6": m.get("gate6"),
        "passed_backtest_gates": bool(m.get("passed_backtest_gates")),
    }


def _paper_by_strategy(db: Session, since: datetime) -> dict[str, pf.Metrics]:
    rows = db.execute(
        select(adb.Recommendation.strategy_id, adb.PaperTrade.net_pnl, adb.PaperTrade.r_multiple)
        .join(adb.PaperTrade, adb.PaperTrade.rec_id == adb.Recommendation.id)
        .where(adb.PaperTrade.net_pnl.is_not(None), adb.PaperTrade.exit_at >= since)
    ).all()
    return pf.by_group([pf.Outcome(s, n, r) for s, n, r in rows if n is not None and r is not None])


def _strategy_rows(db: Session, agent: str, paper: dict[str, pf.Metrics]) -> list[dict[str, Any]]:
    out = []
    for s in strategies_of(agent):
        m = meta(s)
        vs = lifecycle.versions(db, s.id)
        p = paper.get(s.id)
        out.append(
            {
                "strategy_id": s.id,
                "horizon": m.horizon,
                "instrument": m.instrument,
                "timeframe": m.timeframe,
                "versions": [_version_row(v) for v in vs],
                "stage": vs[0].status if vs else "candidate",
                "paper": p.as_dict() if p else None,
            }
        )
    return out


def _counts_today(db: Session, now: datetime) -> tuple[dict[str, int], dict[str, int]]:
    start = _today_start(now)
    sig = dict(
        db.execute(
            select(adb.AgentCandidate.agent, func.count())
            .where(adb.AgentCandidate.created_at >= start)
            .group_by(adb.AgentCandidate.agent)
        ).all()
    )
    rej: dict[str, int] = {}
    for sid, n in db.execute(
        select(adb.Veto.strategy_id, func.count())
        .where(adb.Veto.created_at >= start)
        .group_by(adb.Veto.strategy_id)
    ).all():
        a = agent_for(sid)
        if a:
            rej[a] = rej.get(a, 0) + int(n)
    return {k: int(v) for k, v in sig.items()}, rej


def agents(db: Session, now: datetime) -> dict[str, Any]:
    alloc = {x["agent"]: x for x in asvc.allocation(db)}
    lb = {x["agent"]: x for x in asvc.leaderboard(db, 30, now)["items"]}
    paper = _paper_by_strategy(db, now - timedelta(days=30))
    sig, rej = _counts_today(db, now)
    leader = AGENTS["financial-advisor"]
    decided = db.scalar(
        select(func.count())
        .select_from(adb.Decision)
        .where(adb.Decision.created_at >= _today_start(now))
    )
    items = []
    for a in TRADERS:
        spec = AGENTS[a]
        items.append(
            {
                "agent": a,
                "name": spec.name,
                "color": spec.color,
                "about": spec.about,
                "horizons": list(spec.horizons),
                "instrument": spec.instrument,
                **{k: alloc[a][k] for k in ("weight", "capital_inr", "status", "status_reason")},
                "skills_own": len(spec.skills),
                "skills_shared": len(GLOBAL_SKILLS),
                "strategies": len(strategies_of(a)),
                "paper_30d": lb[a]["agent_book"],
                "rank_score": lb[a]["rank_score"],
                "signals_today": sig.get(a, 0),
                "rejected_today": rej.get(a, 0),
                "best_strategy": _best(paper, a),
            }
        )
    return {
        "as_of": now.isoformat(),
        "leader": {
            "agent": leader.id,
            "name": leader.name,
            "about": leader.about,
            "decisions_today": int(decided or 0),
        },
        "items": items,
        "note": "Paper results after charges. Weights move at most 0.05 a week and only when you "
        "apply them.",
    }


def _best(paper: dict[str, pf.Metrics], agent: str) -> str | None:
    best: tuple[Decimal, str] | None = None
    for s in strategies_of(agent):
        m = paper.get(s.id)
        if m and m.expectancy_r is not None and (best is None or m.expectancy_r > best[0]):
            best = (m.expectancy_r, s.id)
    return best[1] if best else None


def workspace(db: Session, agent: str, now: datetime) -> dict[str, Any]:
    spec = AGENTS[agent]
    alloc = next(x for x in asvc.allocation(db) if x["agent"] == agent)
    paper = _paper_by_strategy(db, now - timedelta(days=90))
    sids = [s.id for s in strategies_of(agent)]
    log = db.scalars(
        select(adb.Change)
        .where(or_(adb.Change.target.in_(sids), *[adb.Change.target.like(f"{x} v%") for x in sids]))
        .order_by(adb.Change.created_at.desc())
        .limit(20)
    ).all()
    sig, rej = _counts_today(db, now)
    last = db.scalars(
        select(adb.AgentCandidate)
        .where(adb.AgentCandidate.agent == agent)
        .order_by(adb.AgentCandidate.created_at.desc())
        .limit(1)
    ).first()
    return {
        "agent": agent,
        "name": spec.name,
        "about": spec.about,
        "color": spec.color,
        "horizons": list(spec.horizons),
        "instrument": spec.instrument,
        **{k: alloc[k] for k in ("weight", "capital_inr", "status", "status_reason")},
        "skills_own": [
            {"id": k, "version": SKILLS[k].version, "summary": SKILLS[k].summary}
            for k in spec.skills
        ],
        "skills_shared": [{"id": k, "version": SKILLS[k].version} for k in GLOBAL_SKILLS],
        "knowledge": list(spec.knowledge),
        "strategies": _strategy_rows(db, agent, paper),
        "signals_today": sig.get(agent, 0),
        "rejected_today": rej.get(agent, 0),
        "last_candidate": asvc._cand_json(last) if last else None,
        "improvement_log": [
            {
                "at": c.created_at.isoformat(),
                "kind": c.kind,
                "target": c.target,
                "text": c.hypothesis,
                "status": c.status,
            }
            for c in log
        ],
    }


def consensus(db: Session, run_id: str | None) -> dict[str, Any]:
    if run_id is None:
        run_id = db.scalar(
            select(adb.Decision.run_id).order_by(adb.Decision.created_at.desc()).limit(1)
        )
    if run_id is None:
        return {"run_id": None, "items": []}
    rows = db.scalars(
        select(adb.Decision).where(adb.Decision.run_id == run_id).order_by(adb.Decision.score)
    ).all()
    return {"run_id": run_id, "items": [asvc.decision_json(d) for d in rows]}


def skills() -> dict[str, Any]:
    users: dict[str, list[str]] = {k: [] for k in SKILLS}
    for a in AGENTS:
        for k in skills_of(a):
            users[k].append(a)
    groups: dict[str, int] = {}
    for s in SKILLS.values():
        groups[s.group] = groups.get(s.group, 0) + 1
    return {
        "total": len(SKILLS),
        "groups": groups,
        "items": [
            {
                "id": s.id,
                "group": s.group,
                "version": s.version,
                "summary": s.summary,
                "knowledge": list(s.knowledge),
                "used_by": users[s.id],
            }
            for s in SKILLS.values()
        ],
        "rules": [
            "Skills hold procedure; facts live in the knowledge base with sources.",
            "Skills change only in a reviewed Claude Code session, never from the web app.",
            "No skill can place orders; the risk engine must pass every trade.",
        ],
    }


def factory(db: Session, now: datetime) -> dict[str, Any]:
    paper = _paper_by_strategy(db, now - timedelta(days=90))
    matrix = []
    queue = []
    drift = []
    order: dict[str, int] = {str(x): i for i, x in enumerate(lifecycle.STATUSES)}
    for a in TRADERS:
        cells = {}
        for hz in AGENTS[a].horizons:
            ss = strategies_of(a, hz)
            stages, pfs = [], []
            for s in ss:
                vs = lifecycle.versions(db, s.id)
                stages.append(vs[0].status if vs else "candidate")
                for v in vs:
                    o = (v.metrics or {}).get("out_of_sample") or {}
                    if o.get("profit_factor") is not None:
                        pfs.append(Decimal(str(o["profit_factor"])))
                    if v.status == "paper":
                        queue.append(
                            {
                                "strategy_id": s.id,
                                "agent": a,
                                "version": v.version,
                                "gate6": (v.metrics or {}).get("gate6"),
                                "paper": (paper[s.id].as_dict() if s.id in paper else None),
                            }
                        )
                    if v.status == "suspended":
                        drift.append(
                            {
                                "strategy_id": s.id,
                                "agent": a,
                                "version": v.version,
                                "note": v.status_note,
                                "at": v.status_at.isoformat() if v.status_at else None,
                            }
                        )
            best = max(
                stages, key=lambda x: order.get(x, -1) if x != "retired" else -1, default=None
            )
            cells[hz] = {
                "n": len(ss),
                "best_stage": best,
                "best_oos_pf": str(max(pfs)) if pfs else None,
                "strategies": [s.id for s in ss],
            }
        matrix.append({"agent": a, "name": AGENTS[a].name, "cells": cells})
    sp = gates.split()
    test_reads = db.scalar(
        select(func.count())
        .select_from(adb.StrategyBacktest)
        .where(
            adb.StrategyBacktest.split == "test",
            adb.StrategyBacktest.created_at >= now - timedelta(days=92),
        )
    )
    return {
        "as_of": now.isoformat(),
        "split": {k: [a.isoformat(), b.isoformat()] for k, (a, b) in sp.items()},
        "test_window_reads_quarter": int(test_reads or 0),
        "matrix": matrix,
        "promotion_queue": queue,
        "gates": gates.checklist(),
        "drift": drift,
        "registry_size": len(REGISTRY),
    }
