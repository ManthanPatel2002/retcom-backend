"""Option-chain analytics: PCR, max pain, walls, ATM IV, IV rank/percentile, POP."""

from __future__ import annotations

from decimal import Decimal

import pytest

from retcom.market import chain as CH


def row(k: str, c_oi: int, p_oi: int, c_iv: float | None = None, p_iv: float | None = None) -> dict:
    ce: dict = {"oi": c_oi, "volume": c_oi // 10}
    pe: dict = {"oi": p_oi, "volume": p_oi // 10}
    if c_iv is not None:
        ce["iv"] = c_iv
    if p_iv is not None:
        pe["iv"] = p_iv
    return {"strike": k, "CE": ce, "PE": pe}


def test_max_pain_textbook() -> None:
    # Calls heavy at 110, puts heavy at 90: writers pain is lowest at 100.
    oi = [(Decimal(90), 0, 1000), (Decimal(100), 100, 100), (Decimal(110), 1000, 0)]
    assert CH.max_pain(oi) == Decimal(100)
    assert CH.max_pain([]) is None
    assert CH.max_pain([(Decimal(100), 0, 0)]) is None


def test_summary_pcr_walls_atm() -> None:
    rows = [row("90", 100, 900), row("100", 500, 500, 14.0, 16.0), row("110", 1200, 50)]
    s = CH.summary(rows, Decimal(101))
    assert s["pcr_oi"] == "0.81"  # 1450 / 1800
    assert s["call_wall"] == "110" and s["put_wall"] == "90"
    assert s["atm_strike"] == "100" and s["atm_iv"] == 15.0
    assert s["max_pain"] == "100" and s["max_pain_distance_pct"] == "-0.99"
    assert s["max_pain_near"] is True


def test_summary_without_spot_or_oi() -> None:
    s = CH.summary([row("100", 0, 0)], None)
    assert s["pcr_oi"] is None and s["atm_strike"] is None and s["max_pain"] is None
    assert s["call_wall"] is None and s["max_pain_near"] is False
    assert CH.summary([], None)["strikes_used"] == 0


def test_iv_rank_and_percentile() -> None:
    assert CH.iv_rank([15.0] * 59, 16.0) == {
        "status": "insufficient_history",
        "days": 59,
        "needed": 60,
    }
    hist = [10.0] * 30 + [30.0] * 30 + [12.0] * 40  # 100 days, range 10-30
    r = CH.iv_rank(hist, 16.0)
    assert r["status"] == "ok" and r["rank"] == 30.0 and r["percentile"] == 70.0
    flat = CH.iv_rank([20.0] * 60, 20.0)
    assert flat["rank"] == 50.0 and flat["percentile"] == 0.0
    assert CH.iv_rank([20.0] * 300, 20.0)["days"] == 252


def test_prob_below_edges() -> None:
    assert CH.prob_below(0, 100, 0.2, 0.1, 0.0) == 0.0
    assert CH.prob_below(110, 100, 0.0, 0.1, 0.0) == 1.0
    assert CH.prob_below(90, 100, 0.2, 0.0, 0.0) == 0.0
    mid = CH.prob_below(100, 100, 0.2, 0.25, 0.0)
    assert 0.5 < mid < 0.53  # median below spot under lognormal


def test_pop_long_call_and_short_straddle() -> None:
    long_call = [
        (Decimal(80), Decimal(-5)),
        (Decimal(105), Decimal(0)),
        (Decimal(130), Decimal(25)),
    ]
    p = CH.pop(long_call, 100.0, 0.2, 30 / 365, 0.0)
    assert p is not None and 10 < p < 30
    straddle = [
        (Decimal(80), Decimal(-10)),
        (Decimal(90), Decimal(0)),
        (Decimal(100), Decimal(10)),
        (Decimal(110), Decimal(0)),
        (Decimal(120), Decimal(-10)),
    ]
    q = CH.pop(straddle, 100.0, 0.2, 30 / 365, 0.0)
    assert q is not None and 80 < q < 95
    assert CH.pop([(Decimal(1), Decimal(1))], 100.0, 0.2, 0.1, 0.0) is None
    always = [(Decimal(80), Decimal(5)), (Decimal(120), Decimal(5))]
    assert CH.pop(always, 100.0, 0.2, 0.1, 0.0) == pytest.approx(100.0)
