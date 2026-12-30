from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from retcom_market.md import bus
from retcom_market.md.ws import SNAP, Tick
from retcom_market.sim.events import PaperEventV1
from retcom_market.sim.types import Level
from sqlalchemy import select, text

from retcom.db import get_engine
from retcom.paper import models as M
from retcom.paper.service import (
    CMD_MAX_AGE_S,
    CMD_STREAM,
    COMMAND_FAILED,
    EXPIRED,
    REPLY_TIMEOUT_S,
    PaperService,
    reply_key,
)

from .test_paper_core import loader

D = Decimal
NOW = datetime(2026, 12, 8, 4, 30, tzinfo=UTC)  # Tue 10:00 IST


class FakePipe:
    def __init__(self, r: FakeRedis) -> None:
        self.r = r
        self.ops: list[Any] = []

    def publish(self, ch: str, msg: str) -> None:
        self.ops.append(("pub", ch, msg))

    def rpush(self, k: str, v: str) -> None:
        self.ops.append(("rpush", k, v))

    def expire(self, k: str, s: int) -> None:
        pass

    def set(self, k: str, v: str, ex: int) -> None:
        self.ops.append(("set", k, v))

    async def execute(self) -> None:
        for op, k, v in self.ops:
            if op == "set":
                self.r.kv[k] = v
            else:
                (self.r.published if op == "pub" else self.r.lists).setdefault(k, []).append(v)


class FakeRedis:
    def __init__(self) -> None:
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.published: dict[str, list[str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.kv: dict[str, str] = {}
        self.seq = 0

    def add(self, stream: str, fields: dict[str, str], ms: int | None = None) -> None:
        self.seq += 1
        ms = ms if ms is not None else int(time.time() * 1000)
        self.streams.setdefault(stream, []).append((f"{ms}-{self.seq}", fields))

    async def xread(self, streams: dict[str, str], count: int, block: int) -> list[Any]:
        out = []
        for name, last in streams.items():
            entries = self.streams.get(name, [])
            if last == "$":
                new: list[Any] = []
            else:
                lk = tuple(int(x) for x in last.split("-"))
                new = [e for e in entries if tuple(int(x) for x in e[0].split("-")) > lk]
            if new:
                out.append((name, new[:count]))
        return out

    def pipeline(self, transaction: bool = False) -> FakePipe:
        return FakePipe(self)

    async def hset(self, name: str, mapping: dict[str, str]) -> None:
        self.hashes.setdefault(name, {}).update(mapping)


def tick(tok: str, px: str) -> dict[str, str]:
    p = D(px)
    t = Tick(
        mode=SNAP,
        exchange_type=1,
        token=tok,
        seq=1,
        exch_ts=NOW,
        ltp=p,
        bids=(Level(p - D("0.05"), 5000),),
        asks=(Level(p + D("0.05"), 5000),),
    )
    return {"t": bus.tick_to_json(t)}


def envelope(rid: str, c: dict[str, Any]) -> dict[str, str]:
    return {"c": json.dumps({"rid": rid, "cmd": c})}


@pytest.fixture
def clean_paper() -> None:
    with get_engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE paper.order_events, paper.fills, paper.ledger_entries, "
                "paper.positions, paper.holdings, paper.alerts, paper.engine_state, "
                "paper.orders, paper.accounts CASCADE"
            )
        )


def make() -> tuple[PaperService, FakeRedis]:
    r = FakeRedis()
    svc = PaperService(get_engine(), r)
    svc.core.loader = loader
    svc.tick_id = svc.cmd_id = "0-0"
    svc.now_fn = lambda: NOW
    return svc, r


def test_service_end_to_end_and_warm_start(clean_paper: None) -> None:
    svc, r = make()
    r.add(
        CMD_STREAM,
        envelope(
            "rid-00000001", {"op": "open_account", "account_id": "u1-main", "capital": "500000"}
        ),
    )
    asyncio.run(svc.step())
    assert json.loads(r.lists[reply_key("rid-00000001")][0])["ok"] is True
    svc.core.ensure_instruments(["2885"])
    r.add(bus.TICKS, tick("2885", "1000"))
    r.add(
        CMD_STREAM,
        envelope(
            "rid-00000002",
            {
                "op": "place",
                "account_id": "u1-main",
                "client_key": "k-1",
                "order": {"token": "2885", "side": "BUY", "qty": 10, "product": "CNC"},
            },
        ),
    )
    r.add(
        CMD_STREAM,
        envelope(
            "rid-00000003",
            {
                "op": "place",
                "account_id": "u1-main",
                "order": {
                    "token": "2885",
                    "side": "BUY",
                    "qty": 5,
                    "order_type": "LIMIT",
                    "price": "990",
                },
            },
        ),
    )
    r.add(CMD_STREAM, {"c": '{"rid": "x", "cmd": {"op": "drop_tables"}}'})
    asyncio.run(svc.step())
    rep = json.loads(r.lists[reply_key("rid-00000002")][0])
    assert rep["ok"] and rep["data"]["status"] == "FILLED"
    r.add(CMD_STREAM, envelope("rid-old00001", {"op": "cancel_all", "account_id": "u1-main"}))
    svc.wall_fn = lambda: time.time() + 120  # engine was busy/down for two minutes
    asyncio.run(svc.step())
    svc.wall_fn = time.time
    assert json.loads(r.lists[reply_key("rid-old00001")][0]) == {
        "ok": False,
        "error": EXPIRED,
    }
    assert any('"kind":"fill"' in m for m in r.published["paper:ev:u1-main"])
    # every published event is contract paper-event.v1 (Milestone D)
    for m in r.published["paper:ev:u1-main"]:
        assert PaperEventV1.model_validate_json(m).schema_version == "paper-event.v1"
    want = bus.want_from_json(r.hashes[bus.WANT]["paper-engine"])
    assert {w.token for w in want} == {"2885"} and want[0].priority == 0

    eng = get_engine()
    with eng.connect() as c:
        orders = {o.id: o.status for o in c.execute(select(M.Order.id, M.Order.status))}
        fills = c.execute(select(M.Fill.qty, M.Fill.charges_total)).all()
        ledger = c.execute(select(M.LedgerEntry.amount)).scalars().all()
        hold = c.execute(select(M.Holding.qty)).scalars().all()
    assert sorted(orders.values()) == ["FILLED", "OPEN"]
    assert fills[0].qty == 10 and fills[0].charges_total > 0
    assert sum(ledger) == svc.core.engine.accounts["u1-main"].cash  # ledger == projection
    assert hold == [10]
    f = json.loads(r.kv["paper:funds:u1-main"])
    assert D(f["cash"]) == svc.core.engine.accounts["u1-main"].cash and f["currency"] == "INR"

    svc2, _r2 = make()
    svc2.warm_start()
    a = svc2.core.engine.accounts["u1-main"]
    assert a.cash == svc.core.engine.accounts["u1-main"].cash and a.holdings["2885"].qty == 10
    assert svc2.cmd_id == svc.cmd_id
    open_id = next(k for k, v in orders.items() if v == "OPEN")
    assert svc2.core.engine.orders[open_id].price == D("990")


def test_one_failing_request_does_not_stop_the_others(
    clean_paper: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, r = make()
    for i, acc in enumerate(("u1-main", "u2-main")):
        c = {"op": "open_account", "account_id": acc, "capital": "500000"}
        r.add(CMD_STREAM, envelope(f"rid-open000{i}", c))
    asyncio.run(svc.step())
    real = svc.core.engine.cancel_all

    def cancel_all(account_id: str, now: datetime) -> int:
        if account_id == "u1-main":
            raise ValueError("planted secret detail")
        return real(account_id, now)

    monkeypatch.setattr(svc.core.engine, "cancel_all", cancel_all)
    r.add(CMD_STREAM, envelope("rid-bad00001", {"op": "cancel_all", "account_id": "u1-main"}))
    r.add(CMD_STREAM, envelope("rid-good0001", {"op": "cancel_all", "account_id": "u2-main"}))
    asyncio.run(svc.step())
    assert json.loads(r.lists[reply_key("rid-bad00001")][0]) == {
        "ok": False,
        "error": COMMAND_FAILED,
    }
    assert json.loads(r.lists[reply_key("rid-good0001")][0])["ok"] is True


def test_a_command_the_caller_gave_up_on_is_never_executed(clean_paper: None) -> None:
    """RQA-0032: the API answered "not responding" after REPLY_TIMEOUT_S; the engine wakes up later."""
    assert CMD_MAX_AGE_S < REPLY_TIMEOUT_S
    svc, r = make()
    c = {"op": "open_account", "account_id": "u1-main", "capital": "500000"}
    r.add(CMD_STREAM, envelope("rid-late0001", c))
    svc.wall_fn = lambda: time.time() + REPLY_TIMEOUT_S
    asyncio.run(svc.step())
    assert json.loads(r.lists[reply_key("rid-late0001")][0]) == {"ok": False, "error": EXPIRED}
    assert svc.core.engine.accounts == {}
