"""Advisor chat operations API (M14): readiness check, admin-only metrics, and the per-turn log
line (ids and counts only, never the message text)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from retcom.advisor_chat import ops
from retcom.auth.models import User
from retcom.db import get_engine
from retcom.llm.fake import FakeProvider
from retcom.trading.bridge import get_redis
from tests.v1.conftest import login, make_user
from tests.v1.test_advisor_chat_api import chat, fake  # noqa: F401 - fixture reused

BASE = "/api/v1/advisor"


@pytest.fixture(autouse=True)
def reset_breakers() -> Iterator[None]:
    for b in (ops.LLM_BREAKER, ops.KNOWLEDGE_BREAKER):
        b.success()
    yield


def test_health_and_admin_metrics(
    api: TestClient,
    fake: FakeProvider,  # noqa: F811
    caplog: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The test DB is built with Alembic, whose fileConfig() disables loggers that already exist;
    # the app never runs Alembic in-process, so turn this one back on for the test.
    monkeypatch.setattr(logging.getLogger("retcom.advisor_chat"), "disabled", False)
    assert api.get(f"{BASE}/health").status_code == 401
    assert api.get(f"{BASE}/metrics").status_code == 401
    uid = make_user()
    h = login(api)
    r = api.get(f"{BASE}/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ready"] is True
    assert body["checks"]["database"]["ok"] and body["checks"]["chat_tables"]["ok"]
    assert set(body["checks"]) == {"database", "chat_tables", "redis", "model", "knowledge"}
    assert "key" not in str(body["checks"]["model"]).lower().replace("no api key", "")
    assert api.get(f"{BASE}/metrics").status_code == 403  # users cannot read metrics

    before = ops.METRICS.snapshot()["turns"]
    secret = "zebra-quartz-77 what is RSI?"
    with caplog.at_level(logging.INFO, logger="retcom.advisor_chat"):
        resp, evs = chat(api, h, secret)
    assert resp.status_code == 200 and evs[-1]["type"] == "done"
    lines = [r.getMessage() for r in caplog.records if "advisor_turn" in r.getMessage()]
    assert len(lines) == 1 and evs[0]["request_id"] in lines[0]
    assert "zebra-quartz" not in caplog.text  # the message text is never logged

    with get_engine().begin() as conn:
        conn.execute(update(User).where(User.id == uid).values(role="admin"))
    m = api.get(f"{BASE}/metrics")
    assert m.status_code == 200 and m.json()["turns"] == before + 1


class DownRedis:
    async def incr(self, key: str) -> int:
        raise ConnectionError("redis down")

    async def ping(self) -> bool:
        raise ConnectionError("redis down")


def test_redis_down_refuses_new_turns_cleanly(
    app: Any,
    api: TestClient,
    fake: FakeProvider,  # noqa: F811
) -> None:
    make_user()
    h = login(api)
    app.dependency_overrides[get_redis] = DownRedis
    try:
        r, _ = chat(api, h, "What is RSI?")
        assert r.status_code == 503 and "unavailable" in r.json()["detail"]
        assert "redis" not in r.text.lower()  # generic message only
        body = api.get(f"{BASE}/health").json()
        assert body["ready"] is False and body["checks"]["redis"]["ok"] is False
    finally:
        app.dependency_overrides.pop(get_redis, None)
    assert not fake.requests
