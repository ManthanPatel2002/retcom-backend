"""POST /advisor/scan: the re-scan summary and its cooldown."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from retcom.advisor_api import jobs, scan

from .conftest import FakeRedis, login, make_user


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
