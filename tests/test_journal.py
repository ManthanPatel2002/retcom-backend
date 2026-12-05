"""Journal: FIFO round trips and process-vs-outcome grading."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from retcom.paper import journal as J

T0 = datetime(2026, 12, 1, 4, 0, tzinfo=UTC)


def f(
    side: str, qty: int, px: str, i: int, tag: str = "", tok: str = "1", ch: str = "0"
) -> J.FillIn:
    return J.FillIn(tok, side, qty, D(px), "CNC", tag, D(ch), T0 + timedelta(minutes=i))


PLAN = J.Plan("BUY", D(100), D(95), D(110), "Agent pick")


def test_fifo_partial_exits_and_open_remainder() -> None:
    fills = [
        f("BUY", 10, "100", 0),
        f("BUY", 10, "102", 1),
        f("SELL", 15, "105", 2),
        f("SELL", 5, "106", 3),
        f("BUY", 3, "50", 4, tok="2"),
    ]
    trips = J.round_trips(fills)
    assert len(trips) == 1  # token 2 still open
    t = trips[0]
    assert t.qty == 20 and t.entry_value == D(2020) and t.exit_value == D(2105)


def test_flip_opens_new_trip() -> None:
    trips = J.round_trips([f("BUY", 5, "100", 0), f("SELL", 8, "101", 1), f("BUY", 3, "99", 2)])
    assert [(t.side, t.qty) for t in trips] == [("BUY", 5), ("SELL", 3)]


def trip(entry: str, exit_: str, side: str = "BUY", charges: str = "0") -> J.Trip:
    s2 = "SELL" if side == "BUY" else "BUY"
    return J.round_trips([f(side, 10, entry, 0, ch=charges), f(s2, 10, exit_, 1)])[0]


def test_grades() -> None:
    assert J.grade(trip("100", "110"), PLAN)["grade"] == "A"
    early = J.grade(trip("100", "103"), PLAN)
    assert early["grade"] == "B" and "Early exit" in early["note"] and early["r_multiple"] == "0.60"
    assert J.grade(trip("100", "95"), PLAN)["grade"] == "B"  # stopped: good process
    assert J.grade(trip("100", "90"), PLAN)["grade"] == "D"  # -2R: stop not respected
    assert J.grade(trip("102", "110"), PLAN)["grade"] == "C"  # chased 2%
    assert J.grade(trip("102", "99"), PLAN)["grade"] == "D"
    manual = J.grade(trip("100", "110"), None)
    assert manual["grade"] == "-" and manual["r_multiple"] is None
    assert J.grade(trip("100", "110", side="SELL"), PLAN)["grade"] == "-"  # side mismatch
    flat = J.Plan("BUY", D(100), D(100), None, "x")
    assert J.grade(trip("100", "110"), flat)["grade"] == "-"


def test_net_pnl_includes_charges_and_short_side() -> None:
    g = J.grade(trip("100", "110", charges="20"), PLAN)
    assert g["net_pnl"] == "80.00" and g["charges"] == "20.00"
    short = J.Plan("SELL", D(100), D(105), D(90), "x")
    s = J.grade(trip("100", "90", side="SELL"), short)
    assert s["grade"] == "A" and s["net_pnl"] == "100.00" and s["r_multiple"] == "2.00"


def test_journal_and_summary() -> None:
    fills = [
        f("BUY", 10, "100", 0, tag="rec:abc"),
        f("SELL", 10, "110", 1),
        f("BUY", 1, "10", 2, tok="2"),
        f("SELL", 1, "9", 3, tok="2"),
    ]
    rows = J.journal(fills, {"abc": PLAN}, {"1": "INFY"})
    assert rows[0]["symbol"] == "2" and rows[0]["grade"] == "-"
    assert rows[1]["symbol"] == "INFY" and rows[1]["grade"] == "A" and rows[1]["rec_id"] == "abc"
    s = J.summary(rows)
    assert s == {
        "trades": 2,
        "graded": 1,
        "by_grade": {"A": 1},
        "discipline_pct": "100.00",
        "net_pnl": "99.00",
    }
    assert J.summary([])["discipline_pct"] is None
