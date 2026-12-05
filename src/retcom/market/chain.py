"""Option-chain analytics for the chain page and strategy builder.

Formulas follow knowledge/14-derivatives/oi-and-option-chain-analysis.md and implied-volatility.md:
- PCR_OI = sum put OI / sum call OI; PCR_volume likewise (over the strikes shown).
- Max pain = strike where total option-buyer payoff at expiry is smallest. [Opinion / weak
  evidence] only expiry-day context; flagged "near" when |spot - max_pain| / spot < 1%.
- OI walls (largest call / put OI strike) are [Opinion] resistance / support context.
- IV rank and IV percentile over the last 252 daily ATM IVs; percentile is preferred for rules.
  [Strategy] we show them only with >= 60 days of our own history, else "insufficient history".
- Probability of profit (POP): lognormal at expiry with the ATM IV. A model estimate, not a fact.

OI/volume are counts; IV, greeks and probabilities are floats (not money). Money stays Decimal."""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

MIN_IV_DAYS = 60
IV_WINDOW = 252
MAX_PAIN_NEAR_PCT = Decimal(1)
Q2 = Decimal("0.01")


def _ratio(num: int, den: int) -> str | None:
    if den <= 0:
        return None
    return str((Decimal(num) / Decimal(den)).quantize(Q2, rounding=ROUND_HALF_UP))


def max_pain(oi: Sequence[tuple[Decimal, int, int]]) -> Decimal | None:
    """``oi`` = (strike, call_oi, put_oi). Strike K minimising sum of buyer payoffs at expiry K."""
    strikes = [k for k, _, _ in oi]
    if not strikes or all(c == 0 and p == 0 for _, c, p in oi):
        return None
    best: tuple[Decimal, Decimal] | None = None
    for k in strikes:
        pain = sum(
            (
                Decimal(c) * max(k - s, Decimal(0)) + Decimal(p) * max(s - k, Decimal(0))
                for s, c, p in oi
            ),
            Decimal(0),
        )
        if best is None or pain < best[1]:
            best = (k, pain)
    return None if best is None else best[0]


def summary(rows: list[dict[str, Any]], spot: Decimal | None) -> dict[str, Any]:
    """Chain summary from the rows the chain endpoint returns."""
    oi: list[tuple[Decimal, int, int]] = []
    ce_oi = pe_oi = ce_v = pe_v = 0
    for r in rows:
        ce, pe = r.get("CE") or {}, r.get("PE") or {}
        c, p = int(ce.get("oi") or 0), int(pe.get("oi") or 0)
        oi.append((Decimal(r["strike"]), c, p))
        ce_oi, pe_oi = ce_oi + c, pe_oi + p
        ce_v, pe_v = ce_v + int(ce.get("volume") or 0), pe_v + int(pe.get("volume") or 0)
    mp = max_pain(oi)
    atm = min(oi, key=lambda x: abs(x[0] - spot))[0] if spot is not None and oi else None
    atm_iv = None
    if atm is not None:
        row = next(r for r in rows if Decimal(r["strike"]) == atm)
        ivs = [c["iv"] for c in (row.get("CE"), row.get("PE")) if c and c.get("iv") is not None]
        atm_iv = round(sum(ivs) / len(ivs), 2) if ivs else None
    call_wall = max(oi, key=lambda x: x[1]) if ce_oi else None
    put_wall = max(oi, key=lambda x: x[2]) if pe_oi else None
    dist = None
    if mp is not None and spot:
        dist = ((mp - spot) / spot * 100).quantize(Q2, rounding=ROUND_HALF_UP)
    return {
        "strikes_used": len(oi),
        "total_ce_oi": ce_oi,
        "total_pe_oi": pe_oi,
        "pcr_oi": _ratio(pe_oi, ce_oi),
        "pcr_volume": _ratio(pe_v, ce_v),
        "max_pain": None if mp is None else str(mp),
        "max_pain_distance_pct": None if dist is None else str(dist),
        "max_pain_near": dist is not None and abs(dist) < MAX_PAIN_NEAR_PCT,
        "atm_strike": None if atm is None else str(atm),
        "atm_iv": atm_iv,
        "call_wall": None if call_wall is None else str(call_wall[0]),
        "put_wall": None if put_wall is None else str(put_wall[0]),
    }


def iv_rank(history: Sequence[float], now: float) -> dict[str, Any]:
    """IV rank and percentile of ``now`` vs the last 252 daily values (oldest first)."""
    h = list(history)[-IV_WINDOW:]
    if len(h) < MIN_IV_DAYS:
        return {"status": "insufficient_history", "days": len(h), "needed": MIN_IV_DAYS}
    lo, hi = min(h), max(h)
    rank = 50.0 if hi == lo else (now - lo) / (hi - lo) * 100
    pct = sum(1 for x in h if x < now) / len(h) * 100
    return {
        "status": "ok",
        "days": len(h),
        "rank": round(min(max(rank, 0.0), 100.0), 1),
        "percentile": round(pct, 1),
    }


def _norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def prob_below(x: float, spot: float, sigma: float, years: float, r: float) -> float:
    """P(S_T < x) under a lognormal with drift r and volatility sigma."""
    if x <= 0:
        return 0.0
    if years <= 0 or sigma <= 0:
        return 1.0 if spot < x else 0.0
    d = (math.log(x / spot) - (r - sigma * sigma / 2) * years) / (sigma * math.sqrt(years))
    return _norm_cdf(d)


def pop(
    points: Sequence[tuple[Decimal, Decimal]], spot: float, sigma: float, years: float, r: float
) -> float | None:
    """Probability that the expiry P&L curve (piecewise linear ``points``) ends above zero.
    The curve is extended flat beyond its ends (the last segment's sign holds)."""
    if len(points) < 2 or spot <= 0:
        return None
    pts = [(float(a), float(b)) for a, b in points]
    # Zero crossings split the price axis into profit / loss intervals.
    edges: list[float] = [0.0]
    for (x0, y0), (x1, y1) in itertools.pairwise(pts):
        if (y0 > 0) != (y1 > 0) and y1 != y0:
            edges.append(x0 + (0 - y0) * (x1 - x0) / (y1 - y0))
    edges.append(math.inf)

    def pnl_at(x: float) -> float:
        if x <= pts[0][0]:
            return pts[0][1]
        for (x0, y0), (x1, y1) in itertools.pairwise(pts):
            if x0 <= x <= x1:
                return y0 + (y1 - y0) * (x - x0) / (x1 - x0) if x1 != x0 else y1
        return pts[-1][1]

    total = 0.0
    for a, b in itertools.pairwise(edges):
        mid = (a + b) / 2 if math.isfinite(b) else (a + 1) * 2
        if pnl_at(mid) > 0:
            hi = 1.0 if not math.isfinite(b) else prob_below(b, spot, sigma, years, r)
            total += hi - prob_below(a, spot, sigma, years, r)
    return round(min(max(total, 0.0), 1.0) * 100, 1)
