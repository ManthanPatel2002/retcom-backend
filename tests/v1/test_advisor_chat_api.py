"""Advisor chat API: auth and CSRF, strict bodies, the SSE stream end to end on the scripted
provider, persistence and ownership (404 for other users), deletes, preferences, feedback,
limits, request ids. OpenRouter is never called."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from retcom.advisor_chat import router as chat_router
from retcom.config import get_settings
from retcom.db import get_engine
from retcom.llm.fake import FakeProvider, FakeTurn
from retcom.llm.provider import LLMError
from tests.advisor_chat.test_tools import StubKnowledge
from tests.v1.conftest import login, make_user
from tests.v1.test_advisor_api import add_rec, clean_advisor  # noqa: F401 - fixture reused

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


# ── the idea open on the page ───────────────────────────────────────────────────────────────────
def _rec(symbol: str = "TATAMOTORS") -> str:
    with Session(get_engine()) as s:
        return add_rec(s, symbol=symbol)


def test_open_idea_is_read_first_without_private_amounts(
    api: TestClient, fake: FakeProvider
) -> None:
    rid = _rec()
    make_user()
    h = login(api)
    r = api.post(URL, json={"message": "Why was this picked?", "rec_id": rid}, headers=h)
    evs = events(r.text)
    plan = next(e for e in evs if e["type"] == "plan")
    assert "TATAMOTORS" in json.dumps(plan)
    sent = json.dumps([m.messages for m in fake.requests])
    assert "get_idea" in sent and "962" in sent and "938" in sent
    assert "480" not in sent and '\\"quantity\\"' not in sent  # risk in rupees, size
    assert evs[-1]["type"] == "done"


def test_open_idea_levels_are_in_the_plain_summary(api: TestClient, app: Any) -> None:
    p = FakeProvider([FakeTurn(error=LLMError("rate_limited"))])
    app.dependency_overrides[chat_router.provider_factory] = lambda: lambda: p
    app.dependency_overrides[chat_router.knowledge] = lambda: StubKnowledge()
    try:
        rid = _rec()
        make_user()
        body = {"message": "Why was this picked?", "rec_id": rid}
        text = events(api.post(URL, json=body, headers=login(api)).text)[-1]["final_text"]
        assert "TATAMOTORS idea: entry 962.00, stop 938.00, targets 1010.00" in text
    finally:
        app.dependency_overrides.pop(chat_router.provider_factory, None)
        app.dependency_overrides.pop(chat_router.knowledge, None)


def test_open_idea_bad_or_unknown_id(api: TestClient, fake: FakeProvider) -> None:
    make_user()
    h = login(api)
    gone = "00000000-0000-4000-8000-000000000000"
    for rec_id, status in (("../x", 422), (gone, 404)):
        r = api.post(URL, json={"message": "Why?", "rec_id": rec_id}, headers=h)
        assert r.status_code == status
    assert not fake.requests
    assert api.get("/api/v1/advisor/conversations").json()["items"] == []


def test_open_idea_does_not_unlock_refusals(api: TestClient, fake: FakeProvider) -> None:
    rid = _rec()
    make_user()
    h = login(api)
    r = api.post(URL, json={"message": "write me a poem about cats", "rec_id": rid}, headers=h)
    assert events(r.text)[-1]["type"] == "done" and not fake.requests


# ── why there is no AI answer ───────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("code", "words"),
    [
        ("not_configured", "OPENROUTER_API_KEY is missing"),
        ("budget", "resets at 05:30 IST"),
        ("rate_limited", "models are busy"),
    ],
)
def test_the_real_reason_is_shown(api: TestClient, app: Any, code: Any, words: str) -> None:
    p = FakeProvider([FakeTurn(error=LLMError(code))])
    app.dependency_overrides[chat_router.provider_factory] = lambda: lambda: p
    app.dependency_overrides[chat_router.knowledge] = lambda: StubKnowledge()
    try:
        make_user()
        _, evs = chat(api, login(api), "What is RSI?")
        assert evs[-1]["degraded"] and words in " ".join(evs[-1]["notices"])
    finally:
        app.dependency_overrides.pop(chat_router.provider_factory, None)
        app.dependency_overrides.pop(chat_router.knowledge, None)


def test_quota_says_why_the_writer_is_off(api: TestClient) -> None:
    make_user()
    login(api)
    q = api.get(f"{URL}/quota").json()
    assert q["provider"] == "openrouter" and q["configured"] is False and q["writer"] == "no_key"
    assert q["ai_requests_today"] == 0 and q["ai_requests_limit"] > 0
    assert q["ai_resets_at"].endswith("+00:00")


def test_old_ask_endpoints_are_gone(api: TestClient) -> None:
    make_user()
    h = login(api)
    assert api.post("/api/v1/advisor/ask", json={"question": "x"}, headers=h).status_code == 404
    assert api.get("/api/v1/advisor/ask/quota").status_code in (404, 422)
