"""Read-side of the Financial Advisor for the UI: turns ``advisor`` schema rows into API payloads.

Honesty rules: confidence is a ranking score (never a probability); losing trades are counted;
missing inputs and vetoes are returned, not hidden. Money is Decimal, returned as strings."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from retcom_market.advisor import calibration, store
from retcom_market.advisor import db as adb
from retcom_market.advisor import perf as pf
from retcom_market.advisor.risk import RiskConfig, load_risk_config
from retcom_market.md import db as mdb
from sqlalchemy import and_, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

OPEN = store.OPEN
STYLES = ("intraday", "swing", "long_term", "options")
STYLE_LABEL = {
    "intraday": "Intraday",
    "swing": "Swing",
    "long_term": "Long-term",
    "options": "Options",
}
STYLE_BLURB = {
    "intraday": "Setups for the next session, closed before 3:15 PM.",
    "swing": "Holding period 3–15 trading days.",
    "long_term": "Quality businesses at sensible prices, held for years.",
    "options": "Defined-risk option structures only; max loss known at entry.",
}
# Which advisor agent feeds which factor bar in the details panel.
FACTOR_AGENTS = (
    ("Technical structure", ("technical-analyst",)),
    ("Fundamentals", ("fundamental-analyst",)),
    ("News & sentiment", ("news-events",)),
    ("Options / FII flow", ("options-analyst", "money-flows")),
)
Q2 = Decimal("0.01")


def d2(x: Decimal | None) -> str | None:
    return None if x is None else str(Decimal(x).quantize(Q2, ROUND_HALF_UP))


def style_of(r: adb.Recommendation) -> str:
    """UI style tab: options segment wins, weekly-expiry is options, else the timeframe."""
    if r.segment == "options" or r.timeframe == "weekly_expiry":
        return "options"
    return r.timeframe if r.timeframe in STYLES else "swing"


def is_live(r: adb.Recommendation, now: datetime) -> bool:
    return r.status in OPEN and r.valid_until.astimezone(UTC) > now


CARD_SCHEMA_VERSION = "rec-card.v1"
REGIME_KEYS = ("snapshot_id", "source", "as_of", "age_s")
PROVENANCE_KEYS = (
    "pipeline",
    "source",
    "correlation_id",
    "decision_id",
    "data_as_of",
    "sim_version",
    "rules_version",
)


def card(
    r: adb.Recommendation, now: datetime, extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    rec = r.record or {}
    cand = rec.get("candidate", {})
    inst = cand.get("instrument", {})
    reasons = rec.get("reasons", {})
    why = next(
        (b for k in ("technical", "fundamental", "news", "flows") for b in reasons.get(k, [])),
        "",
    )
    comp = rec.get("computed", {})
    lc = comp.get("lifecycle") or {}
    prov = comp.get("provenance") or {}
    reg = comp.get("regime_provenance")
    validation = "validated" if lc.get("validation") == "validated" else "unvalidated"
    return {
        "id": r.id,
        "run_id": r.run_id,
        "created_at": r.created_at.isoformat(),
        "valid_until": r.valid_until.isoformat(),
        "live": is_live(r, now),
        "status": r.status,
        "style": style_of(r),
        "timeframe": r.timeframe,
        "strategy_id": r.strategy_id,
        "strategy_version": r.strategy_version,
        # 'validated' only if the strategy version was approved (gates passed) when published
        "validation": validation,
        "agent": r.agent or None,
        "horizon": r.horizon or None,
        "book": "leader" if r.published else "agent",
        "decision_id": r.decision_id,
        "symbol": r.symbol,
        "exchange": r.exchange,
        "segment": r.segment,
        "sector": inst.get("sector", "unknown"),
        "option": {
            "expiry": inst.get("expiry"),
            "strike": inst.get("strike"),
            "type": inst.get("option_type"),
        }
        if r.segment == "options"
        else None,
        "side": r.side.upper(),
        "entry_type": r.entry_type,
        "entry": str(r.entry),
        "stop_loss": str(r.stop_loss),
        "targets": r.targets,
        "quantity": r.quantity,
        "lots": r.lots,
        "lot_size": r.lot_size,
        "risk_inr": d2(r.risk_inr),
        "risk_pct": str(r.risk_pct),
        "reward_risk": d2(r.reward_risk),
        "costs_est_inr": d2(r.costs_est_inr),
        "confidence": str(Decimal(r.confidence_score).quantize(Decimal(1), ROUND_HALF_UP)),
        "confidence_band": r.confidence_band,
        "confidence_note": comp.get("confidence", {}).get(
            "note", "Ranks ideas; NOT a probability of profit."
        ),
        "why": why,
        "phase": r.phase,
        "currency": "INR",
        # contract rec-card.v1 (docs/CONTRACTS.md): explicit blocks, null for older records
        "schema_version": CARD_SCHEMA_VERSION,
        "record_schema_version": rec.get("schema_version"),
        "instrument_id": prov.get("instrument_id"),
        "lifecycle": {"status": lc.get("status"), "validation": validation},
        "risk": {
            "verdict": comp.get("verdict"),
            "reasons": [str(x) for x in comp.get("risk_reasons", [])],
        },
        "provenance": {k: prov.get(k) for k in PROVENANCE_KEYS},
        "regime_snapshot": {k: reg[k] for k in REGIME_KEYS} if reg else None,
        "evidence_note": None if validation == "validated" else calibration.INSUFFICIENT,
        **(extra if extra is not None else _no_extras()),
    }


def _no_extras() -> dict[str, Any]:
    return {"opportunity": None, "votes": [], "calibration": None}


def _cal_out(band: str, rep: adb.CalibrationReport | None) -> dict[str, Any] | None:
    if band not in calibration.BANDS:
        return None
    if rep is None:
        return {"status": "none", "band": band, "n": 0, "win_rate": None, "ci_low": None,
                "ci_high": None, "as_of": None,
                "note": "No calibration report yet: no closed paper trades analysed."}  # fmt: skip
    row = next((b for b in rep.bands if b.get("band") == band), None) or {"n": 0, "wins": 0}
    n, ok = int(row.get("n", 0)), row.get("status") == "calibrated"
    if ok:
        note = (f"{n} closed paper trades in the {band} band: {row.get('wins', 0)} made money "
                f"after costs (95% interval {row['ci_low']}-{row['ci_high']}). A past paper "
                "result, not a probability of profit.")  # fmt: skip
    else:
        note = (f"Uncalibrated: {n} closed paper trades in the {band} band "
                f"(need {calibration.MIN_N}).")  # fmt: skip
    return {
        "status": "calibrated" if ok else "uncalibrated", "band": band, "n": n,
        "win_rate": row.get("win_rate") if ok else None,
        "ci_low": row.get("ci_low") if ok else None,
        "ci_high": row.get("ci_high") if ok else None,
        "as_of": rep.created_at.isoformat(), "note": note,
    }  # fmt: skip


def card_extras(db: Session, rows: Sequence[adb.Recommendation]) -> dict[str, dict[str, Any]]:
    """Opportunity link, consensus votes and band calibration for many cards in 3 queries. A
    database without the Phase 3/6 tables answers with the empty defaults."""
    if not rows:
        return {}
    ids = [r.id for r in rows]
    dids = [r.decision_id for r in rows if r.decision_id]
    opps: dict[str, dict[str, str]] = {}
    votes: dict[str, list[dict[str, str]]] = {}
    rep: adb.CalibrationReport | None = None
    try:
        o = adb.Opportunity
        for rid, oid, st in db.execute(
            select(o.rec_id, o.id, o.state).where(o.rec_id.in_(ids))
        ).all():
            if rid:
                opps[rid] = {"id": oid, "state": st}
        rep = calibration.latest(db)
    except SQLAlchemyError:
        db.rollback()
    if dids:
        d = adb.Decision
        for did, vs in db.execute(select(d.id, d.votes).where(d.id.in_(dids))).all():
            votes[did] = [
                {k: str(v.get(k, "")) for k in ("agent", "signed", "weight", "source")}
                for v in (vs or []) if isinstance(v, dict)
            ]  # fmt: skip
    return {
        r.id: {
            "opportunity": opps.get(r.id),
            "votes": votes.get(r.decision_id or "", []),
            "calibration": _cal_out(r.confidence_band, rep),
        }
        for r in rows
    }


def list_recs(
    db: Session,
    now: datetime,
    style: str | None,
    live_only: bool,
    limit: int,
    agent: str | None = None,
    book: str = "leader",
) -> list[dict[str, Any]]:
    """``book``: leader (published recommendations, default), agent (agents' own paper books
    only) or all. ``agent`` filters by owner agent id (validated by the router)."""
    q = select(adb.Recommendation).order_by(
        adb.Recommendation.confidence_score.desc(), adb.Recommendation.created_at.desc()
    )
    if book != "all":
        q = q.where(adb.Recommendation.published.is_(book == "leader"))
    if agent:
        q = q.where(adb.Recommendation.agent == agent)
    if live_only:
        q = q.where(adb.Recommendation.status.in_(OPEN), adb.Recommendation.valid_until > now)
    rows = db.scalars(q.limit(500)).all()
    extras = card_extras(db, rows)
    out = [card(r, now, extras.get(r.id)) for r in rows]
    if style:
        out = [c for c in out if c["style"] == style]
    return out[:limit]


def latest_run(db: Session) -> adb.Run | None:
    return db.scalars(select(adb.Run).order_by(adb.Run.started_at.desc()).limit(1)).first()


def run_out(r: adb.Run | None) -> dict[str, Any] | None:
    if r is None:
        return None
    return {
        "id": r.id,
        "type": r.type,
        "status": r.status,
        "started_at": r.started_at.isoformat(),
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "notes": r.notes,
    }


def summary(db: Session, now: datetime) -> dict[str, Any]:
    live = list_recs(db, now, None, True, 500)
    counts = {s: sum(1 for c in live if c["style"] == s) for s in STYLES}
    vetoes_24h = len(
        db.scalars(select(adb.Veto.id).where(adb.Veto.created_at > now - timedelta(days=1))).all()
    )
    return {
        "open_total": len(live),
        "by_style": [
            {"key": s, "label": STYLE_LABEL[s], "blurb": STYLE_BLURB[s], "count": counts[s]}
            for s in STYLES
        ],
        "vetoed_24h": vetoes_24h,
        "last_run": run_out(latest_run(db)),
    }


def _views_for(db: Session, r: adb.Recommendation) -> list[adb.AgentViewRow]:
    sym = r.symbol.upper()
    return list(
        db.scalars(
            select(adb.AgentViewRow).where(
                adb.AgentViewRow.run_id == r.run_id, adb.AgentViewRow.instrument.ilike(f"%{sym}%")
            )
        ).all()
    )


def factors(
    record: dict[str, Any], views: list[adb.AgentViewRow], side: str
) -> list[dict[str, Any]]:
    """Factor bars from the agents' votes/views for this idea. Score = strength x 100 when the
    agent agrees with the trade side, 0 when it disagrees; no view = ``missing`` (shown)."""
    want = "bull" if side.lower() == "buy" else "bear"
    votes = {v["agent"]: v for v in record.get("votes", [])}
    for v in views:
        votes.setdefault(v.agent, {"agent": v.agent, "bias": v.bias, "strength": str(v.strength)})
    out: list[dict[str, Any]] = []
    for label, agents in FACTOR_AGENTS:
        got = [votes[a] for a in agents if a in votes]
        if not got:
            out.append({"label": label, "status": "missing", "score": None, "agents": list(agents)})
            continue
        scores = []
        for g in got:
            st = Decimal(str(g.get("strength", "0")))
            scores.append(st * 100 if g.get("bias") == want else Decimal(0))
        score = (sum(scores, Decimal(0)) / len(scores)).quantize(Decimal(1), ROUND_HALF_UP)
        out.append(
            {
                "label": label,
                "status": "ok",
                "score": int(score),
                "agents": [g["agent"] for g in got],
                "biases": [g.get("bias") for g in got],
            }
        )
    return out


def missing_inputs(db: Session, run_id: str) -> list[str]:
    reps = db.scalars(select(adb.AgentReportRow).where(adb.AgentReportRow.run_id == run_id)).all()
    seen: list[str] = []
    for rep in reps:
        for m in rep.report.get("missing_data", []):
            if m not in seen:
                seen.append(str(m))
    return seen


DQ_CATEGORIES = ("bars_1d", "fundamentals")


def data_quality(db: Session, symbol: str, run_id: str) -> dict[str, Any]:
    """What the record was built on: stored coverage for the symbol (history depth, fundamentals)
    and the inputs the run's agents marked stale. Facts only; nothing is scored here. A missing
    coverage table (DB not migrated) reads as "not measured", never as an error."""
    coverage: dict[str, Any] = {c: None for c in DQ_CATEGORIES}
    try:
        rows = db.scalars(
            select(mdb.DataCoverage).where(
                mdb.DataCoverage.symbol == symbol, mdb.DataCoverage.category.in_(DQ_CATEGORIES)
            )
        ).all()
    except SQLAlchemyError:
        db.rollback()
        rows = []
    for c in sorted(rows, key=lambda x: x.rows):  # several sources: keep the deepest
        coverage[c.category] = {
            "status": c.status,
            "years": None if c.years is None else str(c.years),
            "first_date": c.first_date.isoformat() if c.first_date else None,
            "last_date": c.last_date.isoformat() if c.last_date else None,
            "gaps": c.gaps,
            "source": c.source,
            "refreshed_at": c.refreshed_at.isoformat(),
        }
    stale: list[str] = []
    reps = db.scalars(select(adb.AgentReportRow).where(adb.AgentReportRow.run_id == run_id)).all()
    for rep in reps:
        fresh = rep.report.get("data_freshness") or {}
        for name, f in sorted(fresh.items()) if isinstance(fresh, dict) else ():
            if isinstance(f, dict) and f.get("ok") is False and name not in stale:
                stale.append(str(name))
    return {"coverage": coverage, "stale_inputs": stale}


def detail(db: Session, rid: str, now: datetime) -> dict[str, Any] | None:
    r = db.get(adb.Recommendation, rid)
    if r is None:
        return None
    rec = r.record or {}
    comp = rec.get("computed", {})
    trade = db.get(adb.PaperTrade, rid)
    events = db.scalars(
        select(adb.RecEvent).where(adb.RecEvent.rec_id == rid).order_by(adb.RecEvent.at)
    ).all()
    reasons = rec.get("reasons", {})
    headline = rec.get("invalidation", {}).get("text", "")
    return {
        **card(r, now, card_extras(db, [r]).get(r.id)),
        "headline": (reasons.get("technical") or reasons.get("fundamental") or [headline])[0],
        "reasons": reasons,
        "factors": factors(rec, _views_for(db, r), r.side),
        "risk_check": {
            "verdict": comp.get("verdict"),
            "reasons": comp.get("risk_reasons", []),
            "risk_inr": d2(r.risk_inr),
            "risk_pct": str(r.risk_pct),
            "event_mode": comp.get("event_mode"),
        },
        "confidence_parts": comp.get("confidence", {}).get("parts", {}),
        "evidence": comp.get("evidence", {}),
        "invalidation": rec.get("invalidation"),
        "news_check": rec.get("news_check"),
        "events_in_window": rec.get("events_in_window", []),
        "regime": rec.get("regime", {}),
        "knowledge_used": rec.get("knowledge_used", []),
        "missing_inputs": missing_inputs(db, r.run_id),
        "data_quality": data_quality(db, r.symbol, r.run_id),
        "lifecycle": [
            {
                "at": e.at.isoformat(),
                "event": e.event,
                "price": None if e.price is None else str(e.price),
                "quantity": e.quantity,
                "note": e.note,
            }
            for e in events
        ],
        "outcome": None
        if trade is None or trade.net_pnl is None
        else {
            "net_pnl": d2(trade.net_pnl),
            "r_multiple": d2(trade.r_multiple),
            "exit_reason": trade.exit_reason,
            "exit_at": trade.exit_at.isoformat() if trade.exit_at else None,
        },
    }


def activity(db: Session, limit: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    ev = db.execute(
        select(adb.RecEvent, adb.Recommendation.symbol, adb.Recommendation.side)
        .join(adb.Recommendation, adb.Recommendation.id == adb.RecEvent.rec_id)
        .order_by(adb.RecEvent.at.desc())
        .limit(limit)
    ).all()
    for e, sym, side in ev:
        items.append(
            {
                "at": e.at.isoformat(),
                "kind": "rec_" + e.event,
                "symbol": sym,
                "side": side.upper(),
                "rec_id": e.rec_id,
                "price": None if e.price is None else str(e.price),
                "text": e.note or e.event.replace("_", " "),
            }
        )
    for t in db.scalars(
        select(adb.PaperTrade)
        .where(adb.PaperTrade.exit_at.is_not(None))
        .order_by(adb.PaperTrade.exit_at.desc())
        .limit(limit)
    ).all():
        rec = db.get(adb.Recommendation, t.rec_id)
        assert t.exit_at is not None
        items.append(
            {
                "at": t.exit_at.isoformat(),
                "kind": "paper_closed",
                "symbol": rec.symbol if rec else "",
                "rec_id": t.rec_id,
                "net_pnl": d2(t.net_pnl),
                "text": f"Closed paper trade ({t.exit_reason or 'exit'})",
            }
        )
    for v in db.scalars(select(adb.Veto).order_by(adb.Veto.created_at.desc()).limit(limit)).all():
        items.append(
            {
                "at": v.created_at.isoformat(),
                "kind": "veto",
                "symbol": v.symbol,
                "text": "Risk guard blocked: " + ", ".join(v.reasons[:3]),
            }
        )
    for c in db.scalars(select(adb.Change).order_by(adb.Change.created_at.desc()).limit(limit)):
        items.append(
            {
                "at": c.created_at.isoformat(),
                "kind": "change_" + c.status,
                "target": c.target,
                "change_id": c.id,
                "text": c.hypothesis[:200],
            }
        )
    for run in db.scalars(select(adb.Run).order_by(adb.Run.started_at.desc()).limit(limit)):
        items.append(
            {
                "at": (run.finished_at or run.started_at).isoformat(),
                "kind": "run_" + run.status,
                "text": f"{run.type} run {run.status}",
                "run_id": run.id,
            }
        )
    items.sort(key=lambda x: x["at"], reverse=True)
    return items[:limit]


def performance(db: Session, now: datetime, window_days: int | None) -> dict[str, Any]:
    where = None
    if window_days is not None:
        where = and_(adb.PaperTrade.exit_at > now - timedelta(days=window_days))
    outs = store.closed_outcomes(db, where)
    rows = db.execute(
        select(adb.Recommendation.agent, adb.PaperTrade.net_pnl, adb.PaperTrade.r_multiple)
        .join(adb.PaperTrade, adb.PaperTrade.rec_id == adb.Recommendation.id)
        .where(
            adb.PaperTrade.net_pnl.is_not(None),
            adb.PaperTrade.r_multiple.is_not(None),
            adb.Recommendation.agent != "",
            *([where] if where is not None else []),
        )
    ).all()
    by_agent = pf.by_group(
        [pf.Outcome(a, n, rr) for a, n, rr in rows if n is not None and rr is not None]
    )
    return {
        "window_days": window_days,
        "overall": pf.metrics(outs).as_dict(),
        "by_strategy": {k: m.as_dict() for k, m in pf.by_group(outs).items()},
        "by_agent": {k: m.as_dict() for k, m in by_agent.items()},
        "note": f"Sample is small until {pf.MIN_SAMPLE} closed trades; win rate alone means little.",
    }


@dataclass(frozen=True)
class RiskToday:
    cap_inr: Decimal
    realised_loss_inr: Decimal
    open_risk_inr: Decimal
    used_pct: Decimal
    equity_inr: Decimal


def risk_today_calc(
    cfg: RiskConfig, equity: Decimal, day_pnl: Decimal, open_risk: Decimal
) -> RiskToday:
    """Daily cap = daily_loss_stop_pct of equity. Used = today's realised loss + open risk to
    stops, as a % of the cap (can exceed 100 when open risk is larger than what is left)."""
    cap = (cfg.daily_loss_stop_pct / 100 * equity).quantize(Q2, ROUND_HALF_UP)
    loss = -day_pnl if day_pnl < 0 else Decimal(0)
    used = Decimal(0) if cap <= 0 else ((loss + open_risk) / cap * 100).quantize(Decimal("0.1"))
    return RiskToday(cap, loss, open_risk, used, equity)


def risk_today(db: Session, now: datetime) -> dict[str, Any]:
    cfg = load_risk_config()
    st = store.portfolio_state(db, cfg, now)
    open_risk = sum((o.risk_inr for o in st.open_positions), Decimal(0))
    rt = risk_today_calc(cfg, st.equity_inr, st.day_pnl_inr, open_risk)
    return {
        "currency": "INR",
        "daily_cap_inr": d2(rt.cap_inr),
        "daily_cap_pct": str(cfg.daily_loss_stop_pct),
        "realised_loss_today_inr": d2(rt.realised_loss_inr),
        "open_risk_inr": d2(rt.open_risk_inr),
        "used_pct": str(rt.used_pct),
        "equity_inr": d2(rt.equity_inr),
        "capital_inr": d2(cfg.capital_inr),
        "open_positions": len(st.open_positions),
        "phase": cfg.phase,
        "risk_per_trade_pct": str(cfg.risk_per_trade_pct),
    }


def overlays(db: Session, symbol: str, now: datetime) -> dict[str, Any]:
    recs = db.scalars(
        select(adb.Recommendation)
        .where(adb.Recommendation.symbol == symbol.upper())
        .order_by(adb.Recommendation.created_at.desc())
        .limit(20)
    ).all()
    markers = []
    for r in recs:
        for e in db.scalars(select(adb.RecEvent).where(adb.RecEvent.rec_id == r.id)).all():
            markers.append(
                {
                    "at": e.at.isoformat(),
                    "event": e.event,
                    "side": r.side.upper(),
                    "price": None if e.price is None else str(e.price),
                    "confidence": str(Decimal(r.confidence_score).quantize(Decimal(1))),
                    "rec_id": r.id,
                }
            )
    levels = [
        {
            "rec_id": r.id,
            "side": r.side.upper(),
            "entry": str(r.entry),
            "stop_loss": str(r.stop_loss),
            "targets": [t["price"] for t in r.targets],
            "live": is_live(r, now),
        }
        for r in recs
        if is_live(r, now)
    ]
    return {"symbol": symbol.upper(), "markers": markers, "levels": levels}


def regime(db: Session) -> dict[str, Any] | None:
    snap = store.latest_snapshot(db, "regime")
    if snap is None:
        return None
    return {
        "as_of": snap.as_of.isoformat(),
        "source": snap.source,
        "run_id": snap.run_id,
        "regime": snap.payload,
    }


def vetoes(db: Session, limit: int) -> list[dict[str, Any]]:
    return [
        {
            "at": v.created_at.isoformat(),
            "symbol": v.symbol,
            "strategy_id": v.strategy_id,
            "reasons": v.reasons,
            "run_id": v.run_id,
        }
        for v in db.scalars(select(adb.Veto).order_by(adb.Veto.created_at.desc()).limit(limit))
    ]


def calibration_reports(db: Session) -> dict[str, Any]:
    c = adb.CalibrationReport
    try:
        newest = select(c.scope, func.max(c.id).label("mid")).group_by(c.scope).subquery()
        rows = db.scalars(select(c).join(newest, c.id == newest.c.mid).order_by(c.scope)).all()
    except SQLAlchemyError:
        db.rollback()
        return {"available": False, "min_n": calibration.MIN_N, "items": []}
    return {
        "available": True,
        "min_n": calibration.MIN_N,
        "items": [
            {"scope": r.scope, "created_at": r.created_at.isoformat(), "source": r.source,
             "n": r.n, "wins": r.wins, "status": r.status, "bands": r.bands, "note": r.note}
            for r in rows
        ],
    }  # fmt: skip
