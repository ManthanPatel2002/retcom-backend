from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from retcom_market.advisor.risk import load_risk_config
from sqlalchemy import text
from sqlalchemy.orm import Session

from retcom.advisor_api import service as svc
from retcom.db import get_engine

from .conftest import login, make_user

NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
def clean_advisor() -> Iterator[None]:
    yield
    with get_engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE advisor.rec_events, advisor.paper_trades, advisor.recommendations, "
                "advisor.vetoes, advisor.changes, advisor.runs, advisor.agent_views, "
                "advisor.agent_reports, advisor.snapshots, md.data_coverage RESTART IDENTITY CASCADE"
            )
        )


def record(
    side: str = "buy", timeframe: str = "swing", segment: str = "delivery"
) -> dict[str, Any]:
    return {
        "candidate": {"instrument": {"sector": "Auto", "segment": segment}},
        "reasons": {"technical": ["Weekly flag breakout"], "flows": ["FII buying"]},
        "votes": [
            {"agent": "technical-analyst", "bias": "bull", "strength": "0.8"},
            {"agent": "news-events", "bias": "bear", "strength": "0.6"},
        ],
        "invalidation": {"text": "Close below flag low", "rule": "CLOSE_BELOW(938)"},
        "news_check": "No high-impact event in window",
        "regime": {"trend": "up"},
        "knowledge_used": ["knowledge/20-recommendation-playbooks/swing-positional-playbook.md"],
        "computed": {
            "verdict": "approved",
            "risk_reasons": [],
            "confidence": {"score": "78", "band": "high", "parts": {"evidence": "0.4"}},
        },
    }


def add_rec(
    s: Session,
    *,
    symbol: str = "TATAMOTORS",
    timeframe: str = "swing",
    segment: str = "delivery",
    status: str = "proposed",
    valid: timedelta = timedelta(days=2),
    conf: str = "78",
    run_id: str = "20261205-1530-eod-abc123",
) -> str:
    if s.get(adb.Run, run_id) is None:
        s.add(adb.Run(id=run_id, type="eod", started_at=NOW, status="ok", finished_at=NOW))
        s.flush()
    rid = str(uuid.uuid4())
    s.add(
        adb.Recommendation(
            id=rid,
            run_id=run_id,
            created_at=NOW,
            strategy_id="s2_breakout",
            strategy_version=1,
            timeframe=timeframe,
            exchange="NSE",
            symbol=symbol,
            segment=segment,
            side="buy",
            entry_type="stop",
            entry=Decimal(962),
            stop_loss=Decimal(938),
            targets=[{"price": "1010", "pct_qty": 100}],
            valid_until=NOW + valid,
            quantity=20,
            lots=1,
            lot_size=1,
            risk_inr=Decimal(480),
            risk_pct=Decimal("0.096"),
            reward_risk=Decimal("2.0"),
            costs_est_inr=Decimal("31.5"),
            confidence_score=Decimal(conf),
            confidence_band="high",
            status=status,
            phase="paper",
            record=record(timeframe=timeframe, segment=segment),
        )
    )
    s.flush()
    s.add(adb.PaperTrade(rec_id=rid))
    s.add(adb.RecEvent(rec_id=rid, at=NOW, event="proposed", price=Decimal(962), quantity=20))
    s.commit()
    return rid


def test_needs_login(api: TestClient) -> None:
    for p in ("/advisor/recommendations", "/advisor/recommendations/summary", "/advisor/activity"):
        assert api.get("/api/v1" + p).status_code == 401


def test_cards_summary_and_detail(api: TestClient) -> None:
    make_user()
    login(api)
    with Session(get_engine()) as s:
        rid = add_rec(s)
        add_rec(s, symbol="NIFTY", segment="options", timeframe="weekly_expiry", conf="61")
        add_rec(s, symbol="OLD", valid=timedelta(days=-1))  # expired: not live
    body = api.get("/api/v1/advisor/recommendations").json()
    assert [c["symbol"] for c in body["items"]] == ["TATAMOTORS", "NIFTY"]
    c = body["items"][0]
    assert c["validation"] == "unvalidated"  # no lifecycle record: never shown as validated
    assert c["confidence"] == "78" and "NOT a probability" in c["confidence_note"]
    assert c["why"] == "Weekly flag breakout" and c["side"] == "BUY" and c["currency"] == "INR"
    opts = api.get("/api/v1/advisor/recommendations?style=options").json()["items"]
    assert [x["symbol"] for x in opts] == ["NIFTY"]
    allr = api.get("/api/v1/advisor/recommendations?scope=all").json()["items"]
    assert len(allr) == 3
    summ = api.get("/api/v1/advisor/recommendations/summary").json()
    assert summ["open_total"] == 2
    assert {x["key"]: x["count"] for x in summ["by_style"]} == {
        "intraday": 0,
        "swing": 1,
        "long_term": 0,
        "options": 1,
    }
    d = api.get(f"/api/v1/advisor/recommendations/{rid}").json()
    tech, fund, news, flow = d["factors"]
    assert tech == {
        "label": "Technical structure",
        "status": "ok",
        "score": 80,
        "agents": ["technical-analyst"],
        "biases": ["bull"],
    }
    assert fund["status"] == "missing"  # no fundamental view: shown, not invented
    assert news["score"] == 0  # bearish news on a long idea scores 0
    assert flow["status"] == "missing"
    assert d["risk_check"]["verdict"] == "approved" and d["lifecycle"][0]["event"] == "proposed"
    assert api.get(f"/api/v1/advisor/recommendations/{uuid.uuid4()}").status_code == 404
    assert api.get("/api/v1/advisor/recommendations/not-a-uuid").status_code == 422
    assert api.get("/api/v1/advisor/recommendations?style=evil").status_code == 422


def test_detail_data_quality_from_coverage_and_stale_inputs(api: TestClient) -> None:
    from datetime import date

    from retcom_market.md import db as mdb

    make_user()
    login(api)
    with Session(get_engine()) as s:
        rid = add_rec(s)
        bare = add_rec(s, symbol="NOCOV")
        cov = {"category": "bars_1d", "exchange": "NSE", "refreshed_at": NOW, "status": "ok"}
        s.add_all(
            [
                mdb.DataCoverage(symbol="TATAMOTORS", source="hist.candles_1d", rows=2400,
                                 years=Decimal("9.80"), first_date=date(2016, 1, 4),
                                 last_date=date(2026, 12, 4), gaps=0, **cov),
                mdb.DataCoverage(symbol="TATAMOTORS", source="other", rows=10,
                                 years=Decimal("0.10"), **{**cov, "status": "partial"}),
                adb.AgentReportRow(run_id="20261205-1530-eod-abc123", agent="technical-trader",
                                   report={"data_freshness": {"quotes": {"ok": False, "age_min": "95"},
                                                              "bars_1d": {"ok": True}}}),
                adb.AgentReportRow(run_id="20261205-1530-eod-abc123", agent="news-trader",
                                   report={"data_freshness": {"quotes": {"ok": False}}}),
            ]
        )  # fmt: skip
        s.commit()
    dq = api.get(f"/api/v1/advisor/recommendations/{rid}").json()["data_quality"]
    bars = dq["coverage"]["bars_1d"]
    assert bars["source"] == "hist.candles_1d" and bars["years"] == "9.80"  # deepest source
    assert bars["status"] == "ok" and bars["last_date"] == "2026-12-04"
    assert dq["coverage"]["fundamentals"] is None  # not measured: shown as such, not invented
    assert dq["stale_inputs"] == ["quotes"]  # once, though two agents flagged it
    d2 = api.get(f"/api/v1/advisor/recommendations/{bare}").json()["data_quality"]
    assert d2["coverage"] == {"bars_1d": None, "fundamentals": None}


def test_activity_perf_overlays_vetoes(api: TestClient) -> None:
    make_user()
    login(api)
    with Session(get_engine()) as s:
        rid = add_rec(s)
        t = s.get(adb.PaperTrade, rid)
        assert t is not None
        t.exit_at, t.exit_reason = NOW, "stop"
        t.net_pnl, t.r_multiple = Decimal("-500.50"), Decimal("-1.04")
        s.add(
            adb.Veto(run_id="r1", symbol="WIPRO", strategy_id="s1", reasons=["HEAT"], candidate={})
        )
        s.commit()
    acts = api.get("/api/v1/advisor/activity?limit=50").json()["items"]
    kinds = {a["kind"] for a in acts}
    assert {"rec_proposed", "paper_closed", "veto", "run_ok"} <= kinds
    perf = api.get("/api/v1/advisor/performance").json()
    assert perf["overall"]["n"] == 1 and perf["overall"]["wins"] == 0  # losers are counted
    assert perf["overall"]["net_pnl_inr"] == "-500.5000"
    ov = api.get("/api/v1/advisor/overlays/tatamotors").json()
    assert ov["symbol"] == "TATAMOTORS" and ov["markers"][0]["event"] == "proposed"
    assert api.get("/api/v1/advisor/overlays/bad%20sym").status_code == 422
    assert api.get("/api/v1/advisor/vetoes").json()["items"][0]["reasons"] == ["HEAT"]
    assert api.get("/api/v1/advisor/regime").json() == {"latest": None}


def test_risk_today_endpoint(api: TestClient) -> None:
    make_user()
    login(api)
    with Session(get_engine()) as s:
        add_rec(s)
    r = api.get("/api/v1/advisor/risk/today").json()
    assert r["open_positions"] == 1 and r["open_risk_inr"] == "480.00"
    assert Decimal(r["daily_cap_inr"]) > 0


@pytest.mark.parametrize(
    ("day_pnl", "open_risk", "used"),
    [
        ("0", "0", "0.0"),
        ("-5000", "0", "50.0"),
        ("2000", "2500", "25.0"),
        ("-10000", "5000", "150.0"),
    ],
)
def test_risk_today_calc(day_pnl: str, open_risk: str, used: str) -> None:
    cfg = load_risk_config().model_copy(update={"daily_loss_stop_pct": Decimal(2)})
    rt = svc.risk_today_calc(cfg, Decimal(500000), Decimal(day_pnl), Decimal(open_risk))
    assert rt.cap_inr == Decimal("10000.00")
    assert str(rt.used_pct) == used


def test_risk_today_zero_cap() -> None:
    cfg = load_risk_config()
    rt = svc.risk_today_calc(cfg, Decimal(0), Decimal(-10), Decimal(0))
    assert rt.used_pct == 0


def test_card_shows_validated_only_for_approved_versions(api: TestClient) -> None:
    make_user()
    login(api)
    with Session(get_engine()) as s:
        rid = add_rec(s)
        rec = s.get(adb.Recommendation, rid)
        assert rec is not None
        lc = {"status": "approved", "validation": "validated", "strategy_version": 1}
        rec.record = {**rec.record, "computed": {**rec.record["computed"], "lifecycle": lc}}
        s.commit()
    (c,) = api.get("/api/v1/advisor/recommendations").json()["items"]
    assert c["validation"] == "validated"
