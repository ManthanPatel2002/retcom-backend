from __future__ import annotations

import json
from collections import deque
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.md import bus

from retcom.config import get_settings
from retcom.market import quotes as Q
from retcom.system import events as E
from retcom.trading import ws as wsmod

from .conftest import FakeRedis, login, make_user, seed_instruments

ORIGIN = {"origin": "http://localhost:5173"}


def q(token: str, ltp: str, close: str | None) -> str:
    return json.dumps({"k": token, "p": ltp, "c": close, "ts": datetime.now(UTC).isoformat()})


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    Q.clear_cache()


# ------------------------------------------------------------------ pure maths
@pytest.mark.parametrize(
    ("ltp", "prev", "out"),
    [
        ("24471.10", "24272.05", ("199.05", "0.82")),
        ("100", "100", ("0.00", "0.00")),
        ("99.995", "100", ("-0.01", "-0.01")),  # half-up at 2 dp on the display boundary
        ("10", "0", (None, None)),
        ("10", None, (None, None)),
    ],
)
def test_change(ltp: str, prev: str | None, out: tuple[str | None, str | None]) -> None:
    from decimal import Decimal

    assert Q.change(Decimal(ltp), None if prev is None else Decimal(prev)) == out


def test_quote_row_states() -> None:
    assert Q.quote_row("X", "X", None, None)["status"] == "missing"
    assert Q.quote_row("X", "X", "1", None)["status"] == "no_data"
    row = Q.quote_row("X", "X", "1", q("1", "105", "100"))
    assert row["status"] == "ok" and row["change_pct"] == "5.00"


# ------------------------------------------------------------------ REST
def test_indices_and_movers(api: TestClient, redis: FakeRedis) -> None:
    assert api.get("/api/v1/market/indices").status_code == 401
    make_user()
    login(api)
    seed_instruments()
    redis.kv[bus.qkey("26000")] = q("26000", "24471.10", "24272.05")
    redis.kv[bus.qkey("2885")] = q("2885", "1010", "1000")
    body = api.get("/api/v1/market/indices").json()
    nifty = body["rows"][0]
    assert nifty["key"] == "NIFTY" and nifty["status"] == "ok" and nifty["change_pct"] == "0.82"
    assert {r["status"] for r in body["rows"][1:]} == {"missing"}  # not in the test master
    assert any(k.startswith(Q.WANT_KEY) for k in redis.hashes[bus.WANT])
    mv = api.get("/api/v1/market/movers?n=3").json()
    assert [g["key"] for g in mv["gainers"]] == ["RELIANCE"] and mv["losers"] == []
    assert api.get("/api/v1/market/movers?n=99").status_code == 422


# ------------------------------------------------------------------ WebSocket channels
class PubSub:
    def __init__(self) -> None:
        self.channels: list[str] = []
        self.queue: deque[dict[str, Any]] = deque()

    async def subscribe(self, ch: str) -> None:
        self.channels.append(ch)

    async def get_message(self, ignore_subscribe_messages: bool, timeout: float) -> Any:
        return self.queue.popleft() if self.queue else None

    async def aclose(self) -> None:
        pass


class WsRedis(FakeRedis):
    def __init__(self) -> None:
        super().__init__()
        self.ps = PubSub()

    def pubsub(self) -> PubSub:
        return self.ps


@pytest.fixture
def wsr(monkeypatch: pytest.MonkeyPatch) -> WsRedis:
    r = WsRedis()
    monkeypatch.setattr(wsmod, "ws_redis", lambda: r)
    monkeypatch.setattr(get_settings(), "cors_origins", [ORIGIN["origin"]])
    return r


def test_ws_sub_channels(api: TestClient, wsr: WsRedis) -> None:
    uid = make_user()
    login(api)
    seed_instruments()
    wsr.kv[bus.qkey("26000")] = q("26000", "24471.10", "24272.05")
    with api.websocket_connect("/api/v1/ws", headers=ORIGIN) as s:
        s.send_json({"op": "sub", "ch": "nope"})
        assert s.receive_json() == {"error": "unknown channel"}
        s.send_json({"op": "sub", "ch": "indices"})
        msg = s.receive_json()
        assert msg["ch"] == "indices" and "ts" in msg
        assert msg["data"][0]["key"] == "NIFTY" and msg["data"][0]["group"] == "headline"
        s.send_json({"op": "sub", "ch": "alerts"})
        s.send_json({"op": "sub", "ch": "agent"})
        s.send_json({"op": "sub", "ch": "system"})
        got = s.receive_json()
        assert got["ch"] == "system" and got["data"]["broker"]["mode"] == "paper_only"
        assert E.alerts_channel(uid) in wsr.ps.channels and E.AGENT in wsr.ps.channels
        wsr.ps.queue.append(
            {"type": "message", "channel": E.AGENT, "data": json.dumps({"type": "run", "x": 1})}
        )
        got = s.receive_json()
        assert got["ch"] == "agent" and got["data"] == {"type": "run", "x": 1}
