from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError
from retcom_market.sim.engine import AccountLimits
from retcom_market.sim.rules import IST, load_rules
from retcom_market.sim.types import (
    Exchange,
    Instrument,
    Kind,
    Level,
    Order,
    OrderStatus,
    Product,
    Quote,
    Settlement,
)

from retcom.paper import commands as C
from retcom.paper import core as core_module
from retcom.paper.core import CommandError, PaperCore, funds

D = Decimal
DAY = date(2026, 12, 8)
INSTS = {
    "2885": Instrument(
        token="2885",
        exchange=Exchange.NSE,
        kind=Kind.EQ,
        symbol="RELIANCE-EQ",
        underlying="RELIANCE",
        lot_size=1,
        tick_size=D("0.05"),
        settlement=Settlement.NONE,
    ),
    "26000": Instrument(
        token="26000",
        exchange=Exchange.NSE,
        kind=Kind.IDX,
        symbol="NIFTY",
        underlying="NIFTY",
        lot_size=1,
        tick_size=D("0.05"),
        settlement=Settlement.NONE,
    ),
    "35001": Instrument(
        token="35001",
        exchange=Exchange.NFO,
        kind=Kind.FUT,
        symbol="NIFTYFUT",
        underlying="NIFTY",
        lot_size=65,
        tick_size=D("0.1"),
        expiry=DAY,
        settlement=Settlement.CASH,
        underlying_token="26000",
        is_index_underlying=True,
    ),
}


def at(h: int, m: int, day: date = DAY) -> datetime:
    return datetime.combine(day, time(h, m), tzinfo=IST)


def loader(tokens: Iterable[str]) -> list[Instrument]:
    return [INSTS[t] for t in tokens if t in INSTS]


def q(tok: str, px: str, now: datetime) -> Quote:
    p = D(px)
    return Quote(
        tok, now, p, bids=(Level(p - D("0.05"), 10_000),), asks=(Level(p + D("0.05"), 10_000),)
    )


def cmd(d: dict[str, object]) -> object:
    return C.Envelope.model_validate({"rid": "req-00000001", "cmd": d}).cmd


@pytest.fixture
def core() -> PaperCore:
    c = PaperCore(load_rules(), loader)
    c.apply(cmd({"op": "open_account", "account_id": "u1-main", "capital": "500000"}), at(9, 0))
    c.apply(cmd({"op": "open_account", "account_id": "u2-main", "capital": "500000"}), at(9, 0))
    c.on_quote(q("2885", "1000", at(10, 0)), at(10, 0))
    return c


def place(core: PaperCore, acct: str = "u1-main", **order: object) -> dict[str, object]:
    o = {"token": "2885", "side": "BUY", "qty": 10, **order}
    return core.apply(cmd({"op": "place", "account_id": acct, "order": o}), at(10, 0))


def test_place_and_events(core: PaperCore) -> None:
    core.drain()
    r = place(core)
    assert r["status"] == "FILLED"
    events, dirty = core.drain()
    assert {e.kind for e in events} >= {"order", "fill"} and dirty == {"u1-main"}


def test_cannot_touch_another_accounts_order(core: PaperCore) -> None:
    r = place(core, order_type="LIMIT", price="990")
    with pytest.raises(CommandError, match="not found"):
        core.apply(
            cmd({"op": "cancel", "account_id": "u2-main", "order_id": r["order_id"]}), at(10, 1)
        )
    with pytest.raises(CommandError, match="not found"):
        core.apply(
            cmd(
                {"op": "modify", "account_id": "u2-main", "order_id": r["order_id"], "price": "991"}
            ),
            at(10, 1),
        )
    ok = core.apply(
        cmd({"op": "cancel", "account_id": "u1-main", "order_id": r["order_id"]}), at(10, 1)
    )
    assert ok["status"] == "CANCELLED"


def test_unknown_account_and_instrument(core: PaperCore) -> None:
    with pytest.raises(CommandError, match="unknown account"):
        place(core, acct="nobody")
    with pytest.raises(CommandError, match="unknown instrument"):
        place(core, token="999999")


def test_strict_schema_rejects_extra_and_bad_values() -> None:
    with pytest.raises(ValidationError):
        cmd(
            {
                "op": "place",
                "account_id": "a",
                "order": {"token": "1", "side": "BUY", "qty": 1},
                "owner": "admin",
            }
        )
    with pytest.raises(ValidationError):
        cmd({"op": "place", "account_id": "a", "order": {"token": "1", "side": "BUY", "qty": 0}})
    with pytest.raises(ValidationError):
        cmd(
            {
                "op": "place",
                "account_id": "a;drop",
                "order": {"token": "1", "side": "BUY", "qty": 1},
            }
        )
    with pytest.raises(ValidationError):
        cmd(
            {
                "op": "gtt_create",
                "account_id": "a",
                "token": "1",
                "legs": [{"trigger": "10", "order": {"token": "2", "side": "SELL", "qty": 1}}],
            }
        )


def test_close_cnc_and_mis(core: PaperCore) -> None:
    place(core, product="CNC")
    place(core)
    core.on_quote(q("2885", "1001", at(10, 1)), at(10, 1))
    r = core.apply(
        cmd({"op": "close", "account_id": "u1-main", "token": "2885", "product": "CNC"}), at(10, 1)
    )
    assert r["status"] == "FILLED"
    core.apply(
        cmd({"op": "close", "account_id": "u1-main", "token": "2885", "product": "MIS"}), at(10, 1)
    )
    with pytest.raises(CommandError, match="no open position"):
        core.apply(
            cmd({"op": "close", "account_id": "u1-main", "token": "2885", "product": "MIS"}),
            at(10, 2),
        )


def test_limits_and_funds(core: PaperCore) -> None:
    core.apply(cmd({"op": "limits", "account_id": "u1-main", "kill_switch": True}), at(10, 0))
    r = place(core)
    assert r["status"] == "REJECTED"
    out = core.apply(cmd({"op": "add_funds", "account_id": "u1-main", "amount": "1000"}), at(10, 0))
    assert D(str(out["cash"])) == D("501000")


def test_daily_loss_breach_shows_in_funds_and_blocks_entries(core: PaperCore) -> None:
    core.on_time(at(9, 0))  # session start: day-start equity is taken here
    core.apply(cmd({"op": "limits", "account_id": "u1-main", "daily_loss_limit": "500"}), at(10, 0))
    assert place(core, qty=100)["status"] == "FILLED"
    assert funds(core, "u1-main")["daily_loss_breached"] == "0"
    core.on_quote(q("2885", "990", at(10, 5)), at(10, 5))
    core.on_time(at(10, 5))
    f = funds(core, "u1-main")
    assert f["daily_loss_breached"] == "1" and f["kill_switch"] == "0"
    assert D(f["day_pnl"]) <= D("-500")  # MTM loss + charges, not only realized P&L
    assert place(core, qty=1)["status"] == "REJECTED"


def test_clock_square_off_and_expiry_settlement(core: PaperCore) -> None:
    core.on_quote(q("26000", "25700", at(10, 0)), at(10, 0))
    core.on_quote(q("35001", "25750", at(10, 0)), at(10, 0))
    place(core)  # MIS equity
    core.apply(
        cmd(
            {
                "op": "place",
                "account_id": "u1-main",
                "order": {"token": "35001", "side": "BUY", "qty": 65, "product": "NRML"},
            }
        ),
        at(10, 0),
    )
    core.on_quote(q("2885", "1001", at(15, 16)), at(15, 16))
    core.on_time(at(15, 16))
    e = core.engine
    assert (
        e.accounts["u1-main"].positions[("2885", e.orders[next(iter(e.orders))].product)].qty == 0
    )
    core.on_quote(q("26000", "25800", at(15, 29)), at(15, 29))
    core.on_time(at(23, 58))
    fut = e.accounts["u1-main"].positions.get(("35001", Product.NRML))
    assert fut is None or fut.qty == 0
    assert core.clock.eod_done == DAY
    core.on_time(at(8, 56, date(2026, 12, 9)))
    assert core.clock.sod_done == date(2026, 12, 9)


def test_tokens_in_use_includes_underlyings(core: PaperCore) -> None:
    core.on_quote(q("35001", "25750", at(10, 0)), at(10, 0))
    core.ensure_instruments(["35001"])
    core.apply(
        cmd(
            {
                "op": "place",
                "account_id": "u1-main",
                "order": {
                    "token": "35001",
                    "side": "BUY",
                    "qty": 65,
                    "product": "NRML",
                    "order_type": "LIMIT",
                    "price": "25000",
                },
            }
        ),
        at(10, 0),
    )
    assert {"35001", "26000"} <= core.tokens_in_use()


def test_uncovered_delivery_sells_do_not_reach_other_accounts(core: PaperCore) -> None:
    leg = {"token": "2885", "side": "SELL", "qty": 5, "product": "CNC"}
    r = core.apply(
        cmd({"op": "basket", "account_id": "u1-main", "orders": [leg], "combined": True}),
        at(10, 1),
    )
    assert [o["status"] for o in r["orders"]] == ["REJECTED"]
    place(core, qty=5, product="CNC")
    o = place(core, side="SELL", qty=5, product="CNC", order_type="LIMIT", price="1050")
    change = {"op": "modify", "account_id": "u1-main", "order_id": o["order_id"], "qty": 10}
    with pytest.raises(CommandError, match="holdings"):
        core.apply(cmd(change), at(10, 1))
    core.on_quote(q("2885", "1051", at(10, 2)), at(10, 2))
    assert core.engine.accounts["u1-main"].holdings["2885"].qty == 0
    assert place(core, acct="u2-main")["status"] == "FILLED"


def test_internal_order_error_is_logged_and_contained(
    core: PaperCore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    bad = place(core, order_type="LIMIT", price="990")["order_id"]
    good = place(core, acct="u2-main", order_type="LIMIT", price="990")["order_id"]
    real = core.engine._fill

    def fill(o: Order, *a: Any) -> Any:
        if o.id == bad:
            raise ValueError("planted")
        return real(o, *a)

    monkeypatch.setattr(core.engine, "_fill", fill)
    monkeypatch.setattr(core_module.log, "disabled", False)  # the test migrations switch it off
    core.drain()
    core.on_quote(q("2885", "989", at(10, 2)), at(10, 2))
    assert core.engine.orders[str(bad)].status is OrderStatus.REJECTED
    assert core.engine.orders[str(good)].status is OrderStatus.FILLED
    assert "u1-main" in core.drain()[1]  # the rejection is saved
    assert str(bad) in caplog.text and "u1-main" not in caplog.text


def limits(core: PaperCore, **fields: Any) -> AccountLimits:
    core.apply(cmd({"op": "limits", "account_id": "u1-main", **fields}), at(10, 0))
    return core.engine.limits["u1-main"]


def test_saving_one_limit_keeps_the_others(core: PaperCore) -> None:
    """RQA-0006: saving a daily loss limit switched the kill switch off."""
    limits(core, kill_switch=True, max_order_value="1000", max_open_orders=5)
    got = limits(core, daily_loss_limit="5000")
    assert got == AccountLimits(D("1000"), 5, D("5000"), True)
    got = limits(core, daily_loss_limit=None, kill_switch=False)  # null removes a limit
    assert got == AccountLimits(D("1000"), 5, None, False)


def test_saving_limits_does_not_lift_a_loss_limit_that_was_hit(core: PaperCore) -> None:
    core.engine.limits["u1-main"].loss_breached_at = at(9, 30)
    assert limits(core, daily_loss_limit="9000").loss_breached_at == at(9, 30)
    assert place(core)["status"] == "REJECTED"


@pytest.mark.parametrize("tag", ["AUTO", "AUTO_RMS", "TARGET", "STOP", "STOPx"])
def test_a_client_cannot_use_the_engine_tags(core: PaperCore, tag: str) -> None:
    """These tags pass the kill switch and the loss limit, so only the engine may set them."""
    limits(core, kill_switch=True)
    with pytest.raises(ValidationError, match="reserved"):
        place(core, tag=tag)


def test_the_auto_trader_tag_still_works(core: PaperCore) -> None:
    assert place(core, tag="auto:close")["status"] == "FILLED"
