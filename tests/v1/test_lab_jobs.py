"""Strategy Lab endpoints and the background-job runner (subprocess faked; no CLI runs)."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from sqlalchemy import text
from sqlalchemy.orm import Session

from retcom.advisor_api import jobs
from retcom.db import get_engine
from retcom.strategies_api.router import summarize_backtest

from .conftest import FakeRedis, login, make_user


@pytest.fixture(autouse=True)
def clean_strategies() -> Any:
    yield
    with get_engine().begin() as c:
        c.execute(text("TRUNCATE advisor.strategy_versions, advisor.changes RESTART IDENTITY"))


class FakeProc:
    def __init__(self, out: bytes, code: int) -> None:
        self.out, self.returncode = out, code

    async def communicate(self) -> tuple[bytes, bytes]:
        return self.out, b""


def test_job_runner_stores_and_publishes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    async def fake_exec(*argv: Any, **kw: Any) -> FakeProc:
        calls.append(argv)
        return FakeProc(
            json.dumps({"setups": {"s1": {"passed_backtest_gates": False}}}).encode(), 0
        )

    monkeypatch.setattr(jobs.asyncio, "create_subprocess_exec", fake_exec)
    r = FakeRedis()
    spec = jobs.JobSpec("backtest", 600, 10)
    at = datetime(2026, 12, 5, tzinfo=UTC)
    asyncio.run(
        jobs._run(r, spec, 7, ["backtest", "--dry-run"], summarize_backtest, at, {"step": 5})
    )
    assert calls[0][1:] == ("-m", "retcom_market.advisor", "backtest", "--dry-run")
    last = json.loads(r.kv[spec.last_key])
    assert last["status"] == "done" and last["step"] == 5 and "finished" in last
    ch, msg = r.published[0]
    assert ch.endswith(":7") and json.loads(msg)["type"] == "backtest"


def test_job_runner_failure_is_generic(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_exec(*argv: Any, **kw: Any) -> FakeProc:
        return FakeProc(b"Traceback: secret", 1)

    monkeypatch.setattr(jobs.asyncio, "create_subprocess_exec", fake_exec)
    r = FakeRedis()
    spec = jobs.JobSpec("scan", 300, 10)
    asyncio.run(jobs._run(r, spec, 1, ["scan"], summarize_backtest, datetime.now(UTC), {}))
    last = json.loads(r.kv[spec.last_key])
    assert last == {**last, "status": "failed", "reason": "command error"}
    assert "secret" not in r.kv[spec.last_key]


def test_summarize_backtest_rejects_bad_output() -> None:
    at = datetime.now(UTC)
    assert summarize_backtest(b"nope", at)["status"] == "failed"
    assert summarize_backtest(b'{"setups": []}', at)["status"] == "failed"


def test_backtest_endpoint_is_dry_run_and_rate_limited(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []

    async def fake_run(r: Any, spec: Any, uid: int, argv: list[str], *a: Any) -> None:
        seen.append(argv)

    monkeypatch.setattr(jobs, "_run", fake_run)
    make_user()
    h = login(api)
    assert api.post("/api/v1/strategies/backtest", json={"step": 50}, headers=h).status_code == 422
    r = api.post("/api/v1/strategies/backtest", json={"step": 3}, headers=h)
    assert r.status_code == 202
    assert seen == [["backtest", "--step", "3", "--dry-run"]]
    assert api.post("/api/v1/strategies/backtest", json={}, headers=h).status_code == 429
    assert api.get("/api/v1/strategies/backtest").json()["retry_after_s"] == 600


def test_registry_and_changes(api: TestClient) -> None:
    make_user()
    login(api)
    with Session(get_engine()) as s:
        s.add(
            adb.StrategyVersion(
                strategy_id="swing_s1_pullback", version=1, status="retired", params={}, metrics={}
            )
        )
        s.add(
            adb.StrategyVersion(
                strategy_id="swing_s1_pullback",
                version=2,
                status="active",
                params={"a": 1},
                metrics={"passed_backtest_gates": False},
            )
        )
        s.add(
            adb.Change(
                kind="strategy_params",
                target="swing",
                hypothesis="tighter stop",
                before={},
                after={},
                status="rejected",
            )
        )
        s.commit()
    reg = api.get("/api/v1/strategies/registry").json()["items"]
    assert [(x["version"], x["status"]) for x in reg] == [(2, "active"), (1, "retired")]
    ch = api.get("/api/v1/strategies/changes").json()["items"]
    assert ch[0]["status"] == "rejected" and ch[0]["hypothesis"] == "tighter stop"
    assert api.get("/api/v1/strategies/changes?limit=0").status_code == 422
