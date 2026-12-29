"""Workflow tools over ``retcom_market.analysis`` and ``retcom_market.validation``:
plan_entry, plan_options, compare_symbols, review_portfolio, screen_long_term,
strategy_attribution.

``plan_entry`` validates its own plan: when the verdict does not allow a trade plan (anything but
ok/conditional), the levels are withheld from the tool output, so the model cannot present them."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field
from retcom_market.advisor import db as adb
from retcom_market.advisor.costs import Segment
from retcom_market.advisor.indicators import Bar
from retcom_market.advisor.risk import load_risk_config
from retcom_market.advisor.rules import default_rules
from retcom_market.analysis import attribution, compare, entry_plan, options_plan, portfolio, screen
from retcom_market.hist import db as hdb
from retcom_market.md import db as mdb
from retcom_market.specialists import config as scfg
from retcom_market.specialists import news, options
from retcom_market.specialists.inputs import IST
from retcom_market.specialists.loaders import option_chain
from retcom_market.strategies.data import FUND_FILE
from retcom_market.validation import calc
from retcom_market.validation.engine import validate
from retcom_market.validation.models import (
    EventIn,
    LastBar,
    Preferences,
    QuoteIn,
    SizeIn,
    ValidationInput,
    ValidationResult,
)
from sqlalchemy import select

from retcom.advisor_api import service as adv
from retcom.advisor_chat.tools import data
from retcom.advisor_chat.tools.analysis import AnalysisIn, fundamental_result, technical_result
from retcom.advisor_chat.tools.base import (
    Tool,
    ToolContext,
    ToolError,
    ToolInput,
    ToolResult,
    register,
)
from retcom.advisor_chat.tools.common import Symbol, inr, known_symbol, request
from retcom.paper import models as pm

D = Decimal


def _s(x: Decimal | None) -> str | None:
    return None if x is None else str(x)


def quote_in(q: dict[str, Any] | None) -> QuoteIn | None:
    if q is None:
        return None
    try:
        ts = datetime.fromisoformat(str(q["ts"]))
    except (KeyError, ValueError):
        return None
    if ts.tzinfo is None:
        return None
    return QuoteIn(price=D(q["price"]), live=bool(q["live"]), ts=ts, snapshot_id=q["snapshot_id"])


def _capital(ctx: ToolContext) -> tuple[Decimal | None, str]:
    acc = ctx.db.scalars(
        select(pm.Account)
        .where(pm.Account.owner_user_id == ctx.user_id, pm.Account.active)
        .order_by(pm.Account.created_at)
        .limit(1)
    ).first()
    return (acc.capital, f"paper account {acc.name}") if acc else (None, "none")


def _verdict_out(v: ValidationResult) -> dict[str, Any]:
    return {
        "verdict": v.verdict,
        "reasons": list(v.reasons),
        "failed_checks": [c.id for c in v.checks if not c.passed],
        "contradictions": [c.detail for c in v.contradictions],
        "show_trade_plan": v.show_trade_plan,
        "reward_risk": _s(v.reward_risk),
    }


# ── plan_entry ──────────────────────────────────────────────────────────────────────────────────
async def plan_entry(a: AnalysisIn, ctx: ToolContext) -> ToolResult:
    sym = known_symbol(ctx, a.symbol)
    tech = technical_result(a, ctx)
    q = await data.quote(ctx.db, ctx.redis, sym, ctx.now)
    qi = quote_in(q)
    req = request(ctx, sym, a.horizon)
    ni = data.news(ctx.db, sym, ctx.now, scfg.get().freshness.news_window_hours)
    nres = news.run(req, ni, scfg.get())
    plan = entry_plan.build(sym, a.horizon, tech, qi, nres, tick=data.tick_size(ctx.db, sym))
    ps = data.daily_bars(ctx.db, sym, 10, ctx.now)
    last_bar = (
        LastBar(
            close=ps.bars[-1].close,
            session=ps.bars[-1].ts.astimezone(IST).date(),
            snapshot_id=ps.snapshot_id,
        )
        if ps
        else None
    )
    reg = adv.regime(ctx.db)
    capital, cap_src = _capital(ctx)
    size = None
    if plan.trade_plan is not None and capital is not None:
        tp = plan.trade_plan
        s = calc.position_size(
            capital=capital,
            risk_pct=load_risk_config().risk_per_trade_pct,
            max_position_pct=load_risk_config().max_position_pct,
            side="long",
            entry=tp.entry,
            stop=tp.stop,
            lot_size=1,
            segment=Segment.INTRADAY if a.horizon == "intraday" else Segment.DELIVERY,
            rules=default_rules(),
            day=ctx.now.astimezone(IST).date(),
        )
        size = SizeIn(
            quantity=s.quantity,
            risk_inr=s.risk_inr,
            budget_inr=s.budget_inr,
            position_value_inr=s.position_value,
        )
    v = validate(
        ValidationInput(
            now=ctx.now,
            horizon=a.horizon,
            plan=plan.trade_plan,
            specialists=(tech, nres),
            quote=qi,
            last_bar=last_bar,
            atr=plan.atr,
            adv_inr=plan.adv_inr,
            size=size,
            capital_inr=capital,
            regime=reg["regime"] if reg else None,
            regime_as_of=datetime.fromisoformat(reg["as_of"]) if reg else None,
            events=tuple(
                EventIn(
                    at=e.at,
                    impact=e.impact if e.impact in ("high", "medium", "low") else "low",
                    title=e.title,
                )
                for e in ni.events
            ),
            news_feed_ok=ni.feed_ok,
            preferences=ctx.extras.get("preferences") or Preferences(),
        )
    )
    verdict = _verdict_out(v)
    if plan.status != "plan" and verdict["verdict"] in ("ok", "conditional"):
        # an entry plan was asked for and none could be built: never label that usable
        verdict["verdict"] = "no_suitable_setup"
        verdict["reasons"] = [*plan.reasons, *verdict["reasons"]]
        verdict["failed_checks"].append("plan_built")
    out: dict[str, Any] = {
        "symbol": sym,
        "horizon": a.horizon,
        "status": plan.status,
        "validation": verdict,
        "notes": plan.reasons,
        "atr": _s(plan.atr),
        "atr_pct": _s(plan.atr_pct),
        "adv20_inr": _s(plan.adv_inr),
        "quote_live": qi.live if qi else None,
        "capital_source": cap_src,
    }
    if plan.status == "plan" and v.show_trade_plan:
        out["plan"] = {
            "entry_zone": [str(plan.entry_low), str(plan.entry_high)],
            "stop": _s(plan.stop),
            "stop_method": plan.stop_method,
            "targets": [str(t) for t in plan.targets],
            "target_r": [str(r) for r in plan.target_r],
            "r_multiples": [str(r) for r in v.r_multiples],
            "risk_per_share": _s(plan.risk_per_share),
            "confirmation": plan.confirmation,
            "invalidation": plan.invalidation,
            "catalysts": plan.catalysts,
            "downside": plan.downside,
            "size": None
            if size is None
            else {
                "quantity": size.quantity,
                "risk_inr": inr(size.risk_inr),
                "position_value_inr": inr(size.position_value_inr),
            },
        }
    else:
        out["plan"] = None
    return ToolResult(
        tool="plan_entry",
        ok=True,
        as_of=ctx.now,
        sources=plan.sources,
        snapshot_id=plan.sources[0] if plan.sources else None,
        stale=bool(qi and not qi.live),
        missing=list(tech.missing_data),
        data=out,
    )


# ── plan_options ────────────────────────────────────────────────────────────────────────────────
class OptionsIn(ToolInput):
    underlying: Symbol
    budget_inr: Annotated[Decimal | None, Field(gt=0, le=10_000_000)] = None


async def plan_options(a: OptionsIn, ctx: ToolContext) -> ToolResult:
    capital, src = _capital(ctx)
    if capital is None and a.budget_inr is None:
        raise ToolError("no_data", "No paper account found; give budget_inr.")
    req = request(ctx, a.underlying, "swing")
    res = options.run(req, option_chain(ctx.db, a.underlying, ctx.now), scfg.get())
    prefs = ctx.extras.get("preferences")
    p = options_plan.build(
        a.underlying,
        res,
        capital_inr=capital or a.budget_inr or D(1),
        budget_inr=a.budget_inr,
        fno_allowed=prefs.fno_allowed if prefs is not None else None,
    )
    return ToolResult(
        tool="plan_options",
        ok=True,
        as_of=ctx.now,
        sources=p.sources,
        missing=list(res.missing_data),
        data={
            "underlying": a.underlying,
            "status": p.status,
            "budget_inr": inr(p.budget_inr),
            "budget_source": "user input" if a.budget_inr else f"risk % of {src}",
            "reasons": p.reasons,
            "structures": [
                {
                    "kind": s.kind,
                    "legs": s.legs,
                    "lots": s.lots,
                    "max_loss_per_lot_inr": inr(s.max_loss_per_lot),
                    "max_profit_per_lot_inr": None
                    if s.max_profit_per_lot is None
                    else inr(s.max_profit_per_lot),
                    "breakeven": _s(s.breakeven),
                    "total_max_loss_inr": inr(s.total_max_loss),
                }
                for s in p.structures
            ],
            "rule": "defined risk only; max loss within budget; liquid ATM legs",
        },
    )


# ── compare_symbols ─────────────────────────────────────────────────────────────────────────────
class CompareIn(ToolInput):
    symbols: Annotated[list[Symbol], Field(min_length=2, max_length=4)]
    horizon: Literal["intraday", "swing", "long_term"] = "swing"


async def compare_symbols(a: CompareIn, ctx: ToolContext) -> ToolResult:
    syms = list(dict.fromkeys(a.symbols))
    if len(syms) < 2:
        raise ToolError("invalid_input", "Give at least two different symbols.")
    results = {}
    for s in syms:
        ai = AnalysisIn(symbol=known_symbol(ctx, s), horizon=a.horizon)
        results[s] = [technical_result(ai, ctx), fundamental_result(ai, ctx)]
    c = compare.build(results)
    return ToolResult(
        tool="compare_symbols",
        ok=True,
        as_of=ctx.now,
        sources=c.sources,
        stale=not c.same_session,
        data={
            "symbols": c.symbols,
            "rows": {
                k: {s: _s(v) if isinstance(v, Decimal) else v for s, v in row.items()}
                for k, row in c.rows.items()
            },
            "views": c.views,
            "same_session": c.same_session,
            "sessions": c.sessions,
            "notes": c.notes,
        },
    )


# ── review_portfolio ────────────────────────────────────────────────────────────────────────────
class EmptyIn(ToolInput):
    pass


async def review_portfolio(a: EmptyIn, ctx: ToolContext) -> ToolResult:
    acc, pos = pm.Account, pm.Position
    accounts = ctx.db.scalars(
        select(acc).where(acc.owner_user_id == ctx.user_id, acc.active).limit(20)
    ).all()
    if not accounts:
        raise ToolError("no_data", "You have no paper accounts yet.")
    rows = ctx.db.scalars(
        select(pos).where(pos.account_id.in_([x.id for x in accounts]), pos.qty > 0).limit(200)
    ).all()
    inst = {
        i.token: i
        for i in ctx.db.scalars(
            select(mdb.Instrument).where(mdb.Instrument.token.in_([r.token for r in rows]))
        )
    }
    positions, sources = [], []
    for r in rows:
        i = inst.get(r.token)
        sym = i.underlying if i else r.token
        q = await data.quote(ctx.db, ctx.redis, sym, ctx.now) if i and i.kind == "EQ" else None
        if q:
            sources.append(q["snapshot_id"])
        positions.append(
            portfolio.PositionIn(sym, int(r.qty), r.avg_price, D(q["price"]) if q else None)
        )
    capital = sum((x.capital for x in accounts), D(0))
    realized = sum(
        (
            r.realized - r.charges
            for r in ctx.db.scalars(select(pos).where(pos.account_id.in_([x.id for x in accounts])))
        ),
        D(0),
    )
    rv = portfolio.review(positions, capital, realized_pnl_inr=realized)
    return ToolResult(
        tool="review_portfolio",
        ok=True,
        as_of=ctx.now,
        sources=["paper.positions", *dict.fromkeys(sources)],
        missing=["sector per position (not stored)", "stops for manual paper positions"]
        if positions
        else [],
        data={
            "capital_inr": inr(rv.capital_inr),
            "invested_inr": inr(rv.invested_inr),
            "cash_inr": inr(rv.cash_inr),
            "unrealized_pnl_inr": inr(rv.unrealized_pnl_inr),
            "weights_pct": {k: str(v) for k, v in rv.weights_pct.items()},
            "hhi": _s(rv.hhi),
            "effective_positions": _s(rv.effective_positions),
            "open_risk_inr": inr(rv.open_risk_inr),
            "flags": rv.flags,
            "unpriced": rv.unpriced,
            "no_stop": rv.no_stop,
            "note": "Paper portfolio; not real money.",
        },
    )


# ── screen_long_term ────────────────────────────────────────────────────────────────────────────
class ScreenIn(ToolInput):
    top_n: Annotated[int, Field(ge=1, le=20)] = 10


def _screen_sync(ctx: ToolContext, top_n: int) -> ToolResult:
    if ctx.md_data_dir is None or not (ctx.md_data_dir / FUND_FILE).is_file():
        raise ToolError("no_data", "The fundamentals history file is not available.")
    rows, digest = data._fund_file(
        str(ctx.md_data_dir / FUND_FILE), (ctx.md_data_dir / FUND_FILE).stat().st_mtime_ns
    )
    syms = sorted(rows)[:400]
    s = hdb.Security
    secs = {
        r.security_id: r.symbol
        for r in ctx.db.scalars(select(s).where(s.symbol.in_(syms), s.exchange == "NSE", s.active))
    }
    c = hdb.Candle1d
    since = ctx.now - timedelta(days=420)
    bars: dict[str, list[Any]] = {}
    for r in ctx.db.execute(
        select(c.security_id, c.ts, c.open_p, c.high_p, c.low_p, c.close_p, c.volume)
        .where(c.security_id.in_(list(secs)), c.ts >= since, c.ts <= ctx.now)
        .order_by(c.security_id, c.ts)
        .limit(200_000)
    ):
        bars.setdefault(secs[r.security_id], []).append(
            Bar(
                r.ts,
                D(r.open_p) / 100,
                D(r.high_p) / 100,
                D(r.low_p) / 100,
                D(r.close_p) / 100,
                int(r.volume),
            )
        )
    idx = data.index_bars(ctx.db, "Nifty 50", 420, ctx.now)
    today = ctx.now.astimezone(IST).date()
    fund_ref = f"fund:{digest}"
    res = screen.run(
        {k: rows[k] for k in syms},
        bars,
        idx.bars if idx else None,
        today,
        sources={k: [fund_ref, f"bars1d:{k}"] for k in syms},
    )

    def cand(x: screen.Candidate) -> dict[str, Any]:
        return {
            "symbol": x.symbol,
            "score": _s(x.score),
            "coverage": _s(x.coverage),
            "quality": f"{x.quality[0]}/{x.quality[1]} known pts",
            "valuation": f"{x.valuation[0]}/{x.valuation[1]} known pts",
            "period_end": x.period_end,
            "metrics": {k: _s(v) for k, v in x.metrics.items() if v is not None},
            "failed_rules": [r.id for r in x.rules if r.status == "fail"],
            "success_conditions": x.success_conditions,
            "failure_conditions": x.failure_conditions,
            "scenarios": x.scenarios,
        }

    return ToolResult(
        tool="screen_long_term",
        ok=True,
        as_of=ctx.now,
        sources=[fund_ref, "hist.candles_1d"],
        missing=list(res.not_checked),
        data={
            "as_of": today.isoformat(),
            "universe": res.universe,
            "ranked": [cand(x) for x in res.ranked[:top_n]],
            "unranked_low_coverage": len(res.unranked),
            "excluded": [{"symbol": x.symbol, "by": x.excluded_by} for x in res.excluded][:30],
            "caveats": list(res.caveats),
            "method": "knowledge/03-fundamental-analysis/screening-checklist.md",
        },
    )


async def screen_long_term(a: ScreenIn, ctx: ToolContext) -> ToolResult:
    return await asyncio.to_thread(_screen_sync, ctx, a.top_n)


# ── strategy_attribution ────────────────────────────────────────────────────────────────────────
class AttributionIn(ToolInput):
    strategy_id: Annotated[str, Field(pattern=r"^[a-z0-9_]{2,40}$")]


async def strategy_attribution(a: AttributionIn, ctx: ToolContext) -> ToolResult:
    rec, pt, sv = adb.Recommendation, adb.PaperTrade, adb.StrategyVersion
    v = ctx.db.scalars(
        select(sv).where(sv.strategy_id == a.strategy_id).order_by(sv.version.desc()).limit(1)
    ).first()
    if v is None:
        raise ToolError("not_found", f"No strategy {a.strategy_id} in the registry.")
    outs = []
    for r, t in ctx.db.execute(
        select(rec, pt)
        .join(pt, pt.rec_id == rec.id)
        .where(
            rec.strategy_id == a.strategy_id,
            pt.net_pnl.is_not(None),
            pt.r_multiple.is_not(None),
            pt.exit_at.is_not(None),
        )
        .limit(5000)
    ).all():
        if t.net_pnl is None or t.r_multiple is None or t.exit_at is None:
            continue
        regime = (r.record or {}).get("regime")
        outs.append(
            attribution.TradeOutcome(
                net_pnl=t.net_pnl,
                r_multiple=t.r_multiple,
                exit_at=t.exit_at,
                charges=D(str((t.charges or {}).get("total", "0"))),
                regime=regime.get("trend") if isinstance(regime, dict) else None,
            )
        )
    at = attribution.attribute(a.strategy_id, outs, (v.metrics or {}).get("out_of_sample"))
    return ToolResult(
        tool="strategy_attribution",
        ok=True,
        as_of=ctx.now,
        sources=[f"strategy:{a.strategy_id}:v{v.version}", "advisor.paper_trades"],
        data={
            "strategy_id": a.strategy_id,
            "version": v.version,
            "status": v.status,
            "paper": at.paper,
            "win_rate_ci95_pct": [str(x) for x in at.win_rate_ci95_pct]
            if at.win_rate_ci95_pct
            else None,
            "backtest_oos": at.backtest,
            "verdict": at.verdict,
            "expectancy_gap_r": _s(at.expectancy_gap_r),
            "cost_drag_pct": _s(at.cost_drag_pct),
            "max_consecutive_losses": at.max_consecutive_losses,
            "by_regime": at.by_regime,
            "notes": at.notes,
        },
    )


register(
    Tool(
        "plan_entry",
        "Entry plan for a long idea (entry zone, stop, R-multiple targets, "
        "size) built from the technical specialist and checked by the validation engine. "
        "Levels are withheld when the verdict does not allow a plan.",
        AnalysisIn,
        plan_entry,
        timeout_s=20,
    )
)
register(
    Tool(
        "plan_options",
        "Defined-risk option structures (debit spreads) whose max loss fits "
        "the risk budget, from the latest stored chain.",
        OptionsIn,
        plan_options,
    )
)
register(
    Tool(
        "compare_symbols",
        "Compare 2-4 NSE stocks side by side (technical and fundamental "
        "facts, views), on the same session.",
        CompareIn,
        compare_symbols,
        timeout_s=25,
    )
)
register(
    Tool(
        "review_portfolio",
        "Review the user's paper portfolio: weights, concentration, "
        "open risk, flags vs the risk caps.",
        EmptyIn,
        review_portfolio,
    )
)
register(
    Tool(
        "screen_long_term",
        "Long-term quality/valuation screen (knowledge screening "
        "checklist) over the fundamentals universe. A research shortlist, not a forecast.",
        ScreenIn,
        screen_long_term,
        timeout_s=45,
    )
)
register(
    Tool(
        "strategy_attribution",
        "Paper results vs backtest for one strategy: expectancy "
        "interval, win-rate interval, cost drag, losing streaks, by regime.",
        AttributionIn,
        strategy_attribution,
    )
)
