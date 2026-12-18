"""Inbox: dedup + cooldown, own rows only, mark read, producers (opportunity events, providers)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from retcom_market.md import db as mdb
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from retcom.db import get_engine
from retcom.notifications import service as inbox
from retcom.notifications.models import Notification
from retcom.prefs.watcher import Watcher

from .conftest import FakeRedis, login, make_user

NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
GOLDEN = (
    Path(__file__).resolve().parents[3]
    / "stock-market"
    / "tests"
    / "contracts"
    / "opportunity_event.v1.json"
)


def count(uid: int | None = None) -> int:
    with Session(get_engine()) as db:
        q = select(func.count()).select_from(Notification)
        if uid is not None:
            q = q.where(Notification.user_id == uid)
        return int(db.scalar(q) or 0)


def add(uid: int, key: str, at: datetime, kind: inbox.Kind = "opportunity") -> bool:
    with Session(get_engine()) as db:
        n = inbox.notify(db, uid, kind, title="t", link="/scanner", dedup_key=key, now=at)
        db.commit()
        return n is not None


def test_cooldown_dedups_per_key_and_user(api: TestClient) -> None:
    a = make_user()
    b = make_user("bob@example.com")
    cd = inbox.policies()["opportunity"].cooldown
    assert add(a, "k1", NOW) and not add(a, "k1", NOW + cd - timedelta(seconds=1))
    assert add(a, "k1", NOW + cd + timedelta(seconds=1))  # cooldown over
    assert add(a, "k2", NOW) and add(b, "k1", NOW)  # other key / other user
    assert count(a) == 3 and count(b) == 1


def test_link_must_be_in_app(api: TestClient) -> None:
    uid = make_user()
    with Session(get_engine()) as db:
        for bad in ("https://evil.example/x", "//evil.example", "javascript:alert(1)"):
            with pytest.raises(ValueError):
                inbox.notify(db, uid, "job", title="t", link=bad, dedup_key="x", now=NOW)


def test_policy_file_is_valid() -> None:
    p = inbox.policies()
    assert set(p) == {"opportunity", "risk", "provider", "job"}
    assert "forming" not in p["opportunity"].states and "confirmed" in p["opportunity"].states


def test_inbox_api_own_rows_only(api: TestClient) -> None:
    assert api.get("/api/v1/notifications").status_code == 401
    a = make_user()
    b = make_user("bob@example.com")
    add(a, "a1", NOW)
    add(a, "a2", NOW, "risk")
    add(b, "b1", NOW)
    h = login(api)
    r = api.get("/api/v1/notifications", headers=h).json()
    assert r["unread"] == 2 and len(r["items"]) == 2
    assert (
        api.get("/api/v1/notifications?kind=risk", headers=h).json()["items"][0]["kind"] == "risk"
    )
    with Session(get_engine()) as db:
        bob_id = db.scalar(select(Notification.id).where(Notification.user_id == b))
    # someone else's row: not marked, not deleted, same answer as a missing row
    assert api.post("/api/v1/notifications/read", json={"ids": [bob_id]}, headers=h).json() == {
        "updated": 0
    }
    assert api.delete(f"/api/v1/notifications/{bob_id}", headers=h).status_code == 404
    assert api.post("/api/v1/notifications/read", json={"all": True}, headers=h).json() == {
        "updated": 2
    }
    assert api.get("/api/v1/notifications?unread=true", headers=h).json()["items"] == []
    first = r["items"][0]["id"]
    assert api.delete(f"/api/v1/notifications/{first}", headers=h).status_code == 204
    assert count(a) == 1 and count(b) == 1


def test_inbox_api_rejects_bad_input(api: TestClient) -> None:
    make_user()
    h = login(api)
    for path in ("?kind=spam", "?limit=500", "?before_id=0"):
        assert api.get(f"/api/v1/notifications{path}", headers=h).status_code == 422, path
    for body in ({}, {"ids": [0]}, {"ids": [1], "extra": 1}, {"ids": list(range(1, 300))}):
        assert api.post("/api/v1/notifications/read", json=body, headers=h).status_code == 422
    assert api.post("/api/v1/notifications/read", json={"all": True}).status_code in (401, 403)


def test_opportunity_events_notify_listed_states_once(api: TestClient) -> None:
    a = make_user()
    b = make_user("bob@example.com")
    redis = FakeRedis()
    w = Watcher(get_engine(), redis, now_fn=lambda: NOW)
    forming, confirmed, invalidated = json.loads(GOLDEN.read_text())
    assert asyncio.run(w.on_opportunity(forming)) == 0  # forming is off by default
    assert asyncio.run(w.on_opportunity(confirmed)) == 2  # both users
    assert asyncio.run(w.on_opportunity(confirmed)) == 0  # duplicate delivery
    assert asyncio.run(w.on_opportunity({**confirmed, "side": "BUY"})) == 0  # off-contract
    assert asyncio.run(w.on_opportunity(invalidated)) == 2
    assert count(a) == 2 and count(b) == 2
    with Session(get_engine()) as db:
        n = db.scalars(select(Notification).where(Notification.user_id == a)).first()
        assert n is not None
        assert n.title == "INFY: confirmed (Buy)" and n.body.startswith(
            "entry 1521.20, stop 1490.00"
        )
        assert n.link.startswith("/scanner?id=") and n.body.endswith("(paper only)")
    assert sum(1 for ch, _ in redis.published if ch == f"ui:alerts:{a}") == 2


def test_provider_failures_notify_with_cooldown(api: TestClient) -> None:
    a = make_user()
    with Session(get_engine()) as db, db.begin():
        db.merge(
            mdb.ProviderStatus(
                provider="marketping", enabled=True, verification="verified", state="down",
                successes=3, failures=5, reliability=Decimal("0.3750"), latency_ms=None,
                breaker="open", last_success_at=None, last_failure_at=NOW,
                last_error_code="timeout", updated_at=NOW,
            )
        )  # fmt: skip
    w = Watcher(get_engine(), FakeRedis(), now_fn=lambda: NOW)
    try:
        assert asyncio.run(w.sweep_providers()) == 1
        assert asyncio.run(w.sweep_providers()) == 0  # cooldown
        with Session(get_engine()) as db:
            n = db.scalars(select(Notification).where(Notification.user_id == a)).one()
            assert n.severity == "critical" and n.body == "last error: timeout"
    finally:
        with Session(get_engine()) as db, db.begin():
            db.execute(mdb.ProviderStatus.__table__.delete())
