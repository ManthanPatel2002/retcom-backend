"""/api/v1/advisor/calibration: latest report per scope, login required."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from sqlalchemy.orm import Session

from retcom.db import get_engine

from .conftest import login, make_user

NOW = datetime(2026, 12, 18, 11, 0, tzinfo=UTC)


def report(scope: str, n: int, at: datetime) -> adb.CalibrationReport:
    return adb.CalibrationReport(
        scope=scope, source="paper_closed", window_start=None, window_end=at, n=n, wins=n // 2,
        status="calibrated" if n >= 30 else "uncalibrated", created_at=at, diagnostics={},
        bands=[{"band": "high", "n": n, "wins": n // 2, "status": "uncalibrated",
                "win_rate": None, "ci_low": None, "ci_high": None, "mean_score": None}],
        note="",
    )  # fmt: skip


def test_latest_report_per_scope(api: TestClient) -> None:
    assert api.get("/api/v1/advisor/calibration").status_code == 401
    make_user()
    h = login(api)
    assert api.get("/api/v1/advisor/calibration", headers=h).json() == {
        "available": True, "min_n": 30, "items": []
    }  # fmt: skip
    with Session(get_engine()) as s, s.begin():
        s.add(report("all", 12, NOW - timedelta(days=7)))
        s.add(report("all", 31, NOW))
        s.add(report("agent:technical-trader", 9, NOW))
    r = api.get("/api/v1/advisor/calibration", headers=h).json()
    assert [(i["scope"], i["n"], i["status"]) for i in r["items"]] == [
        ("agent:technical-trader", 9, "uncalibrated"),
        ("all", 31, "calibrated"),
    ]
