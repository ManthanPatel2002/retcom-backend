"""Ask Nakshatra: auth, validation, config, limits, budget, SSE stream + usage log, rec-tag check,
and the rescan endpoint. The Claude API is never called: ``stream_answer`` is replaced by a fake."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from retcom.advisor_api import jobs, scan
from retcom.ask import service as svc
from retcom.ask.models import AskLog
from retcom.config import Settings, get_settings
from retcom.db import get_engine

from .conftest import FakeRedis, login, make_user


def settings(**kw: Any) -> Settings:
    base = get_settings().model_copy()
    for k, v in kw.items():
        setattr(base, k, v)
    return base


@pytest.fixture
def configured(app: Any) -> Iterator[None]:
    s = settings(anthropic_api_key=SecretStr("test-key-not-real"))
    app.dependency_overrides[get_settings] = lambda: s
    yield
    app.dependency_overrides.pop(get_settings, None)


@pytest.fixture
def fake_stream(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def fake(
        c: Any, st: Settings, question: str, ctx: dict[str, Any], out: svc.Outcome
    ) -> AsyncIterator[str]:
        seen.append(question)
        assert "risk_today" in ctx
        for part in ("Hello ", "trader."):
            yield part
        out.status, out.input_tokens, out.output_tokens = "ok", 1000, 500
        out.served_by = st.ask_model

    monkeypatch.setattr(svc, "stream_answer", fake)
    return seen


def events(body: str) -> list[dict[str, Any]]:
    return [json.loads(x[6:]) for x in body.split("\n\n") if x.startswith("data: ")]


def test_cost_usd_rounding_and_validation() -> None:
    s = settings(ask_usd_per_mtok_in=Decimal(2), ask_usd_per_mtok_out=Decimal(10))
    assert svc.cost_usd(s, 0, 0) == Decimal(0)
    assert svc.cost_usd(s, 1000, 500) == Decimal("0.007000")
    assert svc.cost_usd(s, 1, 0) == Decimal("0.000002")
    assert svc.cost_usd(s, 0, 1) == Decimal("0.000010")
    with pytest.raises(ValueError):
        svc.cost_usd(s, -1, 0)


def test_day_and_month_start_use_ist() -> None:
    # 2026-12-31 20:00 UTC is 2027-01-01 01:30 IST -> new day and new month in IST.
    now = datetime(2026, 12, 31, 20, 0, tzinfo=UTC)
    assert svc.ist_day_start(now) == datetime(2026, 12, 31, 18, 30, tzinfo=UTC)
    assert svc.month_start(now) == datetime(2026, 12, 31, 18, 30, tzinfo=UTC)


def test_ask_requires_auth(api: TestClient) -> None:
    assert api.post("/api/v1/advisor/ask", json={"question": "hello"}).status_code == 401
    assert api.get("/api/v1/advisor/ask/quota").status_code == 401


def test_ask_not_configured(api: TestClient, app: Any) -> None:
    s = settings(anthropic_api_key=None)
    app.dependency_overrides[get_settings] = lambda: s
    try:
        make_user()
        h = login(api)
        r = api.post("/api/v1/advisor/ask", json={"question": "hello there"}, headers=h)
        assert r.status_code == 503
        assert "test-key" not in r.text
        q = api.get("/api/v1/advisor/ask/quota").json()
        assert q["configured"] is False
    finally:
        app.dependency_overrides.pop(get_settings, None)


def test_ask_validation(api: TestClient, configured: None) -> None:
    make_user()
    h = login(api)
    bad = [
        {"question": "hi"},  # too short
        {"question": "x" * 1001},
        {"question": "hello there", "extra": 1},
        {"question": "hello there", "rec_id": "not-a-uuid"},
        {"question": "hello there", "symbol": "DROP TABLE;"},
    ]
    for b in bad:
        assert api.post("/api/v1/advisor/ask", json=b, headers=h).status_code == 422, b


def test_ask_streams_and_logs_usage(
    api: TestClient, configured: None, fake_stream: list[str]
) -> None:
    uid = make_user()
    h = login(api)
    r = api.post("/api/v1/advisor/ask", json={"question": "  Why is the market weak?  "}, headers=h)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    ev = events(r.text)
    assert ev[0]["type"] == "meta" and "risk today" in ev[0]["context"]
    assert "".join(e["text"] for e in ev if e["type"] == "text") == "Hello trader."
    assert ev[-1] == {"type": "done", "status": "ok", "served_by": "claude-sonnet-5-5"}
    assert fake_stream == ["Why is the market weak?"]
    with Session(get_engine()) as s:
        row = s.scalars(select(AskLog)).one()
        assert row.user_id == uid and row.status == "ok"
        assert row.question_chars == len("Why is the market weak?")
        assert row.cost_usd == Decimal("0.007000")
    q = api.get("/api/v1/advisor/ask/quota").json()
    assert q["used_today"] == 1 and q["configured"] is True


def test_ask_error_event_is_generic(
    api: TestClient, configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: Any) -> AsyncIterator[str]:
        raise RuntimeError("secret internal detail")
        yield ""  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(svc, "stream_answer", boom)
    make_user()
    h = login(api)
    ev = events(api.post("/api/v1/advisor/ask", json={"question": "hello there"}, headers=h).text)
    errs = [e for e in ev if e["type"] == "error"]
    assert errs and "secret" not in errs[0]["message"]
    assert ev[-1]["status"] == "error"


def test_ask_rate_limits(
    api: TestClient, app: Any, redis: FakeRedis, fake_stream: list[str]
) -> None:
    s = settings(anthropic_api_key=SecretStr("k"), ask_per_minute=2, ask_daily_limit=3)
    app.dependency_overrides[get_settings] = lambda: s
    try:
        make_user()
        h = login(api)
        ok = [
            api.post("/api/v1/advisor/ask", json={"question": f"q number {i}"}, headers=h)
            for i in range(3)
        ]
        assert [x.status_code for x in ok] == [200, 200, 429]
        redis.kv = {k: v for k, v in redis.kv.items() if not k.startswith("ask:min:")}
        r = api.post("/api/v1/advisor/ask", json={"question": "one more"}, headers=h)
        assert r.status_code == 200
        redis.kv = {k: v for k, v in redis.kv.items() if not k.startswith("ask:min:")}
        r = api.post("/api/v1/advisor/ask", json={"question": "over daily"}, headers=h)
        assert r.status_code == 429 and "Daily limit" in r.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_settings, None)


def test_ask_monthly_budget(api: TestClient, app: Any, fake_stream: list[str]) -> None:
    s = settings(anthropic_api_key=SecretStr("k"), ask_monthly_usd_cap=Decimal("0.005"))
    app.dependency_overrides[get_settings] = lambda: s
    try:
        make_user()
        h = login(api)
        assert api.post("/api/v1/advisor/ask", json={"question": "first"}, headers=h).is_success
        r = api.post("/api/v1/advisor/ask", json={"question": "second"}, headers=h)
        assert r.status_code == 429 and "budget" in r.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_settings, None)


def test_ask_unknown_rec_is_404(api: TestClient, configured: None) -> None:
    make_user()
    h = login(api)
    r = api.post(
        "/api/v1/advisor/ask",
        json={"question": "explain this", "rec_id": "00000000-0000-0000-0000-000000000000"},
        headers=h,
    )
    assert r.status_code == 404


def test_scan_summary_and_cooldown(
    api: TestClient, redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []

    async def fake_run(r: Any, spec: Any, uid: int, argv: list[str], *a: Any) -> None:
        started.append(" ".join(argv))

    monkeypatch.setattr(jobs, "_run", fake_run)
    make_user()
    h = login(api)
    r = api.post("/api/v1/advisor/scan", json={"style": "swing"}, headers=h)
    assert r.status_code == 202 and r.json()["started"] is True
    r = api.post("/api/v1/advisor/scan", json={"style": "swing"}, headers=h)
    assert r.status_code == 429 and r.headers["retry-after"] == "300"
    assert (
        api.post("/api/v1/advisor/scan", json={"style": "intraday"}, headers=h).status_code == 422
    )
    assert api.get("/api/v1/advisor/scan").json()["retry_after_s"] == 300

    at = datetime(2026, 12, 5, 10, tzinfo=UTC)
    good = json.dumps(
        {"candidates": [{"symbol": "INFY", "side": "buy", "x": 1}], "universe_size": 50}
    )
    out = scan.summarize(good.encode(), "swing", at)
    assert out["status"] == "done" and out["n_candidates"] == 1
    assert out["candidates"][0]["symbol"] == "INFY" and "x" not in out["candidates"][0]
    assert scan.summarize(b"not json", "swing", at)["status"] == "failed"
    assert scan.summarize(b"[1,2]", "swing", at)["status"] == "failed"
