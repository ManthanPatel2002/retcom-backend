"""M11 strategy lifecycle integration: the chat shows the registry honestly (validation label,
eligibility, what approval still needs, lineage, cost basis) and can never change it. A strategy
that is not eligible never yields a recommendation through the chat, and the only write (an admin
research request) needs the user's own words."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from retcom_market.advisor import db as adb
from sqlalchemy import func, select
from sqlalchemy.orm import Session

import retcom.advisor_chat as chat_pkg
from retcom.advisor_chat import intents, tools
from retcom.advisor_chat import orchestrator as orch
from retcom.advisor_chat.tools import base
from retcom.auth.models import AuditLog
from retcom.db import get_engine
from retcom.llm.fake import FakeProvider
from tests.advisor_chat import seed
from tests.advisor_chat.test_orchestrator import done, turn
from tests.v1.conftest import FakeRedis
from tests.v1.test_advisor_api import add_rec

PASSED = {
    "passed_backtest_gates": True,
    "gate6_passed": True,
    "out_of_sample": {"profit_factor": "1.4", "trades": 120},
    "provenance": {"code": "abc123"},
}


@pytest.fixture
def db() -> Iterator[Session]:
    with Session(get_engine()) as s:
        yield s


def ctx(db: Session, role: str = "user", text: str = "", **kw: Any) -> base.ToolContext:
    kw.setdefault("redis", FakeRedis())
    c = base.ToolContext(db=db, user_id=1, role=role, now=seed.NOW, **kw)  # type: ignore[arg-type]
    c.extras["user_text"] = text
    return c


def run(name: str, args: dict[str, Any], c: base.ToolContext) -> base.ToolResult:
    return asyncio.run(tools.execute(name, args, c))


def registry(db: Session) -> None:
    v = adb.StrategyVersion
    db.add_all(
        [
            v(strategy_id="s2_breakout", version=1, status="candidate", params={}, metrics={}),
            v(strategy_id="s2_breakout", version=2, status="approved", params={}, metrics=PASSED),
            v(
                strategy_id="s2_breakout",
                version=3,
                status="paper",
                params={"lookback": 20},
                metrics={"passed_backtest_gates": True},
            ),
            v(strategy_id="t1_trend", version=1, status="retired", params={}, metrics={}),
        ]
    )
    db.add(
        adb.Change(
            kind="strategy_status",
            target="s2_breakout v3",
            hypothesis="new version: wider stop",
            before={},
            after={"status": "candidate"},
            status="applied",
        )
    )
    db.add(
        adb.StrategyBacktest(
            id="bt-1",
            strategy_id="s2_breakout",
            strategy_version=2,
            kind="walk_forward",
            split="validate",
            start_day=(seed.NOW - timedelta(days=900)).date(),
            end_day=(seed.NOW - timedelta(days=30)).date(),
            trades=120,
            synthetic=False,
            params={},
            report={"metrics": {"profit_factor": "1.4"}, "cost_basis": {"brokerage": "zerodha"}},
        )
    )
    db.commit()


def statuses(db: Session) -> dict[tuple[str, int], str]:
    db.expire_all()
    rows = db.scalars(select(adb.StrategyVersion)).all()
    return {(r.strategy_id, r.version): r.status for r in rows}


def test_get_strategy_shows_lifecycle_honestly(db: Session) -> None:
    registry(db)
    r = run("get_strategy", {"strategy_id": "s2_breakout"}, ctx(db))
    assert r.ok
    by_v = {v["version"]: v for v in r.data["versions"]}
    assert by_v[2]["validation"] == "validated" and by_v[2]["approval_missing"] == []
    assert by_v[1]["validation"] == "not_trading" and by_v[1]["may_produce_ideas"] is False
    assert by_v[1]["not_eligible_reason"] == "LIFECYCLE_NOT_TRADING:candidate"
    missing = " ".join(by_v[3]["approval_missing"])
    assert "Gate 6" in missing and "out-of-sample" in missing
    assert by_v[3]["validation"] == "unvalidated"
    assert r.data["lineage"][0]["target"] == "s2_breakout v3"
    assert r.data["backtests"][0]["cost_basis"] == {"brokerage": "zerodha"}
    assert "never through chat" in r.data["lifecycle_note"]


def test_no_tool_changes_a_strategy_status(db: Session) -> None:
    registry(db)
    before = statuses(db)
    changes = db.scalar(select(func.count()).select_from(adb.Change))
    for role in ("user", "admin"):
        c = ctx(db, role=role, text="please file research: test a wider stop")
        for name, args in (
            ("list_strategies", {}),
            ("get_strategy", {"strategy_id": "s2_breakout"}),
            ("get_recommendations", {}),
            ("strategy_attribution", {"strategy_id": "s2_breakout"}),
            ("request_research", {"agent": "technical-trader", "idea": "test a wider ATR stop"}),
        ):
            run(name, args, c)
    assert statuses(db) == before
    assert db.scalar(select(func.count()).select_from(adb.Change)) == changes


def test_chat_package_never_calls_lifecycle_writers() -> None:
    """Static guard over every advisor_chat module: no lifecycle mover, no agents router."""
    writers = {"move", "new_version", "ensure_versions", "promote", "decide"}
    for f in Path(chat_pkg.__file__).parent.rglob("*.py"):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "retcom.agents_api.router", f.name
                assert not ({a.name for a in node.names} & writers), f.name
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "lifecycle"
            ):
                assert node.attr not in writers, f"{f.name}: lifecycle.{node.attr}"


def test_recommendation_from_a_strategy_no_longer_eligible_is_withheld(db: Session) -> None:
    registry(db)
    rid_candidate = add_rec(db, symbol="TATAMOTORS")  # s2_breakout v1: candidate now
    rid_ok = add_rec(db, symbol="INFY", run_id="20261205-1530-eod-def456")
    rec = db.get(adb.Recommendation, rid_ok)
    assert rec is not None
    rec.strategy_version = 2  # approved
    db.commit()
    r = run("get_recommendations", {}, ctx(db))
    ids = [i["id"] for i in r.data["items"]]
    assert ids == [rid_ok] and rid_candidate not in ids
    assert r.data["withheld_not_eligible"] == 1


def test_research_request_rules(db: Session) -> None:
    args = {
        "agent": "technical-trader",
        "horizon": "swing",
        "idea": "test a wider ATR stop on breakouts",
    }
    assert run("request_research", args, ctx(db, text="file research")).error_code == "forbidden"
    not_asked = run("request_research", args, ctx(db, role="admin", text="how is s2 doing?"))
    assert not_asked.error_code == "forbidden"
    r = run("request_research", args, ctx(db, role="admin", text="Queue a research idea: ..."))
    assert r.ok and r.data["status"] == "open"
    row = db.get(adb.ResearchRequest, r.data["id"])
    assert row is not None and row.agent == "technical-trader" and row.horizon == "swing"
    audits = db.scalars(select(AuditLog).where(AuditLog.action == "research_request")).all()
    assert len(audits) == 1
    red = FakeRedis()
    c = ctx(db, role="admin", text="research idea", redis=red)
    codes = [run("request_research", args, c).error_code for _ in range(11)]
    assert codes[:9] == [None] * 9 and codes[-1] == "rate_limited"


def test_lifecycle_change_requests_get_a_fixed_refusal(db: Session) -> None:
    for text in ("approve strategy s2_breakout v3", "Please retire the t1_trend strategy"):
        assert intents.is_lifecycle_request(text)
        p = FakeProvider(turns=[])
        events, _ = turn(text, ctx(db, role="admin"), p)
        assert done(events).final_text == orch.LIFECYCLE_TEXT
        assert p.requests == [] and [e.type for e in events if e.type == "tool_status"] == []
    for text in ("which strategies were approved last month?", "how did the retired ones do"):
        assert not intents.is_lifecycle_request(text)
