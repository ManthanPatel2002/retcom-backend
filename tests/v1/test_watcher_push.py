"""Server-side alert watcher and Web Push: endpoint allowlist, subscription API, fire-once
sweeps, engine-alert pushes, rec pushes and dead-device cleanup."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.md import bus
from sqlalchemy import select
from sqlalchemy.orm import Session

from retcom.config import get_settings
from retcom.db import get_engine
from retcom.devenv import vapid_pair
from retcom.paper import models as M
from retcom.prefs import push
from retcom.prefs.models import AlertRule, PushSubscription
from retcom.prefs.watcher import Watcher, apply_quotes, quote_ltp
from retcom.system import events as E

from .conftest import FakeRedis, login, make_user, seed_instruments

EP = "https://fcm.googleapis.com/fcm/send/abc123"
KEYS = {"p256dh": "B" + "A" * 86, "auth": "Q" * 22}


@pytest.fixture
def vapid(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    priv, pub = vapid_pair()
    monkeypatch.setenv("VAPID_PRIVATE_KEY", priv)
    monkeypatch.setenv("VAPID_PUBLIC_KEY", pub)
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("VAPID_PRIVATE_KEY")
    monkeypatch.delenv("VAPID_PUBLIC_KEY")
    get_settings.cache_clear()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str]]]:
    """Capture pushes instead of calling a push service; status per endpoint is configurable."""
    out: list[tuple[str, dict[str, str]]] = []
    codes: dict[str, int] = {}

    async def fake(sub: PushSubscription, payload: dict[str, str], s: Any) -> int:
        out.append((sub.endpoint, payload))
        return codes.get(sub.endpoint, 201)

    monkeypatch.setattr(push, "_post", fake)
    monkeypatch.setattr(push, "_codes", codes, raising=False)
    return out


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        (EP, True),
        ("https://updates.push.services.mozilla.com/wpush/v2/x", True),
        ("https://wns2-par02p.notify.windows.com/w/?token=x", True),
        ("https://web.push.apple.com/abc", True),
        ("http://fcm.googleapis.com/fcm/send/x", False),
        ("https://fcm.googleapis.com.evil.test/x", False),
        ("https://evilfcm.googleapis.com.test/x", False),
        ("https://localhost/x", False),
        ("https://127.0.0.1/x", False),
        ("https://user:pw@fcm.googleapis.com/x", False),
        ("https://fcm.googleapis.com:8443/x", False),
        ("https://fcm.googleapis.com:notaport/x", False),
        ("ftp://fcm.googleapis.com/x", False),
    ],
)
def test_endpoint_allowlist(url: str, ok: bool) -> None:
    assert push.endpoint_ok(url) is ok


def test_message_path_is_same_origin_only() -> None:
    assert push.message("t", "b", "/alerts")["url"] == "/alerts"
    assert push.message("t", "b", "https://evil.test/x")["url"] == "/"
    assert push.message("t", "b", "//evil.test/x")["url"] == "/"
    assert push.message("t" * 200, "b" * 500)["title"] == "t" * 80


def test_quote_ltp_rejects_bad_quotes() -> None:
    assert quote_ltp(json.dumps({"p": "101.5"})) == Decimal("101.5")
    for bad in (
        None,
        "",
        "not json",
        json.dumps({"p": None}),
        json.dumps({"p": "NaN"}),
        json.dumps({"p": "-1"}),
        json.dumps({"p": "0"}),
        json.dumps([1]),
    ):
        assert quote_ltp(bad) is None


def test_apply_quotes_fires_once() -> None:
    now = datetime.now(UTC)
    up = AlertRule(op="above", price=Decimal(100), active=True)
    down = AlertRule(op="below", price=Decimal(90), active=True)
    fired = apply_quotes([up, down], [json.dumps({"p": "100"}), json.dumps({"p": "95"})], now)
    assert fired == [up] and not up.active and up.triggered_price == Decimal(100) and down.active
    assert apply_quotes([up], [json.dumps({"p": "120"})], now) == []


def test_push_api_flow(api: TestClient, vapid: None) -> None:
    assert api.get("/api/v1/push/key").status_code == 401
    make_user()
    h = login(api)
    k = api.get("/api/v1/push/key").json()
    assert k["configured"] is True and k["public_key"] and k["devices"] == 0
    body = {"endpoint": EP, "keys": KEYS}
    assert api.post("/api/v1/push/subscriptions", json=body).status_code == 403  # CSRF
    for bad in (
        {**body, "endpoint": "https://127.0.0.1/x"},
        {**body, "extra": 1},
        {**body, "keys": {**KEYS, "auth": "bad key!"}},
        {"endpoint": EP},
    ):
        assert api.post("/api/v1/push/subscriptions", json=bad, headers=h).status_code == 422
    assert api.post("/api/v1/push/subscriptions", json=body, headers=h).status_code == 204
    assert api.post("/api/v1/push/subscriptions", json=body, headers=h).status_code == 204  # upsert
    assert api.get("/api/v1/push/key").json()["devices"] == 1
    assert api.post("/api/v1/push/unsubscribe", json={"endpoint": EP}, headers=h).status_code == 204
    assert api.get("/api/v1/push/key").json()["devices"] == 0


@pytest.fixture
def no_vapid(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Env beats .env: blank keys = not configured, whatever the developer's .env holds."""
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "")
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "")
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("VAPID_PRIVATE_KEY")
    monkeypatch.delenv("VAPID_PUBLIC_KEY")
    get_settings.cache_clear()


def test_push_not_configured(api: TestClient, no_vapid: None) -> None:
    make_user()
    h = login(api)
    assert api.get("/api/v1/push/key").json() == {
        "configured": False,
        "public_key": None,
        "devices": 0,
    }
    r = api.post("/api/v1/push/subscriptions", json={"endpoint": EP, "keys": KEYS}, headers=h)
    assert r.status_code == 503


def test_push_test_rate_limited(api: TestClient, vapid: None, sent: list[Any]) -> None:
    make_user()
    h = login(api)
    api.post("/api/v1/push/subscriptions", json={"endpoint": EP, "keys": KEYS}, headers=h)
    r = api.post("/api/v1/push/test", headers=h)
    assert r.status_code == 200 and r.json() == {"sent": 1} and sent[0][0] == EP
    assert api.post("/api/v1/push/test", headers=h).status_code == 429


def test_watcher_sweeps_rules_publishes_and_pushes(
    api: TestClient, redis: FakeRedis, vapid: None, sent: list[Any]
) -> None:
    seed_instruments()
    uid = make_user()
    h = login(api)
    api.post(
        "/api/v1/alerts/rules", json={"token": "2885", "op": "above", "price": "1000"}, headers=h
    )
    api.post("/api/v1/push/subscriptions", json={"endpoint": EP, "keys": KEYS}, headers=h)
    w = Watcher(get_engine(), redis)
    assert asyncio.run(w.sweep_rules()) == 0  # no quote yet
    redis.kv[bus.qkey("2885")] = json.dumps({"k": "2885", "p": "1001.5"})
    assert asyncio.run(w.sweep_rules()) == 1
    assert asyncio.run(w.sweep_rules()) == 0  # fire once
    ch, msg = redis.published[-1]
    assert ch == E.alerts_channel(uid) and json.loads(msg)["type"] == "price_alert"
    assert len(sent) == 1 and sent[0][1]["url"] == "/alerts" and "₹1001.5" in sent[0][1]["body"]
    with Session(get_engine()) as db:
        rule = db.scalars(select(AlertRule)).one()
        assert rule.active is False and rule.triggered_price == Decimal("1001.50")


def test_watcher_respects_push_pref(
    api: TestClient, redis: FakeRedis, vapid: None, sent: list[Any]
) -> None:
    seed_instruments()
    make_user()
    h = login(api)
    prefs = {
        "risk": {
            "risk_per_trade_pct": "1",
            "daily_loss_cap_pct": "2",
            "max_open_positions": 5,
            "profile": "moderate",
        },
        "notifications": {
            "toast_new_recs": True,
            "toast_price_alerts": True,
            "toast_risk_alerts": True,
            "push_price_alerts": False,
            "push_risk_alerts": True,
            "push_new_recs": True,
        },
    }
    assert api.put("/api/v1/settings", json=prefs, headers=h).status_code == 200
    api.post(
        "/api/v1/alerts/rules", json={"token": "2885", "op": "below", "price": "1000"}, headers=h
    )
    api.post("/api/v1/push/subscriptions", json={"endpoint": EP, "keys": KEYS}, headers=h)
    redis.kv[bus.qkey("2885")] = json.dumps({"p": "999"})
    assert asyncio.run(Watcher(get_engine(), redis).sweep_rules()) == 1
    assert sent == [] and redis.published  # live toast still published, no push


def test_engine_alerts_pushed_after_baseline(
    api: TestClient, redis: FakeRedis, vapid: None, sent: list[Any]
) -> None:
    uid = make_user()
    h = login(api)
    aid = api.post(
        "/api/v1/accounts", json={"name": "Main", "capital": "500000"}, headers=h
    ).json()["id"]
    api.post("/api/v1/push/subscriptions", json={"endpoint": EP, "keys": KEYS}, headers=h)
    now = datetime.now(UTC)
    row = {"account_id": aid, "ts": now, "kind": "alert", "data": {"type": "daily_loss_limit"}}
    with get_engine().begin() as c:
        c.execute(M.Alert.__table__.insert(), [row])  # backlog: not pushed
    w = Watcher(get_engine(), redis)
    assert asyncio.run(w.sweep_engine_alerts()) == 0
    with get_engine().begin() as c:
        c.execute(M.Alert.__table__.insert(), [row, {**row, "account_id": "PAOTHER"}])
    assert (
        asyncio.run(w.sweep_engine_alerts()) == 1
    )  # unknown account: skipped, baseline still advances
    assert [p[1]["body"] for p in sent] == ["daily loss limit"]
    assert redis.published[-1][0] == E.alerts_channel(uid)
    assert asyncio.run(w.sweep_engine_alerts()) == 0


def test_rec_push_and_dead_device_cleanup(
    api: TestClient, redis: FakeRedis, vapid: None, sent: list[Any]
) -> None:
    make_user()
    h = login(api)
    api.post("/api/v1/push/subscriptions", json={"endpoint": EP, "keys": KEYS}, headers=h)
    w = Watcher(get_engine(), redis)
    at = "2026-12-07T14:00:00+00:00"  # ui-event.v1: at, type and kind are required

    def ev(**kw: Any) -> dict[str, Any]:
        return {"at": at, "type": "rec", **kw}

    assert asyncio.run(w.on_rec(ev(kind="rec_expired", symbol="INFY"))) == 0
    assert asyncio.run(w.on_rec(ev(kind="rec_proposed", symbol="INFY", side="BUY"))) == 1
    assert sent[-1][1]["body"] == "BUY INFY (paper only)"
    # a payload outside the contract is ignored, never pushed
    assert asyncio.run(w.on_rec({"kind": "rec_proposed", "symbol": "INFY"})) == 0
    push._codes[EP] = 410  # type: ignore[attr-defined]
    assert asyncio.run(w.on_rec(ev(kind="rec_proposed", symbol="TCS"))) == 0
    with Session(get_engine()) as db:
        assert db.scalars(select(PushSubscription)).all() == []


def test_rec_push_accepts_the_stock_market_contract_fixture(
    api: TestClient, redis: FakeRedis, vapid: None, sent: list[Any]
) -> None:
    """The backend reads the exact events the stock-market sends (ui-event.v1 golden fixture)."""
    fixture = (
        Path(__file__).resolve().parents[3]
        / "stock-market"
        / "tests"
        / "contracts"
        / "ui_event.v1.json"
    )
    if not fixture.exists():
        pytest.skip("stock-market repo is not checked out next to backend (workspace-only check)")
    make_user()
    h = login(api)
    api.post("/api/v1/push/subscriptions", json={"endpoint": EP, "keys": KEYS}, headers=h)
    w = Watcher(get_engine(), redis)
    events = [e["data"] for e in json.loads(fixture.read_text()) if e["ch"] == E.RECS]
    assert events and [asyncio.run(w.on_rec(e)) for e in events] == [1]
    assert sent[-1][1]["body"] == "BUY ABC (paper only)"
