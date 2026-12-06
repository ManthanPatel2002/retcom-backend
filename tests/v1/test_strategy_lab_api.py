"""Strategy Lab: Clone/New proposals, change backtests and accept/reject (admin only)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from sqlalchemy import text, update
from sqlalchemy.orm import Session

from retcom.advisor_api import jobs
from retcom.auth.models import User
from retcom.db import get_engine
from retcom.strategies_api import router as sr

from .conftest import login, make_user

P = {
    "rsi_lo": "42",
    "rsi_hi": "55",
    "vol_mult": "1.5",
    "t1_r": "2",
    "t2_r": "3",
    "hold": 20,
    "rs_min": "70",
}


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    yield
    with get_engine().begin() as c:
        c.execute(
            text("TRUNCATE advisor.changes, advisor.strategy_versions RESTART IDENTITY CASCADE")
        )


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    seen: list[list[str]] = []

    async def fake_run(r: Any, spec: Any, uid: int, argv: list[str], *a: Any) -> None:
        seen.append(argv)

    monkeypatch.setattr(jobs, "_run", fake_run)
    return seen


def admin(api: TestClient) -> dict[str, str]:
    uid = make_user()
    with get_engine().begin() as c:
        c.execute(update(User).where(User.id == uid).values(role="admin"))
    return login(api)


def test_params_and_admin_only(api: TestClient, runs: list[list[str]]) -> None:
    assert api.get("/api/v1/strategies/swing/params").status_code == 401
    make_user()
    h = login(api)
    d = api.get("/api/v1/strategies/swing/params").json()
    assert d["can_edit"] is False and d["active"]["rsi_lo"] == "40"
    body = {"hypothesis": "tighter RSI band", "params": P}
    assert api.post("/api/v1/strategies/proposals", json=body, headers=h).status_code == 403
    assert (
        api.post(
            "/api/v1/strategies/changes/1/decision", json={"decision": "reject"}, headers=h
        ).status_code
        == 403
    )
    assert runs == []


def test_proposal_validation(api: TestClient, runs: list[list[str]]) -> None:
    h = admin(api)
    url = "/api/v1/strategies/proposals"
    good = {"hypothesis": "tighter RSI band", "params": P}
    assert api.post(url, json=good).status_code == 403  # CSRF
    for bad in (
        {**good, "extra": 1},
        {**good, "hypothesis": "x"},
        {**good, "params": {**P, "rsi_lo": "10"}},
        {**good, "params": {**P, "hold": 100}},
        {**good, "params": {**P, "evil": "1"}},
        {**good, "params": {**P, "rsi_lo": "60", "rsi_hi": "50"}},
        {**good, "params": {**P, "t1_r": "3", "t2_r": "2"}},
        {**good, "params": {**P, "rsi_lo": "40"}},  # same as active
    ):
        assert api.post(url, json=bad, headers=h).status_code == 422, bad
    assert runs == []


def test_propose_starts_backtest_and_decisions(
    api: TestClient, runs: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    h = admin(api)
    r = api.post(
        "/api/v1/strategies/proposals",
        json={"hypothesis": "tighter RSI band", "params": P},
        headers=h,
    )
    assert r.status_code == 201
    cid = r.json()["change_id"]
    assert r.json()["backtest"]["started"] is True
    assert runs == [["change", "backtest", "--id", str(cid), "--step", "5"]]
    with Session(get_engine()) as s:
        ch = s.get(adb.Change, cid)
        assert ch is not None and ch.status == "proposed" and ch.after["rsi_lo"] == "42"
        assert ch.before["rsi_lo"] == "40"
    # cooldown: a second backtest request is refused
    assert api.post(f"/api/v1/strategies/changes/{cid}/backtest", headers=h).status_code == 429
    # accept before passing gates → 409, nothing runs
    calls: list[list[str]] = []

    async def fake_once(
        argv: list[str], timeout_s: float = 60
    ) -> tuple[int, dict[str, Any] | None]:
        calls.append(argv)
        return 0, {
            "change_id": cid,
            "status": "paper_testing" if argv[1] == "accept" else "rejected",
            "version": 2,
        }

    monkeypatch.setattr(jobs, "run_once", fake_once)
    url = f"/api/v1/strategies/changes/{cid}/decision"
    assert api.post(url, json={"decision": "accept"}, headers=h).status_code == 409
    assert api.post(url, json={"decision": "maybe"}, headers=h).status_code == 422
    with get_engine().begin() as c:
        c.execute(update(adb.Change).where(adb.Change.id == cid).values(status="shadow"))
    r = api.post(url, json={"decision": "accept"}, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "paper_testing"
    assert calls == [["change", "accept", "--id", str(cid)]]
    assert (
        api.post(
            "/api/v1/strategies/changes/999/decision", json={"decision": "reject"}, headers=h
        ).status_code
        == 404
    )


def test_decision_cli_failure_is_generic(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    h = admin(api)
    with Session(get_engine()) as s:
        ch = adb.Change(
            kind="swing_params",
            target="swing",
            hypothesis="h",
            before={},
            after={},
            status="proposed",
            created_at=datetime.now(UTC),
        )
        s.add(ch)
        s.commit()
        cid = ch.id

    async def boom(argv: list[str], timeout_s: float = 60) -> tuple[int, None]:
        return -1, None

    monkeypatch.setattr(jobs, "run_once", boom)
    r = api.post(
        f"/api/v1/strategies/changes/{cid}/decision", json={"decision": "reject"}, headers=h
    )
    assert r.status_code == 502 and "advisor" in r.json()["detail"]


def test_summarize_change() -> None:
    assert sr.summarize_change(b"nope", datetime.now(UTC))["status"] == "failed"
    doc = b'{"change_id": 3, "status": "shadow", "before": {"passed_backtest_gates": false}, "after": {"robustness": {"passed": true, "secret": 1}}}'
    out = sr.summarize_change(doc, datetime.now(UTC))
    assert out["result"] == "shadow" and out["after"]["robustness"]["passed"] is True
    assert "secret" not in out["after"]["robustness"]
