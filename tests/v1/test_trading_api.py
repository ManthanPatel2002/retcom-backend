from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

from fastapi.testclient import TestClient
from retcom_market.md import bus

from retcom.db import get_engine
from retcom.paper import models as M

from .conftest import FakeBridge, FakeRedis, login, make_user, quote_json, seed_instruments


def _account(api: TestClient, h: dict[str, str]) -> str:
    r = api.post("/api/v1/accounts", json={"name": "Main", "capital": "500000"}, headers=h)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def test_account_lifecycle_and_order_commands(api: TestClient, bridge: FakeBridge) -> None:
    make_user()
    h = login(api)
    aid = _account(api, h)
    assert bridge.sent[0] == {"op": "open_account", "account_id": aid, "capital": "500000"}
    assert [a["id"] for a in api.get("/api/v1/accounts").json()] == [aid]
    r = api.post(
        f"/api/v1/accounts/{aid}/orders",
        headers=h,
        json={
            "order": {
                "token": "2885",
                "side": "BUY",
                "qty": 10,
                "order_type": "LIMIT",
                "price": "1000",
                "exits": {"target": "1050", "stop": "980"},
            },
            "client_key": "abc-1",
        },
    )
    assert r.status_code == 201
    sent = bridge.sent[-1]
    assert sent["op"] == "place" and sent["order"]["exits"]["target"] == "1050"
    api.patch(f"/api/v1/accounts/{aid}/orders/PO00000001", headers=h, json={"price": "999"})
    api.delete(f"/api/v1/accounts/{aid}/orders/PO00000001", headers=h)
    api.post(f"/api/v1/accounts/{aid}/orders/cancel-all", headers=h)
    api.post(
        f"/api/v1/accounts/{aid}/positions/close",
        headers=h,
        json={"token": "2885", "product": "MIS"},
    )
    assert [c["op"] for c in bridge.sent[2:]] == ["modify", "cancel", "cancel_all", "close"]


def test_strict_input_rejects_unknown_fields_and_bad_values(api: TestClient) -> None:
    make_user()
    h = login(api)
    aid = _account(api, h)
    bad = [
        {"order": {"token": "2885", "side": "BUY", "qty": 10}, "account_id": "u9-x"},
        {"order": {"token": "2885", "side": "BUY", "qty": -1}},
        {"order": {"token": "2885;", "side": "BUY", "qty": 1}},
        {"order": {"token": "2885", "side": "HOLD", "qty": 1}},
        {"order": {"token": "2885", "side": "BUY", "qty": 1, "price": "-5"}},
    ]
    for body in bad:
        r = api.post(f"/api/v1/accounts/{aid}/orders", headers=h, json=body)
        assert r.status_code == 422, body
        assert "2885;" not in r.text  # never echo submitted values


def test_other_users_account_is_invisible(api: TestClient, bridge: FakeBridge) -> None:
    make_user("alice@example.com")
    make_user("bob@example.com")
    h = login(api, "alice@example.com")
    aid = _account(api, h)
    api.cookies.clear()
    hb = login(api, "bob@example.com")
    n = len(bridge.sent)
    for method, path, body in [
        ("get", f"/api/v1/accounts/{aid}/funds", None),
        ("get", f"/api/v1/accounts/{aid}/orders", None),
        ("get", f"/api/v1/accounts/{aid}/ledger", None),
        (
            "post",
            f"/api/v1/accounts/{aid}/orders",
            {"order": {"token": "2885", "side": "BUY", "qty": 1}},
        ),
        ("delete", f"/api/v1/accounts/{aid}/orders/PO00000001", None),
    ]:
        r = api.request(method.upper(), path, headers=hb, json=body)
        assert r.status_code == 404, (method, path)
    assert len(bridge.sent) == n  # nothing reached the engine
    assert api.get("/api/v1/accounts").json() == []


def test_views_read_engine_projections(api: TestClient, redis: FakeRedis) -> None:
    make_user()
    h = login(api)
    aid = _account(api, h)
    now = datetime.now(UTC)
    with get_engine().begin() as c:
        c.execute(
            M.LedgerEntry.__table__.insert(),
            [
                {
                    "account_id": aid,
                    "seq": 0,
                    "ts": now,
                    "kind": "DEPOSIT",
                    "amount": Decimal(500000),
                    "currency": "INR",
                    "ref": "",
                    "note": "opening",
                },
                {
                    "account_id": aid,
                    "seq": 1,
                    "ts": now,
                    "kind": "CHARGES",
                    "amount": Decimal("-23.68"),
                    "currency": "INR",
                    "ref": "",
                    "note": "charges",
                },
            ],
        )
        c.execute(
            M.Fill.__table__.insert(),
            [
                {
                    "id": "PF00000001",
                    "order_id": "PO00000001",
                    "account_id": aid,
                    "token": "2885",
                    "side": "BUY",
                    "qty": 10,
                    "price": Decimal("1000.05"),
                    "product": "CNC",
                    "tag": "",
                    "charges": {"stt": "10.00", "gst": "13.68"},
                    "charges_total": Decimal("23.68"),
                    "currency": "INR",
                    "ts": now,
                }
            ],
        )
    funds = api.get(f"/api/v1/accounts/{aid}/funds").json()
    assert funds["stale"] == "1" and Decimal(funds["cash"]) == Decimal("499976.32")
    live = {
        "schema_version": "paper-funds.v1",
        "stale": "0",
        "currency": "INR",
        "cash": "1",
        "margin_used": "0",
        "available": "1",
        "equity": "1",
        "day_pnl": "0",
        "kill_switch": "0",
        "daily_loss_breached": "0",
    }
    redis.kv[f"paper:funds:{aid}"] = json.dumps(live)
    assert api.get(f"/api/v1/accounts/{aid}/funds").json() == live
    # Milestone E: a view that breaks paper-funds.v1 is never served; the ledger view is
    redis.kv[f"paper:funds:{aid}"] = json.dumps({"cash": "1", "available": "1"})
    broken = api.get(f"/api/v1/accounts/{aid}/funds").json()
    assert broken["stale"] == "1" and Decimal(broken["cash"]) == Decimal("499976.32")
    assert api.get(f"/api/v1/accounts/{aid}/trades").json()[0]["qty"] == 10
    ch = api.get(f"/api/v1/accounts/{aid}/reports/charges").json()
    assert ch == {"stt": "10.00", "gst": "13.68", "total": "23.68"}
    day = api.get(f"/api/v1/accounts/{aid}/reports/daywise").json()
    assert day[0]["charges"] == "-23.68" and day[0]["net"] == "-23.68"
    led = api.get(f"/api/v1/accounts/{aid}/ledger?limit=1").json()
    assert len(led) == 1 and led[0]["seq"] == 1


def test_market_search_chain_payoff_watchlists(api: TestClient, redis: FakeRedis) -> None:
    make_user()
    h = login(api)
    seed_instruments()
    res = api.get("/api/v1/instruments/search?q=REL").json()
    assert res[0]["symbol"] == "RELIANCE-EQ"
    assert api.get("/api/v1/instruments/search?q=%27%3B--").status_code == 422
    redis.kv[bus.qkey("26000")] = quote_json("26000", "25710")
    redis.kv[bus.qkey("41000")] = quote_json("41000", "320")
    chain = api.get("/api/v1/option-chain/NIFTY?strikes=2").json()
    assert chain["spot"] == "25710" and len(chain["rows"]) == 3
    row = next(r for r in chain["rows"] if r["strike"] == "25700.000000")
    assert row["CE"]["ltp"] == "320" and 0 < row["CE"]["delta"] < 1 and row["CE"]["iv"] > 0
    assert "chain:1" in redis.hashes[bus.WANT]
    q = api.get("/api/v1/quotes?tokens=26000,41000,999").json()
    assert q["26000"]["p"] == "25710" and q["999"] is None
    pay = api.post(
        "/api/v1/payoff",
        headers=h,
        json={
            "spot": "25710",
            "legs": [
                {"token": "41000", "side": "BUY", "qty": 65, "price": "120"},
                {"token": "42000", "side": "SELL", "qty": 65, "price": "60"},
            ],
        },
    )
    assert pay.status_code == 200 and pay.json()["max_loss"] == "-3900.00"
    pj = pay.json()
    assert pj["margin_est"] is not None and Decimal(pj["margin_est"]) >= Decimal(3900)
    assert pj["pop_pct"] is None or 0 <= pj["pop_pct"] <= 100
    assert "summary" in chain and chain["summary"]["strikes_used"] == 3
    assert chain["summary"]["iv"]["status"] in ("insufficient_history", "no_atm_iv")
    w = api.post("/api/v1/watchlists", headers=h, json={"name": "Main"}).json()
    assert (
        api.post(
            f"/api/v1/watchlists/{w['id']}/items", headers=h, json={"token": "2885"}
        ).status_code
        == 201
    )
    assert (
        api.post(
            f"/api/v1/watchlists/{w['id']}/items", headers=h, json={"token": "777"}
        ).status_code
        == 422
    )
    lists = api.get("/api/v1/watchlists").json()
    assert lists[0]["items"] == [{"token": "2885", "symbol": "RELIANCE-EQ", "exchange": "NSE"}]
    assert bus.want_from_json(redis.hashes[bus.WANT]["watch:1"])[0].token == "2885"


def test_rec_tag_must_name_a_known_recommendation(api: TestClient, bridge: FakeBridge) -> None:
    make_user()
    h = login(api)
    aid = _account(api, h)
    base = {"token": "2885", "side": "BUY", "qty": 1}
    unknown = {"order": {**base, "tag": "rec:00000000-0000-0000-0000-000000000000"}}
    r = api.post(f"/api/v1/accounts/{aid}/orders", headers=h, json=unknown)
    assert r.status_code == 422
    r = api.post(
        f"/api/v1/accounts/{aid}/orders", headers=h, json={"order": {**base, "tag": "rec:bad"}}
    )
    assert r.status_code == 422
    r = api.post(
        f"/api/v1/accounts/{aid}/orders", headers=h, json={"order": {**base, "tag": "manual"}}
    )
    assert r.status_code == 201
