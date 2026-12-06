"""Phase 6/7 APIs: settings, price alerts, engine alerts, screener, graded journal."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.md import bus

from retcom.db import get_engine
from retcom.market import quotes as Q
from retcom.paper import models as M
from retcom.prefs.watcher import hit

from .conftest import FakeRedis, login, make_user, seed_instruments


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    Q.clear_cache()


def q(token: str, ltp: str, close: str | None = None) -> str:
    return json.dumps({"k": token, "p": ltp, "c": close, "ts": datetime.now(UTC).isoformat()})


def test_settings_defaults_update_and_validation(api: TestClient) -> None:
    assert api.get("/api/v1/settings").status_code == 401
    make_user()
    h = login(api)
    d = api.get("/api/v1/settings").json()
    assert d["risk"]["risk_per_trade_pct"] == "1" and d["updated_at"] is None
    body: dict[str, Any] = {
        "risk": {
            "risk_per_trade_pct": "0.5",
            "daily_loss_cap_pct": "2",
            "max_open_positions": 3,
            "profile": "conservative",
        },
        "notifications": {
            "toast_new_recs": False,
            "toast_price_alerts": True,
            "toast_risk_alerts": True,
        },
    }
    assert api.put("/api/v1/settings", json=body).status_code == 403  # CSRF
    r = api.put("/api/v1/settings", json=body, headers=h)
    assert r.status_code == 200 and r.json()["risk"]["risk_per_trade_pct"] == "0.5"
    assert api.get("/api/v1/settings").json()["notifications"]["toast_new_recs"] is False
    for bad in (
        {**body, "extra": 1},
        {**body, "risk": {**body["risk"], "risk_per_trade_pct": "5"}},
        {**body, "risk": {**body["risk"], "profile": "yolo"}},
        {**body, "risk": {**body["risk"], "risk_per_trade_pct": "0.555"}},
    ):
        assert api.put("/api/v1/settings", json=bad, headers=h).status_code == 422


def test_hit() -> None:
    assert hit("above", Decimal(100), Decimal(100)) and not hit("above", Decimal(100), Decimal(99))
    assert hit("below", Decimal(100), Decimal(99)) and not hit("below", Decimal(100), Decimal(101))


def test_price_alerts_fire_once_and_are_owner_scoped(api: TestClient, redis: FakeRedis) -> None:
    make_user()
    make_user("bob@example.com")
    h = login(api)
    seed_instruments()
    assert (
        api.post(
            "/api/v1/alerts/rules", json={"token": "999", "op": "above", "price": "1"}, headers=h
        ).status_code
        == 404
    )
    assert (
        api.post(
            "/api/v1/alerts/rules", json={"token": "2885", "op": "up", "price": "1"}, headers=h
        ).status_code
        == 422
    )
    r = api.post(
        "/api/v1/alerts/rules",
        json={"token": "2885", "op": "above", "price": "1005.00", "note": "breakout"},
        headers=h,
    )
    assert r.status_code == 201 and r.json()["symbol"] == "RELIANCE-EQ"
    rid = r.json()["id"]
    redis.kv[bus.qkey("2885")] = q("2885", "1000")
    assert api.get("/api/v1/alerts").json()["rules"][0]["active"] is True
    redis.kv[bus.qkey("2885")] = q("2885", "1010.5")
    rule = api.get("/api/v1/alerts").json()["rules"][0]
    assert rule["active"] is False and rule["triggered_price"] == "1010.50"
    redis.kv[bus.qkey("2885")] = q("2885", "900")
    assert (
        api.get("/api/v1/alerts").json()["rules"][0]["triggered_price"] == "1010.50"
    )  # fires once
    api.post("/api/v1/auth/logout", headers=h)
    h2 = login(api, "bob@example.com")
    assert api.get("/api/v1/alerts").json()["rules"] == []
    assert api.delete(f"/api/v1/alerts/rules/{rid}", headers=h2).status_code == 404
    api.post("/api/v1/auth/logout", headers=h2)
    h = login(api)
    assert api.delete(f"/api/v1/alerts/rules/{rid}", headers=h).status_code == 204


def test_engine_alerts_only_own_accounts(api: TestClient) -> None:
    make_user()
    h = login(api)
    aid = api.post(
        "/api/v1/accounts", json={"name": "Main", "capital": "500000"}, headers=h
    ).json()["id"]
    now = datetime.now(UTC)
    with get_engine().begin() as c:
        c.execute(
            M.Alert.__table__.insert(),
            [
                {
                    "account_id": aid,
                    "ts": now,
                    "kind": "alert",
                    "data": {"type": "daily_loss_limit"},
                },
                {"account_id": "PAOTHER", "ts": now, "kind": "alert", "data": {"type": "x"}},
            ],
        )
    eng = api.get("/api/v1/alerts").json()["engine"]
    assert [e["data"]["type"] for e in eng] == ["daily_loss_limit"]
    assert api.get("/api/v1/alerts?limit=500").status_code == 422


def test_screener_lists_universe_with_quotes(api: TestClient, redis: FakeRedis) -> None:
    assert api.get("/api/v1/market/screener").status_code == 401
    make_user()
    login(api)
    seed_instruments()
    redis.kv[bus.qkey("2885")] = q("2885", "990", "1000")
    d = api.get("/api/v1/market/screener").json()
    assert [r["key"] for r in d["rows"]] == ["RELIANCE"] and d["rows"][0]["change_pct"] == "-1.00"
    assert d["rows"][0]["sector"]


def _fill(aid: str, i: int, side: str, px: str, tag: str = "") -> dict[str, Any]:
    return {
        "id": f"PF{i:08d}",
        "order_id": f"PO{i:08d}",
        "account_id": aid,
        "token": "2885",
        "side": side,
        "qty": 10,
        "price": Decimal(px),
        "product": "CNC",
        "tag": tag,
        "charges": {},
        "charges_total": Decimal(5),
        "currency": "INR",
        "ts": datetime.now(UTC) - timedelta(minutes=10 - i),
    }


def test_journal_endpoint(api: TestClient) -> None:
    make_user()
    make_user("bob@example.com")
    h = login(api)
    seed_instruments()
    aid = api.post(
        "/api/v1/accounts", json={"name": "Main", "capital": "500000"}, headers=h
    ).json()["id"]
    with get_engine().begin() as c:
        c.execute(
            M.Fill.__table__.insert(), [_fill(aid, 1, "BUY", "1000"), _fill(aid, 2, "SELL", "1020")]
        )
    d = api.get(f"/api/v1/accounts/{aid}/journal").json()
    row = d["items"][0]
    assert row["symbol"] == "RELIANCE-EQ" and row["grade"] == "-" and row["net_pnl"] == "190.00"
    assert d["summary"]["trades"] == 1 and d["summary"]["discipline_pct"] is None
    assert api.get(f"/api/v1/accounts/{aid}/journal?days=0").status_code == 422
    api.post("/api/v1/auth/logout", headers=h)
    login(api, "bob@example.com")
    assert api.get(f"/api/v1/accounts/{aid}/journal").status_code == 404
