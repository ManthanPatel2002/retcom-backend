"""/api/v1/research/sessions: admin-only writes, idempotent start, cancel, retry rules, no leaks."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from sqlalchemy import select, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from retcom.auth.models import AuditLog, User
from retcom.db import get_engine
from retcom.research_api import router as research

from .conftest import login, make_user

URL = "/api/v1/research/sessions"


def admin(api: TestClient) -> dict[str, str]:
    uid = make_user()
    with get_engine().begin() as c:
        c.execute(update(User).where(User.id == uid).values(role="admin"))
    return login(api)


def key() -> dict[str, str]:
    return {"idempotency_key": str(uuid.uuid4())}


def start(api: TestClient, h: dict[str, str], body: dict[str, str] | None = None) -> dict[str, Any]:
    r = api.post(URL, json=body or key(), headers=h)
    assert r.status_code == 202, r.text
    out: dict[str, Any] = r.json()
    return out


def test_only_signed_in_admins_can_start(api: TestClient) -> None:
    assert api.get(f"{URL}/current").status_code == 401
    assert api.post(URL, json=key()).status_code in (401, 403)
    make_user()
    h = login(api)
    assert api.post(URL, json=key(), headers=h).status_code == 403
    sid = uuid.uuid4()
    assert api.post(f"{URL}/{sid}/cancel", headers=h).status_code == 403
    assert api.post(f"{URL}/{sid}/retry", headers=h).status_code == 403
    assert api.get(URL, headers=h).json() == {"items": []}


def test_start_needs_the_csrf_token(api: TestClient) -> None:
    admin(api)
    assert api.post(URL, json=key()).status_code == 403


def test_start_returns_at_once_and_a_double_click_is_harmless(api: TestClient) -> None:
    h, body = admin(api), key()
    first = start(api, h, body)
    assert first["created"] is True and first["worker_alive"] is False
    assert start(api, h, body) == {**first, "created": False}
    assert start(api, h)["id"] == first["id"]  # another click while one runs
    d = api.get(f"{URL}/{first['id']}", headers=h).json()
    assert d["status"] == "running" and d["can_cancel"] is True and d["trigger"] == "manual"
    assert d["stages"][0]["key"] == "readiness" and d["stages"][0]["status"] == "queued"
    assert len(d["agents"]) == 5 and {a["status"] for a in d["agents"]} == {"pending"}
    with Session(get_engine()) as s:
        assert len(s.scalars(select(adb.ResearchSession)).all()) == 1
        assert len(s.scalars(select(adb.Job)).all()) == 1
        log = s.scalars(select(AuditLog).where(AuditLog.action == "research_start")).all()
        assert len(log) == 1


def test_current_history_and_events(api: TestClient) -> None:
    h = admin(api)
    empty = api.get(f"{URL}/current", headers=h).json()
    assert empty["session"] is None and empty["market"]["label"]
    sid = start(api, h)["id"]
    assert api.get(f"{URL}/current", headers=h).json()["session"]["id"] == sid
    assert [x["id"] for x in api.get(URL, headers=h).json()["items"]] == [sid]
    ev = api.get(f"{URL}/{sid}/events", headers=h).json()["items"]
    assert ev[0]["message"].startswith("research started")
    last = ev[-1]["id"]
    assert api.get(f"{URL}/{sid}/events?after={last}", headers=h).json() == {"items": []}


def test_cancel_then_retry(api: TestClient) -> None:
    h = admin(api)
    sid = start(api, h)["id"]
    assert api.post(f"{URL}/{sid}/retry", headers=h).status_code == 409  # still running
    assert api.post(f"{URL}/{sid}/cancel", headers=h).json()["status"] == "cancelled"
    assert api.post(f"{URL}/{sid}/cancel", headers=h).status_code == 409
    r = api.post(f"{URL}/{sid}/retry", headers=h)
    assert r.status_code == 202 and api.get(f"{URL}/{sid}", headers=h).json()["status"] == "running"


@pytest.mark.parametrize(
    "body", [{}, {"idempotency_key": "x"}, {**key(), "user_id": 1}, {**key(), "force": True}]
)
def test_bad_bodies_are_refused(api: TestClient, body: dict[str, Any]) -> None:
    assert api.post(URL, json=body, headers=admin(api)).status_code == 422


def test_unknown_sessions_and_bad_ids(api: TestClient) -> None:
    h, sid = admin(api), uuid.uuid4()
    for method, path in (("get", ""), ("get", "/events"), ("post", "/cancel"), ("post", "/retry")):
        assert getattr(api, method)(f"{URL}/{sid}{path}", headers=h).status_code == 404
    assert api.get(f"{URL}/1;drop", headers=h).status_code == 422
    assert api.get(f"{URL}?limit=1000", headers=h).status_code == 422


def test_writes_are_rate_limited(api: TestClient) -> None:
    h = admin(api)
    codes = [api.post(URL, json=key(), headers=h).status_code for _ in range(8)]
    assert codes == [202] * 6 + [429] * 2


def test_a_database_without_the_tables_gives_a_plain_message(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*_a: Any, **_k: Any) -> None:
        raise ProgrammingError("SELECT secret", {}, Exception("no table"))

    monkeypatch.setattr(research.view, "latest", missing)
    r = api.get(f"{URL}/current", headers=admin(api))
    assert r.status_code == 503 and "secret" not in r.text
