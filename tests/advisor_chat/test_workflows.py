"""Workflow tools on synthetic data: plan_entry (validated, levels withheld when rejected),
plan_options, compare_symbols, review_portfolio, screen_long_term, strategy_attribution."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from retcom_market.advisor import db as adb
from sqlalchemy.orm import Session

from retcom.advisor_chat import tools
from retcom.advisor_chat.tools import base
from retcom.db import get_engine
from tests.advisor_chat import seed
from tests.v1.conftest import FakeRedis


@pytest.fixture
def db() -> Iterator[Session]:
    with Session(get_engine()) as s:
        yield s


def ctx(db: Session, uid: int = 1, **kw: Any) -> base.ToolContext:
    return base.ToolContext(db=db, user_id=uid, role="user", now=seed.NOW, **kw)


def run(name: str, args: dict[str, Any], c: base.ToolContext) -> base.ToolResult:
    return asyncio.run(tools.execute(name, args, c))


def test_plan_entry_rejected_for_thin_liquidity_withholds_levels(db: Session) -> None:
    seed.market()  # ADV about ₹8 crore: below the ₹10 crore floor
    r = run("plan_entry", {"symbol": "TESTCO", "horizon": "swing"}, ctx(db))
    assert r.ok, r.message
    v = r.data["validation"]
    assert v["verdict"] == "rejected" and "adv_floor" in v["failed_checks"]
    assert r.data["plan"] is None and not v["show_trade_plan"]


def test_plan_entry_liquid_symbol_is_conditional_with_plan(db: Session) -> None:
    seed.market("BIGCO", token="9002", volume=20_000_000)
    uid = seed.user("alice@example.com")
    seed.account(uid, "main")
    r = run(
        "plan_entry", {"symbol": "BIGCO", "horizon": "swing"}, ctx(db, uid=uid, redis=FakeRedis())
    )
    v = r.data["validation"]
    assert r.data["status"] == "plan" and v["verdict"] == "conditional" and v["show_trade_plan"]
    # no live quote, no regime snapshot, ad-hoc idea, no news fetch runs: each one is a reason
    assert set(v["failed_checks"]) == {
        "quote_live",
        "regime_fit",
        "validated_strategy",
        "news_feed_ok",
    }
    assert v["reward_risk"] == "2.00" and r.stale
    p = r.data["plan"]
    lo, hi = (Decimal(x) for x in p["entry_zone"])
    assert Decimal(p["stop"]) < lo <= hi and p["target_r"] == ["2", "3"]
    assert p["size"]["quantity"] > 0 and "Resistance" in r.data["notes"][0]


def test_plan_options_needs_budget_and_chain(db: Session) -> None:
    seed.market()
    assert run("plan_options", {"underlying": "TESTCO"}, ctx(db)).error_code == "no_data"
    r = run("plan_options", {"underlying": "TESTCO", "budget_inr": "5000"}, ctx(db))
    assert r.ok and r.data["status"] == "no_trade" and r.data["budget_inr"] == "5000.00"


def test_compare_symbols(db: Session) -> None:
    seed.market()
    seed.market("OTHERCO", token="9003", drift="-0.1", start_px=200)
    r = run("compare_symbols", {"symbols": ["TESTCO", "OTHERCO"], "horizon": "swing"}, ctx(db))
    assert r.ok and r.data["same_session"] and set(r.data["views"]) == {"TESTCO", "OTHERCO"}
    assert "close" in r.data["rows"]
    same = run("compare_symbols", {"symbols": ["TESTCO", "testco"], "horizon": "swing"}, ctx(db))
    assert same.error_code == "invalid_input"


def test_review_portfolio_own_positions(db: Session) -> None:
    seed.market()
    alice, bob = seed.user("alice@example.com"), seed.user("bob@example.com")
    assert run("review_portfolio", {}, ctx(db, uid=alice)).error_code == "no_data"
    seed.account(alice, "main")
    seed.account(bob, "other")
    from retcom.paper import models as pm

    with Session(get_engine()) as s:
        p = s.get(pm.Position, (f"acc{alice}main", "9001", "CNC"))
        assert p is not None
        p.qty, p.avg_price = 10, Decimal(150)
        s.commit()
    r = run("review_portfolio", {}, ctx(db, uid=alice, redis=FakeRedis()))
    assert r.ok and r.data["weights_pct"] == {"TESTCO": "100.00"} and r.data["no_stop"]


def test_screen_long_term_from_file(db: Session, tmp_path: Path) -> None:
    seed.market("BIGCO", token="9002", volume=20_000_000)
    rows = []
    for i, (rev, pat, cfo) in enumerate(
        [
            ("1000", "100", "110"),
            ("1200", "125", "120"),
            ("1450", "150", "160"),
            ("1750", "185", "190"),
        ]
    ):
        y = 2022 + i
        rows.append(
            {
                "symbol": "BIGCO",
                "period_end": f"{y}-03-31",
                "filed_on": f"{y}-05-20",
                "revenue_cr": rev,
                "pat_cr": pat,
                "cfo_cr": cfo,
                "ebit_cr": str(int(pat) * 2),
                "equity_cr": "1000",
                "total_debt_cr": "100",
                "interest_cr": "10",
                "shares_cr": "10",
            }
        )
    (tmp_path / "fundamentals_hist.json").write_text(
        json.dumps({"schema_version": "fundamentals_hist.v2", "rows": {"BIGCO": rows}})
    )
    r = run("screen_long_term", {"top_n": 5}, ctx(db, md_data_dir=tmp_path))
    assert r.ok and r.data["universe"] == 1, r.message
    assert [c["symbol"] for c in r.data["ranked"]] == ["BIGCO"]
    assert any("Survivorship" in c for c in r.data["caveats"]) and r.missing
    assert run("screen_long_term", {"top_n": 5}, ctx(db)).error_code == "no_data"


def test_strategy_attribution(db: Session) -> None:
    assert run("strategy_attribution", {"strategy_id": "nope"}, ctx(db)).error_code == "not_found"
    with Session(get_engine()) as s:
        s.add(
            adb.StrategyVersion(
                strategy_id="tech_swing",
                version=1,
                status="paper",
                params={},
                metrics={"out_of_sample": {"expectancy_r": "0.2"}},
            )
        )
        s.commit()
    r = run("strategy_attribution", {"strategy_id": "tech_swing"}, ctx(db))
    assert r.ok and r.data["verdict"] == "inconclusive"
    assert r.data["notes"] == ["No closed paper trades yet."]


def test_get_recommendations_empty_is_honest(db: Session) -> None:
    r = run("get_recommendations", {"style": "swing", "limit": 3}, ctx(db))
    assert r.ok and r.data["count"] == 0 and "none means no setup passed" in r.data["note"]
    assert run("get_recommendations", {"limit": 50}, ctx(db)).error_code == "invalid_input"
