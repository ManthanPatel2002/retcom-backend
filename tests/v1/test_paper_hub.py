"""Paper Trading area API: auth, 5 strategy cards, saved reports, per-user accounts."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from sqlalchemy import text
from sqlalchemy.orm import Session

from retcom.db import get_engine
from retcom.paper_hub.router import paper_stats

from .conftest import login, make_user, seed_instruments
from .test_auto_paper import FakeSender, add_rec, enable, trader

BT_ID = "bt-20261207120000-abc123"


@pytest.fixture(autouse=True)
def clean_bt() -> Iterator[None]:
    yield
    with get_engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE advisor.strategy_backtests, app.auto_trades, app.user_settings, "
                "advisor.recommendations RESTART IDENTITY CASCADE"
            )
        )


def add_backtest(kind: str = "backtest", bid: str = BT_ID) -> None:
    with Session(get_engine()) as s:
        s.add(
            adb.StrategyBacktest(
                id=bid,
                strategy_id="swing_ft",
                kind=kind,
                created_at=datetime(2026, 12, 7, 12, tzinfo=UTC),
                start_day=date(2008, 1, 1),
                end_day=date(2024, 11, 30),
                params={"lookback": "20"},
                synthetic=False,
                trades=120,
                report={
                    "trades": 120,
                    "expectancy_r": 0.21,
                    "profit_factor": 1.4,
                    "net_inr": "123456.00",
                    "max_dd": 0.11,
                    "synthetic": False,
                    "equity": [1.0, 1.01],
                    "gates": {"win_rate": 0.45, "win_rate_ci95": [0.36, 0.54], "passed": True},
                },
            )
        )
        s.commit()


def test_requires_login(api: TestClient) -> None:
    for path in ("/overview", "/picks", "/strategies/swing_ft", f"/backtests/{BT_ID}"):
        assert api.get(f"/api/v1/paper-hub{path}").status_code == 401


def test_overview_has_five_cards_with_reports(api: TestClient) -> None:
    make_user()
    login(api)
    add_backtest()
    d = api.get("/api/v1/paper-hub/overview").json()
    ids = [c["id"] for c in d["strategies"]]
    five = ["swing_ft", "longterm_ft", "intraday_news", "options_intraday", "options_weekly"]
    assert ids[:5] == five and len(ids) == 15  # + 10 per-agent templates (multi-agent advisor)
    assert all(c["agent"].endswith("-trader") for c in d["strategies"])
    sw = d["strategies"][0]
    assert sw["backtest"]["win_rate_ci95"] == [0.36, 0.54] and sw["backtest"]["verdict"] == "pass"
    assert "equity" not in sw["backtest"]  # summaries stay small
    assert sw["walk_forward"] is None and sw["paper"] == {"account_id": None, "trades": 0}
    assert 1 <= len(sw["params"]) <= 5 and sw["rules"]


def test_strategy_detail_and_backtest(api: TestClient) -> None:
    make_user()
    login(api)
    add_backtest()
    d = api.get("/api/v1/paper-hub/strategies/swing_ft").json()
    assert d["backtest"]["report"]["equity"] == [1.0, 1.01] and len(d["history"]) == 1
    assert api.get("/api/v1/paper-hub/strategies/nope_x").status_code == 404
    assert api.get("/api/v1/paper-hub/strategies/BAD!").status_code == 422
    b = api.get(f"/api/v1/paper-hub/backtests/{BT_ID}").json()
    assert b["strategy_id"] == "swing_ft" and b["report"]["trades"] == 120
    assert api.get("/api/v1/paper-hub/backtests/bt-20990101000000-ffffff").status_code == 404
    assert api.get("/api/v1/paper-hub/backtests/../../etc").status_code == 404


def test_picks_only_from_the_five_strategies(api: TestClient) -> None:
    make_user()
    login(api)
    add_rec(strategy_id="swing_ft", created_at=datetime.now(UTC))
    add_rec(strategy_id="swing_s1_pullback", created_at=datetime.now(UTC))
    items = api.get("/api/v1/paper-hub/picks").json()["items"]
    assert [i["strategy_id"] for i in items] == ["swing_ft"]
    assert api.get("/api/v1/paper-hub/picks?hours=999").status_code == 422


def test_paper_stats_only_for_the_owner() -> None:
    seed_instruments()
    alice = make_user()
    bob = make_user("bob@example.com")
    enable(alice)
    add_rec(strategy_id="swing_ft", entry=Decimal(1340))
    asyncio.run(trader(FakeSender()).sweep())  # creates u{alice}-auto-swing
    with Session(get_engine()) as s:
        mine = paper_stats(s, alice, "swing_ft")
        assert mine["account_id"] == f"u{alice}-auto-swing" and mine["trades"] == 0
        assert mine["account_name"] == "Auto · Swing"
        assert paper_stats(s, bob, "swing_ft") == {"account_id": None, "trades": 0}
