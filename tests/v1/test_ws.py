from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.md import bus
from starlette.websockets import WebSocketDisconnect

from retcom.config import get_settings
from retcom.trading import ws as wsmod

from .conftest import FakeRedis, login, make_user, quote_json

ORIGIN = {"origin": "http://localhost:5173"}


class PubSub:
    async def subscribe(self, ch: str) -> None:
        self.ch = ch

    async def get_message(self, ignore_subscribe_messages: bool, timeout: float) -> None:
        return None

    async def aclose(self) -> None:
        pass


class WsRedis(FakeRedis):
    def pubsub(self) -> PubSub:
        return PubSub()


@pytest.fixture
def wsr(monkeypatch: pytest.MonkeyPatch) -> WsRedis:
    r = WsRedis()
    monkeypatch.setattr(wsmod, "ws_redis", lambda: r)
    monkeypatch.setattr(get_settings(), "cors_origins", [ORIGIN["origin"]])
    return r


def test_ws_requires_cookie_and_origin(api: TestClient, wsr: Any) -> None:
    with (
        pytest.raises(WebSocketDisconnect),
        api.websocket_connect("/api/v1/ws", headers=ORIGIN) as s,
    ):
        s.receive_json()
    make_user()
    login(api)
    with (
        pytest.raises(WebSocketDisconnect),
        api.websocket_connect("/api/v1/ws", headers={"origin": "https://evil.example"}) as s,
    ):
        s.receive_json()


def test_ws_quotes_and_account_ownership(api: TestClient, wsr: WsRedis) -> None:
    make_user()
    login(api)
    wsr.kv[bus.qkey("2885")] = quote_json("2885", "1000")
    with api.websocket_connect("/api/v1/ws", headers=ORIGIN) as s:
        s.send_json({"op": "quotes", "tokens": ["2885"]})
        msg = s.receive_json()
        assert msg["ch"] == "quotes" and msg["data"]["2885"]["p"] == "1000"
        s.send_json({"op": "account", "account_id": "u99-someone-1"})
        assert s.receive_json() == {"error": "account not found"}
        s.send_json({"op": "quotes", "tokens": ["1; DROP"]})
        assert s.receive_json() == {"error": "bad tokens"}
