from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from retcom_market.md import bus

from retcom.system.health import feed_state
from tests.v1.conftest import FakeRedis, login, make_user

NOW = datetime(2026, 12, 8, 5, 0, tzinfo=UTC)  # 10:30 IST, market open


def raw(**kw: str) -> dict[str, str]:
    base = {
        "updated": NOW.isoformat(),
        "connected": "1",
        "subscribed": "40",
        "source": "live",
        "last_tick": NOW.isoformat(),
    }
    base.update(kw)
    return base


def test_feed_live() -> None:
    assert feed_state(raw(), True, NOW).state == "live"


def test_feed_stale_when_no_recent_tick() -> None:
    old = (NOW - timedelta(seconds=11)).isoformat()
    assert feed_state(raw(last_tick=old), True, NOW).state == "stale"


def test_feed_down_when_status_old_or_missing() -> None:
    assert feed_state({}, True, NOW).state == "down"
    old = (NOW - timedelta(seconds=31)).isoformat()
    assert feed_state(raw(updated=old), False, NOW).state == "down"


def test_feed_idle_when_market_closed() -> None:
    assert feed_state(raw(connected="0"), False, NOW).state == "idle"
    assert feed_state(raw(), False, NOW).state == "idle"


def test_feed_replay_and_bad_values() -> None:
    f = feed_state(raw(source="replay", connected="x", last_tick="nope"), True, NOW)
    assert f.state == "replay" and f.connected == 0 and f.last_tick is None
    assert feed_state(raw(source="evil"), True, NOW).source == "live"


def test_system_status_needs_login(api: TestClient) -> None:
    assert api.get("/api/v1/system/status").status_code == 401
    assert api.get("/api/v1/market/status").status_code == 401


def test_system_status_shape_without_secrets(api: TestClient, redis: FakeRedis) -> None:
    make_user()
    login(api)
    redis.hashes[bus.STATUS] = raw(updated=datetime.now(UTC).isoformat())
    r = api.get("/api/v1/system/status")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"market", "feed", "broker", "advisor", "news", "ask", "trading_mode"}
    assert body["broker"]["mode"] == "paper_only"
    assert body["trading_mode"] == "paper"
    assert body["advisor"] == {"available": True, "last_run": None}
    assert "key" not in str(body["ask"]).lower().replace("configured", "")
    assert body["market"]["phase"] in {
        "weekend",
        "holiday",
        "closed",
        "pre_open",
        "pre_open_match",
        "open",
        "closing_auction",
        "post_close",
    }


def test_market_status(api: TestClient) -> None:
    make_user()
    login(api)
    body = api.get("/api/v1/market/status").json()
    assert body["holiday_list_verified"] is False
    assert body["next_open"] > body["last_close"]


def test_settings_refuse_any_trading_mode_but_paper(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    from retcom.config import Settings

    monkeypatch.setenv("TRADING_MODE", "paper")
    assert Settings(database_url="postgresql://x/y").trading_mode == "paper"
    for bad in ("live", "real", ""):
        monkeypatch.setenv("TRADING_MODE", bad)
        with pytest.raises(ValidationError):
            Settings(database_url="postgresql://x/y")
