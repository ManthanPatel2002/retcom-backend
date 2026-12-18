"""/api/v1/scanner: auth, filters, event trail, runs, universe, parameter validation."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from retcom_market.md import db as mdb
from sqlalchemy.orm import Session

from retcom.db import get_engine
from tests.v1.conftest import login, make_user

NOW = datetime(2026, 12, 18, 11, 0, tzinfo=UTC)
DAY = date(2026, 12, 17)


def seed() -> str:
    oid = str(uuid.uuid4())
    with Session(get_engine()) as s, s.begin():
        for i, (sym, state, closed) in enumerate(
            (("INFY", "confirmed", None), ("TCS", "forming", None), ("SBIN", "expired", NOW))
        ):
            s.add(
                adb.Opportunity(
                    id=oid if i == 0 else str(uuid.uuid4()), strategy_id="tech_52wk_breakout",
                    strategy_version=1, agent="technical-trader", style="swing", symbol=sym,
                    side="buy", state=state, setup_day=DAY, last_seen_day=DAY,
                    trigger="volume >= 1.5x", trigger_level=Decimal("1520.5"),
                    entry=Decimal("1521.20") if state == "confirmed" else None,
                    stop=Decimal(1490) if state == "confirmed" else None,
                    targets=[["1583.60", 50], ["1614.80", 50]], valid_until=None,
                    reasons=["52-week-high breakout"], rec_id=None, data_quality={},
                    created_at=NOW, updated_at=NOW, closed_at=closed,
                )
            )  # fmt: skip
        s.flush()
        s.add(adb.OpportunityEvent(opportunity_id=oid, at=NOW, from_state="", to_state="forming",
                                   reason="filters pass; trigger pending"))  # fmt: skip
        s.add(adb.OpportunityEvent(opportunity_id=oid, at=NOW, from_state="forming",
                                   to_state="confirmed", reason="trigger fired"))  # fmt: skip
        s.add(adb.ScanRun(mode="eod", strategy_id="tech_52wk_breakout", strategy_version=1,
                          bar_day=DAY, started_at=NOW, finished_at=NOW, status="ok", symbols=812,
                          forming=1, confirmed=1, note=""))  # fmt: skip
        for sym, reason, fno in (
            ("INFY", "ok", True),
            ("TCS", "ok", False),
            ("X", "illiquid", False),
        ):
            s.add(mdb.UniverseMember(day=DAY, symbol=sym, exchange="NSE", token="1", fno=fno,
                                     included=reason == "ok", reason=reason, adv_inr_cr=None,
                                     last_bar=DAY, bars=300))  # fmt: skip
    return oid


def test_scanner_needs_login(api: TestClient) -> None:
    for p in ("/api/v1/scanner/opportunities", "/api/v1/scanner/runs", "/api/v1/scanner/universe"):
        assert api.get(p).status_code == 401


def test_opportunities_list_detail_runs_universe(api: TestClient) -> None:
    make_user()
    h = login(api)
    oid = seed()
    r = api.get("/api/v1/scanner/opportunities", headers=h).json()
    assert r["total"] == 2 and r["active_by_state"] == {"confirmed": 1, "forming": 1}
    one = api.get("/api/v1/scanner/opportunities?state=confirmed", headers=h).json()["items"][0]
    assert one["entry"] == "1521.20000000" and one["targets"][0] == {
        "price": "1583.60",
        "pct_qty": 50,
    }
    assert api.get("/api/v1/scanner/opportunities?active=false", headers=h).json()["total"] == 3
    d = api.get(f"/api/v1/scanner/opportunities/{oid}", headers=h).json()
    assert [e["to"] for e in d["events"]] == ["forming", "confirmed"] and d["events"][0][
        "from"
    ] is None
    runs = api.get("/api/v1/scanner/runs", headers=h).json()
    assert runs["items"][0]["symbols"] == 812
    u = api.get("/api/v1/scanner/universe", headers=h).json()
    assert u == {"day": "2026-12-17", "by_reason": {"ok": 2, "illiquid": 1}, "included": 2,
                 "fno_included": 1}  # fmt: skip


def test_scanner_rejects_bad_params(api: TestClient) -> None:
    make_user()
    h = login(api)
    for p in (
        "/api/v1/scanner/opportunities?state=great",
        "/api/v1/scanner/opportunities?strategy=DROP%20TABLE",
        "/api/v1/scanner/opportunities?limit=1000",
        "/api/v1/scanner/opportunities/not-a-uuid",
        "/api/v1/scanner/runs?limit=0",
        "/api/v1/scanner/universe?day=yesterday",
    ):
        assert api.get(p, headers=h).status_code == 422, p
    missing = api.get(f"/api/v1/scanner/opportunities/{uuid.uuid4()}", headers=h)
    assert missing.status_code == 404
