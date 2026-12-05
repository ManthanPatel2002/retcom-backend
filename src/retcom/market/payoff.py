"""Strategy-builder analytics on top of the expiry payoff: net greeks, probability of profit (POP)
and a margin estimate from the paper engine's own margin model (same code the paper desk blocks).

Each option leg's IV is implied from its entry price and the spot (Black-76 on the forward).
Greeks and POP are model estimates (floats, not money); margin is Decimal rupees."""

from __future__ import annotations

import math
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from retcom_market.sim.margin import MarginLeg, portfolio_margin
from retcom_market.sim.payoff import PayoffLeg, summarize
from retcom_market.sim.pricing import greeks76, implied_vol
from retcom_market.sim.rules import IST
from retcom_market.sim.types import Kind, Product, Side

from retcom.market import chain as CH
from retcom.system.health import rules

RISK_FREE = 0.065


def _years(leg: PayoffLeg, now: datetime) -> float:
    exp = leg.inst.expiry
    if exp is None:
        return 0.0
    return (max((exp - now.astimezone(IST).date()).days, 0) + 0.5) / 365.0


def analytics(legs: list[PayoffLeg], spot: Decimal, now: datetime) -> dict[str, Any]:
    s0 = float(spot)
    net = {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    ivs: list[float] = []
    greeks_ok = True
    for lg in legs:
        sign = 1 if lg.side is Side.BUY else -1
        if lg.inst.kind is Kind.FUT:
            net["delta"] += sign * lg.qty
            continue
        if lg.inst.kind not in (Kind.CE, Kind.PE) or lg.inst.strike is None:
            greeks_ok = False
            continue
        t = _years(lg, now)
        fwd = s0 * math.exp(RISK_FREE * t)
        call = lg.inst.kind is Kind.CE
        iv = implied_vol(float(lg.price), fwd, float(lg.inst.strike), t, RISK_FREE, call)
        if iv is None:
            greeks_ok = False
            continue
        ivs.append(iv)
        g = greeks76(fwd, float(lg.inst.strike), t, iv, RISK_FREE, call)
        for k in net:
            net[k] += sign * lg.qty * float(getattr(g, k))

    years = max((_years(lg, now) for lg in legs), default=0.0)
    sigma = sum(ivs) / len(ivs) if ivs else None
    summ = summarize(legs, spot)
    pop = CH.pop(summ.points, s0, sigma, years, RISK_FREE) if sigma else None

    margin: str | None
    try:
        res = portfolio_margin(
            [
                MarginLeg(
                    lg.inst, lg.qty if lg.side is Side.BUY else -lg.qty, lg.price, Product.NRML
                )
                for lg in legs
            ],
            {lg.inst.underlying: spot for lg in legs},
            rules(),
            now.astimezone(IST).date(),
        )
        premium_paid = sum(
            (
                lg.inst.value(lg.price, lg.qty)
                for lg in legs
                if lg.side is Side.BUY and lg.inst.kind is not Kind.FUT
            ),
            Decimal(0),
        )
        margin = str((res.total + premium_paid).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except (KeyError, ValueError):
        margin = None

    return {
        "net_greeks": {k: round(v, 4 if k in ("delta", "gamma") else 2) for k, v in net.items()}
        if greeks_ok
        else None,
        "pop_pct": pop,
        "iv_used": None if sigma is None else round(sigma * 100, 2),
        "margin_est": margin,
        "margin_note": "Paper-engine estimate (SPAN-like scan + exposure + premium); "
        "broker margin can differ.",
    }
