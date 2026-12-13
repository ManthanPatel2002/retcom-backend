"""Advisor chat API: auth and CSRF, strict bodies, the SSE stream end to end on the scripted
provider, persistence and ownership (404 for other users), deletes, preferences, feedback,
limits, request ids. The Claude API is never called."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from retcom.advisor_chat import router as chat_router
from retcom.config import get_settings
from retcom.llm.fake import FakeProvider, FakeTurn
from retcom.llm.provider import LLMError
from tests.advisor_chat.test_tools import StubKnowledge
from tests.v1.conftest import login, make_user

URL = "/api/v1/advisor/chat"


@pytest.fixture
def fake(app: Any) -> Iterator[FakeProvider]:
    p = FakeProvider([FakeTurn("RSI compares average gains and losses [E1]. Research only.")] * 6)
    app.dependency_overrides[chat_router.provider_factory] = lambda: lambda: p
    app.dependency_overrides[chat_router.knowledge] = lambda: StubKnowledge()
    yield p
    app.dependency_overrides.pop(chat_router.provider_factory, None)
    app.dependency_overrides.pop(chat_router.knowledge, None)


def events(text: str) -> list[dict[str, Any]]:
    out = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        data = json.loads(lines["data"])
        assert lines["event"] == data["type"]
        out.append(data)
    return out


def chat(
    api: TestClient, h: dict[str, str], message: str, conv: str | None = None
) -> tuple[Any, list[dict[str, Any]]]:
    body: dict[str, Any] = {"message": message}
    if conv:
        body["conversation_id"] = conv
    r = api.post(URL, json=body, headers=h)
    return r, (events(r.text) if r.status_code == 200 else [])


def test_auth_csrf_and_strict_bodies(api: TestClient, fake: FakeProvider) -> None:
    assert api.post(URL, json={"message": "hi"}).status_code == 401
    assert api.get("/api/v1/advisor/conversations").status_code == 401
    make_user()
    h = login(api)
    assert api.post(URL, json={"message": "hi"}).status_code == 403  # no CSRF header
    for bad in (
        {"message": "hi", "user_id": 2},
        {"message": ""},
        {"message": "x" * 2001},
        {"message": "hi", "conversation_id": "../etc"},
    ):
        assert api.post(URL, json=bad, headers=h).status_code == 422, bad
    assert not fake.requests


def test_stream_persists_and_reads_back(api: TestClient, fake: FakeProvider) -> None:
    make_user()
    h = login(api)
    r, evs = chat(api, h, "What is RSI?")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert len(r.headers["x-request-id"]) >= 8
    kinds = [e["type"] for e in evs]
    assert kinds[0] == "meta" and kinds[-1] == "done" and "validation" in kinds
    done = evs[-1]
    assert done["message_id"] and done["analysis_id"] and "[E1]" in done["final_text"]
    cid = evs[0]["conversation_id"]
    lst = api.get("/api/v1/advisor/conversations").json()
    assert [c["id"] for c in lst["items"]] == [cid] and lst["next_before"] is None
    conv = api.get(f"/api/v1/advisor/conversations/{cid}").json()
    assert [m["role"] for m in conv["messages"]] == ["user", "assistant"]
    assert conv["messages"][1]["analysis_id"] == done["analysis_id"]
    a = api.get(f"/api/v1/advisor/analysis/{done['analysis_id']}").json()
    assert a["intent"] == "concept_explain" and a["evidence"][0]["kind"] == "kb"
    # the second turn continues the same conversation with history
    _, evs2 = chat(api, h, "and how is it used?", cid)
    assert evs2[0]["conversation_id"] == cid
    assert fake.requests[-1].messages[0]["content"][0]["text"] == "What is RSI?"


def test_other_users_get_404(api: TestClient, fake: FakeProvider) -> None:
    make_user()
    make_user("bob@example.com")
    ha = login(api)
    _, evs = chat(api, ha, "What is RSI?")
    cid, mid, aid = evs[0]["conversation_id"], evs[-1]["message_id"], evs[-1]["analysis_id"]
    hb = login(api, "bob@example.com")
    assert api.get(f"/api/v1/advisor/conversations/{cid}").status_code == 404
    assert api.get(f"/api/v1/advisor/analysis/{aid}").status_code == 404
    assert api.delete(f"/api/v1/advisor/conversations/{cid}", headers=hb).status_code == 404
    assert (
        api.post(
            "/api/v1/advisor/feedback", json={"message_id": int(mid), "rating": 1}, headers=hb
        ).status_code
        == 404
    )
    r, _ = chat(api, hb, "What is RSI?", cid)
    assert r.status_code == 404
    assert api.get("/api/v1/advisor/conversations").json()["items"] == []


def test_delete_feedback_and_preferences(api: TestClient, fake: FakeProvider) -> None:
    make_user()
    h = login(api)
    _, evs = chat(api, h, "What is RSI?")
    cid, mid = evs[0]["conversation_id"], int(evs[-1]["message_id"])
    fb = {"message_id": mid, "rating": -1, "reason": "too_long", "comment": "shorter please"}
    assert api.post("/api/v1/advisor/feedback", json=fb, headers=h).status_code == 204
    bad = {**fb, "reason": "because"}
    assert api.post("/api/v1/advisor/feedback", json=bad, headers=h).status_code == 422
    assert api.delete(f"/api/v1/advisor/conversations/{cid}", headers=h).status_code == 204
    assert api.get(f"/api/v1/advisor/conversations/{cid}").status_code == 404
    _, evs = chat(api, h, "I am a conservative long-term investor, no F&O")
    assert evs[-1]["final_text"].startswith("Saved:")
    p = api.get("/api/v1/advisor/preferences").json()
    assert p["set"] and p["risk_tolerance"] == "low" and p["fno_allowed"] is False
    assert api.delete("/api/v1/advisor/preferences", headers=h).status_code == 204
    assert api.get("/api/v1/advisor/preferences").json() == {"set": False}
    assert api.delete("/api/v1/advisor/conversations", headers=h).json() == {"deleted": 1}


def test_daily_limit(api: TestClient, app: Any, fake: FakeProvider) -> None:
    s = get_settings().model_copy(update={"advisor_daily_limit": 1})
    app.dependency_overrides[get_settings] = lambda: s
    try:
        make_user()
        h = login(api)
        assert chat(api, h, "What is RSI?")[0].status_code == 200
        r, _ = chat(api, h, "What is MACD?")
        assert r.status_code == 429 and "Daily limit" in r.json()["detail"]
        q = api.get("/api/v1/advisor/chat/quota").json()
        assert q["used_today"] == 1 and q["daily_limit"] == 1
    finally:
        app.dependency_overrides.pop(get_settings, None)


def test_model_outage_still_answers_and_saves(api: TestClient, app: Any) -> None:
    p = FakeProvider([FakeTurn(error=LLMError("overloaded", "upstream 529 at host x"))])
    app.dependency_overrides[chat_router.provider_factory] = lambda: lambda: p
    app.dependency_overrides[chat_router.knowledge] = lambda: StubKnowledge()
    try:
        make_user()
        h = login(api)
        _, evs = chat(api, h, "What is RSI?")
        done = evs[-1]
        assert done["degraded"] and done["message_id"] and "529" not in json.dumps(evs)
    finally:
        app.dependency_overrides.pop(chat_router.provider_factory, None)
        app.dependency_overrides.pop(chat_router.knowledge, None)


def test_agents_hide_admin_tools(api: TestClient) -> None:
    make_user()
    login(api)
    body = api.get("/api/v1/advisor/agents").json()
    names = {t["name"] for t in body["tools"]}
    assert "request_backtest" not in names and "get_technicals" in names
    assert [s["id"] for s in body["specialists"]] == [
        "technical",
        "fundamental",
        "news",
        "fundtech",
        "options",
    ]


def test_request_id_header(api: TestClient) -> None:
    r = api.get("/api/v1/health", headers={"X-Request-ID": "client-req-0001"})
    assert r.headers["x-request-id"] == "client-req-0001"
    r = api.get("/api/v1/health", headers={"X-Request-ID": "bad id\r\nx"})
    assert r.headers["x-request-id"] != "bad id\r\nx" and len(r.headers["x-request-id"]) == 32
