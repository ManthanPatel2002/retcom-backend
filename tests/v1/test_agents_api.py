from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from retcom_market.agents import lifecycle
from retcom_market.strategies.templates import REGISTRY
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from retcom.auth.models import User
from retcom.autopaper.trader import AGENT_ACCOUNTS, account_id, book_agent
from retcom.db import get_engine

from .conftest import login, make_user

TRADERS = [
    "news-trader",
    "fundamental-trader",
    "technical-trader",
    "fundtech-trader",
    "option-trader",
]


@pytest.fixture(autouse=True)
def clean_agents() -> Iterator[None]:
    yield
    with get_engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE advisor.decisions, advisor.agent_candidates, advisor.agent_status, "
                "advisor.research_requests, advisor.strategy_versions, advisor.changes, "
                "advisor.agent_weights RESTART IDENTITY CASCADE"
            )
        )


def admin(c: TestClient) -> dict[str, str]:
    uid = make_user()
    with get_engine().begin() as conn:
        conn.execute(update(User).where(User.id == uid).values(role="admin"))
    return login(c)


def test_reads_need_auth(api: TestClient) -> None:
    for path in (
        "/api/v1/agents",
        "/api/v1/agents/factory",
        "/api/v1/skills",
        "/api/v1/agents/technical-trader",
        "/api/v1/agents/leaderboard",
        "/api/v1/agents/scoreboard",
    ):
        assert api.get(path).status_code == 401


def test_agents_overview_lists_five_traders(api: TestClient) -> None:
    make_user()
    login(api)
    r = api.get("/api/v1/agents")
    assert r.status_code == 200, r.text
    body = r.json()
    assert [x["agent"] for x in body["items"]] == TRADERS
    assert body["leader"]["agent"] == "financial-advisor"
    assert all(x["status"] == "active" for x in body["items"])


def test_workspace_unknown_agent_is_422(api: TestClient) -> None:
    make_user()
    login(api)
    assert api.get("/api/v1/agents/risk-manager").status_code == 422
    r = api.get("/api/v1/agents/option-trader")
    assert r.status_code == 200
    assert {s["strategy_id"] for s in r.json()["strategies"]} >= {
        "options_intraday",
        "options_weekly",
    }


def test_skills_and_factory(api: TestClient) -> None:
    make_user()
    login(api)
    sk = api.get("/api/v1/skills").json()
    assert sk["total"] == len(sk["items"]) > 20
    f = api.get("/api/v1/agents/factory").json()
    assert [m["agent"] for m in f["matrix"]] == TRADERS
    assert any(g["gate"].startswith("6") for g in f["gates"])


def test_writes_are_admin_only_and_csrf_checked(api: TestClient) -> None:
    make_user()
    h = login(api)
    body = {"status": "paused", "reason": "testing"}
    assert api.post("/api/v1/agents/news-trader/status", json=body, headers=h).status_code == 403
    assert api.post("/api/v1/agents/news-trader/status", json=body).status_code == 403  # no CSRF


def test_pause_resume_and_audit(api: TestClient) -> None:
    h = admin(api)
    r = api.post(
        "/api/v1/agents/news-trader/status",
        json={"status": "paused", "reason": "kill switch test"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    items = {x["agent"]: x for x in api.get("/api/v1/agents").json()["items"]}
    assert items["news-trader"]["status"] == "paused"
    bad = api.post(
        "/api/v1/agents/news-trader/status",
        json={"status": "paused", "reason": "x" * 5, "extra": 1},
        headers=h,
    )
    assert bad.status_code == 422  # unknown fields rejected


def test_promotion_requires_gate6(api: TestClient) -> None:
    h = admin(api)
    with Session(get_engine()) as db:
        lifecycle.ensure_versions(db, REGISTRY["swing_ft"])
        v2 = lifecycle.new_version(db, REGISTRY["swing_ft"], {}, status="paper", note="v2")
        db.commit()
        ver = v2.version
    url = "/api/v1/agents/strategies/swing_ft/promotion"
    r = api.post(url, json={"version": ver, "to": "approved", "note": "promote"}, headers=h)
    assert r.status_code == 409 and "Gate 6" in r.json()["detail"]
    assert (
        api.post(
            "/api/v1/agents/strategies/nope_x/promotion",
            json={"version": 1, "to": "retired", "note": "abc"},
            headers=h,
        ).status_code
        == 404
    )
    r = api.post(url, json={"version": ver, "to": "retired", "note": "drop it"}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "retired"
    with Session(get_engine()) as db:
        assert db.scalars(select(adb.Change).where(adb.Change.kind == "strategy_status")).first()


def test_research_request(api: TestClient) -> None:
    h = admin(api)
    r = api.post(
        "/api/v1/agents/research",
        json={"agent": "technical-trader", "text": "Try an inside-bar breakout swing"},
        headers=h,
    )
    assert r.status_code == 201, r.text
    lst = api.get("/api/v1/agents/research/list").json()["items"]
    assert lst[0]["agent"] == "technical-trader" and lst[0]["status"] == "open"


def test_write_rate_limit(api: TestClient) -> None:
    h = admin(api)
    codes = [
        api.post(
            "/api/v1/agents/research",
            json={"agent": "news-trader", "text": f"idea number {i} for testing"},
            headers=h,
        ).status_code
        for i in range(12)
    ]
    assert codes[:10] == [201] * 10 and codes[-1] == 429


def test_agent_book_routing() -> None:
    class Rec:
        def __init__(self, agent: str, published: bool) -> None:
            self.agent, self.published = agent, published

    rec: Any = Rec("technical-trader", False)
    assert book_agent(rec) == "technical-trader"
    assert book_agent(Rec("technical-trader", True)) == ""
    assert book_agent(Rec("", False)) == ""
    assert account_id(7, "swing_ft", "technical-trader") == "u7-ag-tc"
    assert account_id(7, "swing_ft") == "u7-auto-swing"
    assert set(AGENT_ACCOUNTS) == set(TRADERS)


def test_scoreboard_shows_trials_and_only_an_admin_starts_them(api: TestClient) -> None:
    sid = "tech_pullback"
    make_user()
    h = login(api)
    with Session(get_engine()) as s, s.begin():
        lifecycle.ensure_versions(s, REGISTRY[sid])
    body = api.get("/api/v1/agents/scoreboard").json()
    v = next(x for x in body["items"] if x["strategy_id"] == sid)["versions"][0]
    assert (v["status"], v["light"], v["paper"]["closed"]) == ("candidate", "idle", 0)
    assert body["loop"]["scans"]["daily"]["at"] is None
    move = {"version": 1, "to": "paper", "note": "start a paper trial"}
    url = f"/api/v1/agents/strategies/{sid}/promotion"
    assert api.post(url, json=move, headers=h).status_code == 403
    with get_engine().begin() as conn:
        conn.execute(update(User).values(role="admin"))
    assert api.post(url, json=move, headers=h).json()["status"] == "paper"
    body = api.get("/api/v1/agents/scoreboard").json()
    v = next(x for x in body["items"] if x["strategy_id"] == sid)["versions"][0]
    assert (v["validation"], v["light"]) == ("unvalidated", "wait")
    assert body["totals"]["strategies_on_paper"] == 1
