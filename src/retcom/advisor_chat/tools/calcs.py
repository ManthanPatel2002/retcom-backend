"""Calculator tools: calc_risk_reward, calc_position_size, calc_option_payoff.
The formulas live in ``retcom_market.validation.calc`` so the validator recomputes with the same
code. Tick and lot sizes come from the instrument master, never from the model."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field
from retcom_market.advisor.costs import Segment
from retcom_market.advisor.risk import load_risk_config
from retcom_market.advisor.rules import default_rules
from retcom_market.specialists.inputs import IST
from retcom_market.validation import calc
from sqlalchemy import select

from retcom.advisor_chat.tools import data
from retcom.advisor_chat.tools.base import (
    Tool,
    ToolContext,
    ToolError,
    ToolInput,
    ToolResult,
    register,
)
from retcom.advisor_chat.tools.common import Symbol, inr
from retcom.paper import models as pm

Price = Annotated[Decimal, Field(gt=0, lt=10_000_000, max_digits=14, decimal_places=4)]


class RiskRewardIn(ToolInput):
    symbol: Symbol | None = None  # for the tick size; None = 0.05
    side: Literal["long", "short"]
    entry: Price
    stop: Price
    targets: Annotated[list[Price], Field(min_length=1, max_length=5)]


async def calc_risk_reward(a: RiskRewardIn, ctx: ToolContext) -> ToolResult:
    tick = data.tick_size(ctx.db, a.symbol) if a.symbol else Decimal("0.05")
    rr = calc.risk_reward(a.side, a.entry, a.stop, a.targets, tick)
    return ToolResult(
        tool="calc_risk_reward",
        ok=True,
        as_of=ctx.now,
        sources=["calc:risk_reward"],
        data={
            "side": rr.side,
            "entry": str(rr.entry),
            "stop": str(rr.stop),
            "tick": str(tick),
            "risk_per_unit": str(rr.risk_per_unit),
            "stop_distance_pct": str(rr.risk_pct),
            "r_multiples": [str(r) for r in rr.r_multiples],
            "errors": rr.errors,
            "formula": "R = (target - entry) / (entry - stop), mirrored for short",
        },
    )


class SizeIn(ToolInput):
    symbol: Symbol | None = None
    side: Literal["long", "short"]
    entry: Price
    stop: Price
    product: Literal["delivery", "intraday"] = "delivery"
    capital_inr: Annotated[Decimal | None, Field(gt=0, le=1_000_000_000)] = None
    risk_pct: Annotated[Decimal | None, Field(gt=0, le=5)] = None


async def calc_position_size(a: SizeIn, ctx: ToolContext) -> ToolResult:
    cfg = load_risk_config()
    capital, cap_src = a.capital_inr, "user input"
    if capital is None:
        acc = ctx.db.scalars(
            select(pm.Account)
            .where(pm.Account.owner_user_id == ctx.user_id, pm.Account.active)
            .order_by(pm.Account.created_at)
            .limit(1)
        ).first()
        if acc is None:
            raise ToolError("no_data", "No paper account found; give capital_inr.")
        capital, cap_src = acc.capital, f"paper account {acc.name}"
    seg = Segment.DELIVERY if a.product == "delivery" else Segment.INTRADAY
    risk_pct = a.risk_pct or cfg.risk_per_trade_pct
    try:
        s = calc.position_size(
            capital=capital,
            risk_pct=risk_pct,
            max_position_pct=cfg.max_position_pct,
            side=a.side,
            entry=a.entry,
            stop=a.stop,
            lot_size=1,
            segment=seg,
            rules=default_rules(),
            day=ctx.now.astimezone(IST).date(),
        )
    except ValueError as e:
        raise ToolError("invalid_input", str(e)) from None
    return ToolResult(
        tool="calc_position_size",
        ok=True,
        as_of=ctx.now,
        sources=["calc:position_size", "advisor/defaults/risk.toml", "advisor costs model"],
        data={
            "capital_inr": inr(capital),
            "capital_source": cap_src,
            "risk_pct": str(risk_pct),
            "max_position_pct": str(cfg.max_position_pct),
            "quantity": s.quantity,
            "position_value_inr": str(s.position_value),
            "risk_inr": str(s.risk_inr),
            "costs_inr": str(s.costs_inr),
            "budget_inr": str(s.budget_inr),
            "capped_by": s.capped_by,
            "reason": s.reason,
            "rule": "loss to stop + round-trip costs <= capital x risk%; value <= max position %",
        },
    )


class LegIn(ToolInput):
    kind: Literal["CE", "PE"]
    strike: Price
    side: Literal["buy", "sell"]
    premium: Annotated[Decimal, Field(ge=0, lt=1_000_000, max_digits=12, decimal_places=4)]
    lots: Annotated[int, Field(ge=1, le=50)] = 1


class PayoffIn(ToolInput):
    underlying: Symbol
    legs: Annotated[list[LegIn], Field(min_length=1, max_length=4)]


async def calc_option_payoff(a: PayoffIn, ctx: ToolContext) -> ToolResult:
    lot = data.option_lot_size(ctx.db, a.underlying, ctx.now)
    if lot is None:
        raise ToolError("not_found", f"No live option contracts for {a.underlying}.")
    legs = [calc.OptionLeg(lg.kind, lg.strike, lg.side, lg.premium, lg.lots) for lg in a.legs]
    p = calc.option_payoff(legs, lot)
    return ToolResult(
        tool="calc_option_payoff",
        ok=True,
        as_of=ctx.now,
        sources=["calc:option_payoff", "md.instruments (lot size)"],
        data={
            "underlying": a.underlying,
            "lot_size": lot,
            "net_premium_inr": inr(p.net_premium),
            "max_profit_inr": "unlimited" if p.max_profit is None else inr(p.max_profit),
            "max_loss_inr": "unlimited" if p.max_loss is None else inr(p.max_loss),
            "breakevens": [str(b) for b in p.breakevens],
            "defined_risk": p.max_loss is not None,
            "basis": "payoff at expiry; premiums as given, before charges",
        },
    )


register(
    Tool(
        "calc_risk_reward",
        "Recompute risk per unit, stop distance and R multiples for a "
        "trade idea (prices rounded to the tick).",
        RiskRewardIn,
        calc_risk_reward,
    )
)
register(
    Tool(
        "calc_position_size",
        "Position size from the risk rule (risk % of capital incl. "
        "costs, max position %). Uses the user's paper capital when none is given.",
        SizeIn,
        calc_position_size,
    )
)
register(
    Tool(
        "calc_option_payoff",
        "Expiry payoff of 1-4 option legs: max profit/loss, "
        "breakevens, defined risk or not. Lot size from the instrument master.",
        PayoffIn,
        calc_option_payoff,
    )
)
