"""Auto paper trading for the 5-style library: one account per strategy, option baskets."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.orm import Session

from retcom.autopaper import trader as T
from retcom.db import get_engine
from retcom.paper import models as PM

from .conftest import make_user, seed_instruments
from .test_auto_paper import NOW, FakeSender, add_rec, clean, enable, rec, rows, trader

__all__ = ["clean"]  # autouse fixture: truncates the tables after each test
IST = ZoneInfo("Asia/Kolkata")
EXP = date.today() + timedelta(days=30)  # the seeded NIFTY option expiry


def fly_record() -> dict[str, Any]:
    inst = {
        "exchange": "NSE",
        "symbol": "NIFTY",
        "segment": "options",
        "expiry": EXP.isoformat(),
        "strike": "25700",
        "option_type": "CE",
        "lot_size": 65,
    }
    legs = [
        {"side": "sell", "option_type": "CE", "strike": "25700", "ratio": 1},
        {"side": "sell", "option_type": "PE", "strike": "25700", "ratio": 1},
        {"side": "buy", "option_type": "CE", "strike": "25800", "ratio": 1},
        {"side": "buy", "option_type": "PE", "strike": "25600", "ratio": 1},
    ]
    return {"candidate": {"instrument": inst, "legs": legs, "max_loss_per_unit": "40"}}


def test_account_per_strategy() -> None:
    assert T.account_id(7) == "u7-auto"
    assert T.account_id(7, "swing_ft") == "u7-auto-swing"
    assert T.account_id(7, "options_weekly") == "u7-auto-opw"
    assert T.account_id(7, "swing_s1_pullback") == "u7-auto"  # advisor's own setups
    assert T.account_name("longterm_ft") == "Auto · Long term"
    assert all(len(T.account_id(10**9, k)) <= 32 for k in T.STRATEGY_ACCOUNTS)


def test_basket_buys_wings_first_and_scales_lots() -> None:
    r = rec(
        segment="options",
        side="sell",
        quantity=130,  # 2 lots
        lot_size=65,
        risk_pct=Decimal("0.5"),
        record=fly_record(),
    )
    got = T.basket_orders(r, ["a", "b", "c", "d"], Decimal(1), 1)
    assert not isinstance(got, T.Skip)
    sides = [x["order"]["side"] for x in got]
    assert sides == ["BUY", "BUY", "SELL", "SELL"]  # never naked
    assert {x["order"]["token"] for x in got[:2]} == {"c", "d"}
    assert all(x["order"]["qty"] == 130 and x["order"]["product"] == "NRML" for x in got)
    half = T.basket_orders(r, ["a", "b", "c", "d"], Decimal("0.25"), 1)  # cap halves size
    assert not isinstance(half, T.Skip) and half[0]["order"]["qty"] == 65
    assert isinstance(T.basket_orders(r, ["a"], Decimal(1), 1), T.Skip)


def test_sweep_uses_strategy_account_and_places_basket() -> None:
    seed_instruments()
    uid = make_user()
    enable(uid)
    add_rec(
        strategy_id="options_weekly",
        symbol="NIFTY",
        segment="options",
        timeframe="weekly_expiry",
        side="sell",
        entry=Decimal(210),
        stop_loss=Decimal(315),
        targets=[{"price": "84", "pct_qty": 100}],
        quantity=65,
        lots=1,
        lot_size=65,
        valid_until=NOW + timedelta(days=1),
        record=fly_record(),
    )
    snd = FakeSender()
    asyncio.run(trader(snd).sweep())
    opened = [c["account_id"] for c in snd.sent if c["op"] == "open_account"]
    assert opened == [f"u{uid}-auto", f"u{uid}-auto-opw"]
    places = [c for c in snd.sent if c["op"] == "place"]
    assert len(places) == 4 and {c["account_id"] for c in places} == {f"u{uid}-auto-opw"}
    assert [c["order"]["side"] for c in places] == ["BUY", "BUY", "SELL", "SELL"]
    (row,) = rows()
    assert row.status == "placed" and row.strategy_id == "options_weekly" and len(row.legs) == 4
    with Session(get_engine()) as s:
        acc = s.get(PM.Account, f"u{uid}-auto-opw")
        assert acc is not None and acc.name == "Auto · Options weekly"


def test_basket_squared_off_on_expiry_day() -> None:
    seed_instruments()
    uid = make_user()
    enable(uid)
    add_rec(
        strategy_id="options_weekly",
        symbol="NIFTY",
        segment="options",
        timeframe="weekly_expiry",
        side="sell",
        entry=Decimal(210),
        stop_loss=Decimal(315),
        targets=[{"price": "84", "pct_qty": 100}],
        quantity=65,
        lots=1,
        lot_size=65,
        valid_until=NOW + timedelta(days=40),
        record=fly_record(),
    )
    asyncio.run(trader(FakeSender()).sweep())
    at = datetime.combine(EXP, time(15, 12), IST)
    while at.weekday() >= 5:  # the paper market must be open for the square-off
        at -= timedelta(days=1)
    exp_day = T.AutoTrader(get_engine(), None, FakeSender(), now_fn=lambda: at)
    snd = FakeSender()
    exp_day.sender = snd
    asyncio.run(exp_day.sweep())
    closes = [c for c in snd.sent if c["op"] == "place"]
    if at.date() == EXP:  # (skipped when the seeded expiry falls on a weekend)
        assert [c["order"]["side"] for c in closes] == ["BUY", "BUY", "SELL", "SELL"]
        assert rows()[0].status == "done" and all(x["closed"] for x in rows()[0].legs)


def _version(sid: str, status: str) -> None:
    from retcom_market.advisor import db as adb

    with Session(get_engine()) as s:
        s.add(adb.StrategyVersion(strategy_id=sid, version=1, status=status, params={}, metrics={}))
        s.commit()


def _lc(validation: str) -> dict[str, Any]:
    return {
        "candidate": {"instrument": {"exchange": "NSE", "symbol": "RELIANCE"}},
        "computed": {"lifecycle": {"status": "x", "validation": validation}},
    }


def test_validated_picks_get_their_own_accounts() -> None:
    assert T.account_id(7, "swing_ft", validated=True) == "u7-auto-swing-v"
    assert T.account_id(7, agent="fundtech-trader", validated=True) == "u7-ag-ft-v"
    assert T.account_name("swing_ft", validated=True) == "Auto · Swing · validated"
    assert all(len(T.account_id(10**9, k, validated=True)) <= 32 for k in T.STRATEGY_ACCOUNTS)
    assert T.rec_validation(rec(record=_lc("validated"))) == "validated"
    assert T.rec_validation(rec(record={})) == "unvalidated"  # old picks: never validated


def test_sweep_keeps_unvalidated_and_validated_apart() -> None:
    seed_instruments()
    uid = make_user()
    enable(uid)
    _version("swing_ft", "approved")
    add_rec(strategy_id="swing_ft", record=_lc("validated"))
    add_rec(strategy_id="swing_ft", symbol="RELIANCE", record=_lc("unvalidated"))
    snd = FakeSender()
    asyncio.run(trader(snd).sweep())
    placed = sorted(c["account_id"] for c in snd.sent if c["op"] == "place")
    assert placed == [f"u{uid}-auto-swing", f"u{uid}-auto-swing-v"]
    with Session(get_engine()) as s:
        v = s.get(PM.Account, f"u{uid}-auto-swing-v")
        u = s.get(PM.Account, f"u{uid}-auto-swing")
        assert v is not None and v.risk_config["validation"] == "validated"
        assert u is not None and u.risk_config["validation"] == "unvalidated"


def test_pick_of_a_suspended_strategy_is_not_placed_even_on_paper() -> None:
    seed_instruments()
    uid = make_user()
    enable(uid)
    _version("swing_ft", "suspended")
    add_rec(strategy_id="swing_ft", record=_lc("unvalidated"))
    snd = FakeSender()
    assert asyncio.run(trader(snd).sweep()) == 0
    assert "place" not in snd.ops()
    (r,) = rows()
    assert r.status == "skipped" and r.reason == "lifecycle: LIFECYCLE_NOT_TRADING:suspended"


@pytest.mark.parametrize(
    "status", ["approved", "paper", "candidate", "backtested", "suspended", "retired", None]
)
def test_paper_trading_and_advisor_agree_on_eligibility(status: str | None) -> None:
    """The advisor (store.submit) and auto paper read one rule: lifecycle.trade_eligibility."""
    from retcom_market.agents.lifecycle import trade_eligibility

    seed_instruments()
    uid = make_user()
    enable(uid)
    if status is not None:
        _version("swing_ft", status)
    add_rec(strategy_id="swing_ft", record=_lc("unvalidated"))
    with Session(get_engine()) as s:
        allowed = trade_eligibility(s, "swing_ft", 1).allowed
    snd = FakeSender()
    placed = asyncio.run(trader(snd).sweep())
    assert placed == (1 if allowed else 0)
    assert allowed is (status in ("approved", "paper", None))


def test_no_backend_module_writes_recommendations() -> None:
    """Only stock-market's advisor.store.submit creates recommendation rows; the backend reads."""
    import re
    from pathlib import Path

    src = Path(T.__file__).resolve().parents[1]
    bad = re.compile(r"Recommendation\(|store\.submit\(|\.submit\(\s*s\s*,")
    hits = [str(p) for p in src.rglob("*.py") if bad.search(p.read_text())]
    assert hits == []
