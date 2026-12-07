"""Auto paper trading: pick → paper entry rules, account bootstrap, follow-up, API."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from retcom.autopaper import trader as T
from retcom.autopaper.models import AutoTrade
from retcom.db import get_engine
from retcom.paper import models as PM
from retcom.prefs.models import UserSettings

from .conftest import FakeRedis, login, make_user, seed_instruments

NOW = datetime(2026, 12, 7, 6, 0, tzinfo=UTC)  # Monday 11:30 IST, market open


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    yield
    with get_engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE app.auto_trades, app.user_settings, advisor.rec_events, "
                "advisor.paper_trades, advisor.recommendations RESTART IDENTITY CASCADE"
            )
        )


class FakeSender:
    def __init__(self, reply: dict[str, Any] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.reply = reply

    async def send(self, cmd: dict[str, Any]) -> dict[str, Any]:
        self.sent.append(cmd)
        if cmd["op"] == "place":
            return self.reply or {"ok": True, "data": {"order_id": "PO00000001", "status": "OPEN"}}
        return {"ok": True, "data": {}}

    def ops(self) -> list[str]:
        return [c["op"] for c in self.sent]


def rec(**kw: Any) -> SimpleRec:
    base: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "segment": "delivery",
        "timeframe": "swing",
        "side": "buy",
        "entry_type": "limit",
        "entry": Decimal(1340),
        "stop_loss": Decimal(1300),
        "targets": [{"price": "1420", "pct_qty": 50}, {"price": "1460", "pct_qty": 50}],
        "quantity": 62,
        "lot_size": 1,
        "risk_pct": Decimal("0.5"),
        "record": {"candidate": {"instrument": {"exchange": "NSE", "symbol": "RELIANCE"}}},
    }
    base.update(kw)
    return SimpleRec(**base)


class SimpleRec:
    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


# ------------------------------------------------------------------ pure rules
def test_product_and_qty_scaling() -> None:
    assert T.product_for("delivery", "swing") == "CNC"
    assert T.product_for("delivery", "intraday") == "MIS"
    assert T.product_for("options", "weekly_expiry") == "NRML"
    assert T.scaled_qty(62, 1, Decimal("0.5"), Decimal(1)) == 62  # under the cap
    assert T.scaled_qty(100, 1, Decimal(2), Decimal(1)) == 50
    assert T.scaled_qty(130, 65, Decimal(2), Decimal("0.9")) == 0  # 0.45 lots → 0
    assert T.scaled_qty(260, 65, Decimal(2), Decimal(1)) == 130


def test_build_order_limit_and_stop_entries() -> None:
    r = rec()
    o = T.build_order(r, "2885", Decimal(1), 1)
    assert not isinstance(o, T.Skip)
    order = o["order"]
    assert order["order_type"] == "LIMIT" and order["price"] == "1340" and order["product"] == "CNC"
    assert order["exits"] == {"stop": "1300", "target": "1420"}  # first target
    assert order["tag"] == f"rec:{r.id}" and o["client_key"] == f"auto-{r.id}-1"
    s = T.build_order(rec(entry_type="stop"), "2885", Decimal(1), 2)
    assert not isinstance(s, T.Skip)
    assert s["order"]["order_type"] == "SL_M" and s["order"]["trigger"] == "1340"


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"side": "sell"}, "short sale"),
        ({"segment": "options", "record": {"candidate": {"max_loss_per_unit": "40"}}}, "option"),
        ({"risk_pct": Decimal(5), "quantity": 1}, "risk cap"),
    ],
)
def test_build_order_skips(kw: dict[str, Any], why: str) -> None:
    got = T.build_order(rec(**kw), "1", Decimal(1), 1)
    assert isinstance(got, T.Skip) and why in got.reason


def test_single_long_option_is_allowed() -> None:
    r = rec(
        segment="options",
        timeframe="weekly_expiry",
        entry=Decimal(120),
        stop_loss=Decimal(80),
        targets=[{"price": "200", "pct_qty": 100}],
        quantity=65,
        lot_size=65,
        record={"candidate": {"max_loss_per_unit": "120"}},
    )
    o = T.build_order(r, "40000", Decimal(1), 1)
    assert not isinstance(o, T.Skip) and o["order"]["product"] == "NRML"


# ------------------------------------------------------------------ DB-backed sweep
def add_rec(**kw: Any) -> str:
    rid = str(uuid.uuid4())
    vals: dict[str, Any] = {
        "id": rid,
        "run_id": "run-test-0001",
        "created_at": NOW - timedelta(minutes=5),
        "strategy_id": "swing_s1_pullback",
        "strategy_version": 1,
        "timeframe": "swing",
        "exchange": "NSE",
        "symbol": "RELIANCE",
        "segment": "delivery",
        "side": "buy",
        "entry_type": "limit",
        "entry": Decimal(1340),
        "stop_loss": Decimal(1300),
        "targets": [{"price": "1420", "pct_qty": 100}],
        "valid_until": NOW + timedelta(days=2),
        "quantity": 62,
        "lots": 62,
        "lot_size": 1,
        "risk_inr": Decimal(2480),
        "risk_pct": Decimal("0.5"),
        "reward_risk": Decimal(2),
        "costs_est_inr": Decimal(20),
        "confidence_score": Decimal(70),
        "confidence_band": "medium",
        "status": "proposed",
        "phase": "paper",
        "record": {"candidate": {"instrument": {"exchange": "NSE", "symbol": "RELIANCE"}}},
    }
    vals.update(kw)
    with Session(get_engine()) as s:
        s.add(adb.Recommendation(**vals))
        s.commit()
    return rid


def enable(uid: int, **risk: Any) -> None:
    with Session(get_engine()) as s:
        s.add(
            UserSettings(
                user_id=uid, risk={"auto_paper": True, **risk}, notifications={}, updated_at=NOW
            )
        )
        s.commit()


def trader(sender: FakeSender) -> T.AutoTrader:
    return T.AutoTrader(get_engine(), FakeRedis(), sender, now_fn=lambda: NOW)


def rows() -> list[AutoTrade]:
    with Session(get_engine()) as s:
        return list(s.scalars(select(AutoTrade).order_by(AutoTrade.id)))


def test_off_by_default_nothing_sent() -> None:
    make_user()
    add_rec()
    snd = FakeSender()
    assert asyncio.run(trader(snd).sweep()) == 0
    assert snd.sent == [] and rows() == []


def test_sweep_opens_account_places_once_and_skips_bad_picks() -> None:
    seed_instruments()
    uid = make_user()
    enable(uid, daily_loss_cap_pct="2")
    good = add_rec()
    add_rec(symbol="NOSUCH")
    add_rec(valid_until=NOW - timedelta(minutes=1))  # expired: ignored
    snd = FakeSender()
    assert asyncio.run(trader(snd).sweep()) == 1
    assert snd.ops() == ["open_account", "limits", "place"]
    assert snd.sent[0]["capital"] == "500000" and snd.sent[1]["daily_loss_limit"] == "10000.00"
    place = snd.sent[2]
    assert place["account_id"] == f"u{uid}-auto" and place["order"]["token"] == "2885"
    assert place["order"]["amo"] is False and place["order"]["tag"] == f"rec:{good}"
    got = {r.symbol: (r.status, r.reason) for r in rows()}
    assert got["RELIANCE"] == ("placed", "")
    assert got["NOSUCH"][0] == "skipped" and "instrument" in got["NOSUCH"][1]
    with Session(get_engine()) as s:
        acc = s.get(PM.Account, f"u{uid}-auto")
        assert acc is not None and acc.kind == "advisor" and acc.owner_user_id == uid
    snd2 = FakeSender()
    assert asyncio.run(trader(snd2).sweep()) == 0
    assert "place" not in snd2.ops() and "open_account" not in snd2.ops()  # idempotent


def test_engine_rejection_is_recorded() -> None:
    seed_instruments()
    enable(make_user())
    add_rec()
    snd = FakeSender(
        {"ok": True, "data": {"status": "REJECTED", "reject_reason": "Insufficient funds"}}
    )
    asyncio.run(trader(snd).sweep())
    assert [(r.status, r.reason) for r in rows()] == [("failed", "Insufficient funds")]


def add_order(acct: str, oid: str, status: str, filled: int, tag: str = "") -> None:
    with Session(get_engine()) as s:
        s.add(
            PM.Order(
                id=oid,
                account_id=acct,
                token="2885",
                symbol="RELIANCE-EQ",
                exchange="NSE",
                side="BUY",
                qty=62,
                filled_qty=filled,
                avg_price=Decimal(0),
                order_type="LIMIT",
                product="CNC",
                validity="DAY",
                price=Decimal(1340),
                trigger=None,
                status=status,
                tag=tag,
                created_at=NOW,
                updated_at=NOW,
            )
        )
        s.commit()


def test_max_open_positions() -> None:
    seed_instruments()
    uid = make_user()
    enable(uid, max_open_positions=1)
    snd = FakeSender()
    asyncio.run(trader(snd).sweep())  # creates the account
    add_order(f"u{uid}-auto", "PO00000009", "OPEN", 0, tag="rec:other")
    add_rec()
    asyncio.run(trader(snd).sweep())
    assert [(r.status, r.reason) for r in rows()] == [("skipped", "max open positions (1) reached")]


def test_follow_up_done_expired_and_retry() -> None:
    seed_instruments()
    uid = make_user()
    enable(uid)
    acct = f"u{uid}-auto"
    snd = FakeSender()
    asyncio.run(trader(snd).sweep())
    a = add_rec()
    b = add_rec(valid_until=NOW + timedelta(seconds=30))
    c = add_rec()
    for rid, oid in ((a, "PO00000001"), (b, "PO00000002"), (c, "PO00000003")):
        with Session(get_engine()) as s:
            s.add(
                AutoTrade(
                    user_id=uid,
                    rec_id=rid,
                    account_id=acct,
                    symbol="RELIANCE",
                    side="BUY",
                    qty=62,
                    order_id=oid,
                    status="placed",
                    reason="",
                    attempts=1,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            s.commit()
    add_order(acct, "PO00000001", "FILLED", 62)
    add_order(acct, "PO00000002", "OPEN", 0)
    add_order(acct, "PO00000003", "EXPIRED", 0)
    later = T.AutoTrader(get_engine(), FakeRedis(), snd, now_fn=lambda: NOW + timedelta(minutes=1))
    snd.sent.clear()
    asyncio.run(later.sweep())
    st = {r.rec_id: (r.status, r.attempts) for r in rows()}
    assert st[a] == ("done", 1)
    assert st[b][0] == "expired"
    assert st[c] == ("placed", 2)  # DAY entry expired unfilled, pick still valid → placed again
    assert snd.ops() == ["cancel", "place"]
    assert snd.sent[0]["order_id"] == "PO00000002"


# ------------------------------------------------------------------ API
def test_api_status_and_settings_switch(api: TestClient) -> None:
    assert api.get("/api/v1/auto-paper").status_code == 401
    make_user()
    h = login(api)
    d = api.get("/api/v1/auto-paper").json()
    assert d["enabled"] is False and d["account"] is None and d["recent"] == []
    s = api.get("/api/v1/settings").json()
    assert s["risk"]["auto_paper"] is False
    s["risk"]["auto_paper"] = True
    r = api.put(
        "/api/v1/settings", json={"risk": s["risk"], "notifications": s["notifications"]}, headers=h
    )
    assert r.status_code == 200 and r.json()["risk"]["auto_paper"] is True
    assert api.get("/api/v1/auto-paper").json()["enabled"] is True
    bad = {**s["risk"], "auto_paper": "yes please"}
    assert (
        api.put(
            "/api/v1/settings", json={"risk": bad, "notifications": s["notifications"]}, headers=h
        ).status_code
        == 422
    )
