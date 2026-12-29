"""M4 tool layer: registry safety, execution failure paths, user scoping and the data tools on a
throwaway test DB with synthetic data."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from retcom_market.llm.openrouter import strict_schema
from retcom_market.rag.models import Evidence, SearchQuery, SearchResult
from retcom_market.specialists.loaders import option_chain
from sqlalchemy.orm import Session

from retcom.advisor_chat import tools
from retcom.advisor_chat.tools import base
from retcom.db import get_engine
from tests.advisor_chat import seed
from tests.v1.conftest import FakeRedis

TOOLS_DIR = Path(tools.__file__).parent
EXPECTED = {
    "get_idea",
    "resolve_symbol",
    "get_company_profile",
    "get_quote",
    "get_ohlcv",
    "get_regime",
    "get_technicals",
    "get_fundamentals",
    "get_fundtech",
    "get_news",
    "get_option_chain",
    "calc_risk_reward",
    "calc_position_size",
    "calc_option_payoff",
    "search_knowledge",
    "search_documents",
    "list_strategies",
    "get_strategy",
    "get_paper_results",
    "request_backtest",
    "plan_entry",
    "plan_options",
    "compare_symbols",
    "review_portfolio",
    "screen_long_term",
    "strategy_attribution",
    "get_recommendations",
    "request_research",
}


@pytest.fixture
def db() -> Iterator[Session]:
    with Session(get_engine()) as s:
        yield s


def ctx(db: Session, uid: int = 1, role: str = "user", **kw: Any) -> base.ToolContext:
    return base.ToolContext(db=db, user_id=uid, role=role, now=seed.NOW, **kw)  # type: ignore[arg-type]


def run(name: str, args: dict[str, Any], c: base.ToolContext) -> base.ToolResult:
    return asyncio.run(tools.execute(name, args, c))


# ── registry and schema safety ──────────────────────────────────────────────────────────────────
def _walk(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_registry_is_exactly_the_reviewed_tool_set() -> None:
    assert set(tools.REGISTRY) == EXPECTED
    assert sorted(n for n, t in tools.REGISTRY.items() if t.admin_only) == [
        "request_backtest",
        "request_research",
    ]


def test_schemas_are_strict_and_carry_no_identity_fields() -> None:
    for t in tools.REGISTRY.values():
        sch = strict_schema(t.input_model)
        for node in _walk(sch):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False, t.name
            props = node.get("properties", {})
            assert not {"user_id", "owner_user_id", "account_id", "role"} & set(props), t.name


def test_specs_hide_admin_tools_from_users_and_are_ordered() -> None:
    user = [s.name for s in tools.specs("user")]
    assert "request_backtest" not in user and user == sorted(user)
    assert "request_backtest" in [s.name for s in tools.specs("admin")]
    assert [s.name for s in tools.specs("user", frozenset({"get_quote"}))] == ["get_quote"]


def test_tools_never_write_trade_or_run_code() -> None:
    """Static guard: no broker or trading imports, no session writes, no raw SQL, no code
    execution anywhere in the tools package (the one admin write, a research request, goes
    through the agents service)."""
    banned_imports = (
        "retcom.trading",
        "retcom.broker_api",
        "retcom.paper.commands",
        "retcom.paper.service",
        "retcom_market.sim",
        "subprocess",
        "os",
    )
    banned_calls = {
        "add",
        "add_all",
        "delete",
        "commit",
        "merge",
        "flush",
        "text",
        "eval",
        "exec",
        "system",
        "popen",
    }
    for f in TOOLS_DIR.glob("*.py"):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
            elif isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            else:
                mods = []
            for m in mods:
                assert not m.startswith(banned_imports), f"{f.name} imports {m}"
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                assert name not in banned_calls, f"{f.name} calls {name}"


# ── execute(): validation, authz, failures ──────────────────────────────────────────────────────
def test_unknown_tool_and_invalid_input(db: Session) -> None:
    r = run("place_" + "order", {}, ctx(db))
    assert not r.ok and r.error_code == "unknown_tool"
    r = run("get_quote", {"symbol": "TESTCO", "user_id": 2}, ctx(db))
    assert not r.ok and r.error_code == "invalid_input" and "user_id" in r.message
    r = run("get_quote", {"symbol": "DROP TABLE;"}, ctx(db))
    assert r.error_code == "invalid_input"


def test_admin_tool_forbidden_for_users(db: Session) -> None:
    r = run("request_backtest", {"step": 5}, ctx(db, role="user"))
    assert not r.ok and r.error_code == "forbidden"


def test_handler_failure_is_safe_and_timeout_is_reported(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(a: Any, c: base.ToolContext) -> base.ToolResult:
        raise RuntimeError("password=hunter2 at /srv/secret")

    async def slow(a: Any, c: base.ToolContext) -> base.ToolResult:
        await asyncio.sleep(1)
        raise AssertionError

    t = tools.REGISTRY["get_regime"]
    monkeypatch.setitem(
        tools.REGISTRY, "get_regime", base.Tool(t.name, t.description, t.input_model, boom)
    )
    r = run("get_regime", {}, ctx(db))
    assert r.error_code == "internal_error" and "hunter2" not in r.model_dump_json()
    monkeypatch.setitem(
        tools.REGISTRY,
        "get_regime",
        base.Tool(t.name, t.description, t.input_model, slow, timeout_s=0.05),
    )
    assert run("get_regime", {}, ctx(db)).error_code == "timeout"


# ── market data ─────────────────────────────────────────────────────────────────────────────────
def test_resolve_symbol(db: Session) -> None:
    seed.market()
    r = run("resolve_symbol", {"query": "testco"}, ctx(db))
    assert r.ok and r.data["matches"][0]["symbol"] == "TESTCO" and not r.data["ambiguous"]
    r = run("resolve_symbol", {"query": "TESTCO Ltd"}, ctx(db))
    assert r.ok and r.data["matches"][0]["symbol"] == "TESTCO"
    assert run("resolve_symbol", {"query": "NOPE"}, ctx(db)).error_code == "not_found"


def test_quote_live_vs_last_close_label(db: Session) -> None:
    seed.market()
    r = run("get_quote", {"symbol": "testco"}, ctx(db, redis=FakeRedis()))
    assert r.ok and r.data["live"] is False and r.data["label"] == "last close, not live"
    assert r.stale and r.missing and r.snapshot_id and r.snapshot_id.startswith("bars1d:TESTCO:")
    redis = FakeRedis()
    seed.live_quote(redis, "180.35")
    r = run("get_quote", {"symbol": "TESTCO"}, ctx(db, redis=redis))
    assert r.data["live"] is True and r.data["price"] == "180.35" and not r.stale
    assert run("get_quote", {"symbol": "UNKNOWN"}, ctx(db)).error_code == "not_found"


def test_ohlcv_summary_is_bounded(db: Session) -> None:
    days = seed.market()
    r = run("get_ohlcv", {"symbol": "TESTCO", "days": 30}, ctx(db))
    assert r.ok and r.data["to"] == days[-1].isoformat() and len(r.data["last_5"]) == 5
    assert r.data["source"] == "hist.candles_1d" and r.data["bars"] <= 30
    too_long = run("get_ohlcv", {"symbol": "TESTCO", "days": 5000}, ctx(db))
    assert too_long.error_code == "invalid_input"


def test_technicals_from_specialist_carry_sources(db: Session) -> None:
    seed.market()
    r = run("get_technicals", {"symbol": "TESTCO", "horizon": "swing"}, ctx(db))
    assert r.ok and r.data["agent"] == "technical-trader"
    assert r.data["status"] in ("ok", "partial") and r.sources
    assert all(f["source"] for f in r.data["facts"])
    calc_ids = {c["id"] for c in r.data["calculations"]}
    assert all(lv["basis"] in calc_ids for lv in r.data["levels"])


def test_fundamentals_without_data_is_insufficient(db: Session, tmp_path: Path) -> None:
    seed.market()
    r = run(
        "get_fundamentals",
        {"symbol": "TESTCO", "horizon": "long_term"},
        ctx(db, md_data_dir=tmp_path),
    )
    assert r.ok and r.data["status"] == "insufficient_data" and r.missing
    assert r.data["view"] is None and not r.data["levels"]


def test_news_tool_and_option_chain_without_snapshot(db: Session) -> None:
    seed.market()
    seed.news("TESTCO")
    r = run("get_news", {"symbol": "TESTCO", "hours": 24}, ctx(db))
    assert r.ok and any(s.startswith("news:") for s in r.sources)
    assert r.data["view"]["bias"] == "neutral"
    r = run("get_option_chain", {"underlying": "TESTCO"}, ctx(db))
    assert r.ok and r.data["status"] == "insufficient_data"


# ── calculators and user scoping ────────────────────────────────────────────────────────────────
def test_calc_risk_reward_and_payoff(db: Session) -> None:
    seed.market()
    r = run(
        "calc_risk_reward",
        {"symbol": "TESTCO", "side": "long", "entry": "100.02", "stop": "95", "targets": ["110"]},
        ctx(db),
    )
    assert r.ok and r.data["r_multiples"] == ["2.00"] and r.data["tick"] == "0.05"
    legs = [
        {"kind": "CE", "strike": "100", "side": "buy", "premium": "6", "lots": 1},
        {"kind": "CE", "strike": "110", "side": "sell", "premium": "2", "lots": 1},
    ]
    p = run("calc_option_payoff", {"underlying": "TESTCO", "legs": legs}, ctx(db))
    assert p.ok and p.data["lot_size"] == 500 and p.data["max_loss_inr"] == "2000.00"
    assert p.data["defined_risk"] is True
    r = run("calc_option_payoff", {"underlying": "NOOPT", "legs": legs[:1]}, ctx(db))
    assert r.error_code == "not_found"


def test_position_size_uses_own_paper_capital_only(db: Session) -> None:
    alice, bob = seed.user("alice@example.com"), seed.user("bob@example.com")
    seed.account(bob, "bob-main", capital="9000000")
    args = {"symbol": None, "side": "long", "entry": "100", "stop": "95"}
    assert run("calc_position_size", args, ctx(db, uid=alice)).error_code == "no_data"
    seed.account(alice, "alice-main", capital="500000")
    r = run("calc_position_size", args, ctx(db, uid=alice))
    assert r.ok and r.data["capital_inr"] == "500000.00"
    assert "alice-main" in r.data["capital_source"]
    assert r.data["quantity"] > 0 and r.data["risk_pct"] == "0.5"


def test_paper_results_scoped_to_user(db: Session) -> None:
    alice, bob = seed.user("alice@example.com"), seed.user("bob@example.com")
    seed.account(bob, "bob-main")
    assert run("get_paper_results", {}, ctx(db, uid=alice)).error_code == "no_data"
    seed.account(alice, "alice-main")
    r = run("get_paper_results", {}, ctx(db, uid=alice))
    assert [a["account"] for a in r.data["accounts"]] == ["alice-main"]
    assert r.data["accounts"][0]["realized_pnl_inr"] == "1234.50"


def test_strategy_tools_on_empty_registry(db: Session) -> None:
    r = run("list_strategies", {}, ctx(db))
    assert r.ok and r.data["count"] == 0 and r.data["passed_backtest_gates"] == 0
    assert run("get_strategy", {"strategy_id": "swing_ft"}, ctx(db)).error_code == "not_found"
    assert run("get_strategy", {"strategy_id": "../etc"}, ctx(db)).error_code == "invalid_input"


# ── knowledge ───────────────────────────────────────────────────────────────────────────────────
class StubKnowledge:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.seen: list[SearchQuery] = []

    def search(self, q: SearchQuery, now: Any = None) -> SearchResult:
        self.seen.append(q)
        if self.fail:
            raise ConnectionError("qdrant down at 10.0.0.1")
        ev = Evidence(
            citation="kb:05-technical-analysis/rsi.md#definition",
            kind="knowledge",
            title="RSI",
            source="knowledge/05-technical-analysis/rsi.md",
            heading="Definition",
            snippet="RSI = 100 - 100/(1+RS) " * 80,
            score=0.9,
            markers=("fact",),
            published_at=seed.NOW - timedelta(days=3),
        )
        return SearchResult(query=q.text, mode="hybrid", results=(ev,), as_of=seed.NOW)


def test_search_knowledge_and_outage(db: Session) -> None:
    kb = StubKnowledge()
    r = run(
        "search_knowledge",
        {"query": "what is rsi", "include_strategy_docs": False, "domain": None},
        ctx(db, knowledge=kb),
    )
    assert r.ok and r.sources == ["kb:05-technical-analysis/rsi.md#definition"]
    assert len(r.data["results"][0]["snippet"]) <= 700 and kb.seen[0].kinds == ("knowledge",)
    r = run(
        "search_documents", {"query": "contract win", "symbol": "testco"}, ctx(db, knowledge=kb)
    )
    assert r.ok and kb.seen[-1].filters.symbols == ("TESTCO",)
    down = run("search_knowledge", {"query": "rsi"}, ctx(db, knowledge=StubKnowledge(fail=True)))
    assert down.error_code == "unavailable" and "10.0.0.1" not in down.model_dump_json()
    assert run("search_knowledge", {"query": "rsi"}, ctx(db)).error_code == "unavailable"


# ── loaders: fundamentals file and stored chain snapshots ───────────────────────────────────────
def test_fundamentals_file_loader_snapshot(tmp_path: Path) -> None:
    import json

    from retcom.advisor_chat.tools import data

    (tmp_path / "fundamentals_hist.json").write_text(
        json.dumps(
            {
                "schema_version": "fundamentals_hist.v2",
                "rows": {"TESTCO": [{"filed_on": "2026-05-20", "period_end": "2026-03-31"}]},
            }
        )
    )
    fin = data.fundamentals(tmp_path, "TESTCO")
    assert fin is not None and fin.snapshot_id.startswith("fund:TESTCO:")
    assert str(fin.rows[0]["filed_on"]) == "2026-05-20"
    assert data.fundamentals(tmp_path, "OTHER") is None
    assert data.fundamentals(None, "TESTCO") is None


def test_option_chain_from_snapshots(db: Session) -> None:
    from datetime import date
    from decimal import Decimal as D

    from retcom_market.md import db as mdb

    ts = seed.NOW - timedelta(minutes=2)
    exp = date(2026, 12, 29)
    with Session(get_engine()) as s:
        for i, k in enumerate((90, 95, 100, 105, 110)):
            for opt in ("CE", "PE"):
                tok = f"8{i}{0 if opt == 'CE' else 1}"
                s.add(
                    mdb.Instrument(
                        token=tok,
                        exchange="NFO",
                        kind=opt,
                        symbol=f"TESTCO26DEC{k}{opt}",
                        underlying="TESTCO",
                        name="TESTCO",
                        lot_size=500,
                        tick_size=D("0.05"),
                        expiry=exp,
                        strike=D(k),
                        multiplier=D(1),
                        settlement="physical",
                        underlying_token="9001",
                        is_index_underlying=False,
                        active=True,
                        updated_at=seed.NOW,
                    )
                )
                s.add(
                    mdb.ChainSnapshot(
                        ts=ts,
                        token=tok,
                        underlying="TESTCO",
                        expiry=exp,
                        strike=D(k),
                        opt=opt,
                        ltp=D(5),
                        bid=D("4.9"),
                        ask=D("5.1"),
                        bid_qty=100,
                        ask_qty=100,
                        volume=1000,
                        oi=10_000 + 1000 * i,
                        underlying_px=D(100),
                        iv=D("0.22"),
                    )
                )
        s.commit()
    ch = option_chain(db, "TESTCO", seed.NOW)
    assert ch is not None and len(ch.chain.strikes) == 5 and ch.chain.lot_size == 500
    assert ch.expiry == exp and ch.snapshot_id.startswith("chain:TESTCO:")
    assert ch.chain.strikes[0].call.iv == D("22.000000")
    r = run("get_option_chain", {"underlying": "TESTCO"}, ctx(db))
    assert r.ok and r.data["status"] in ("ok", "partial") and r.snapshot_id == ch.snapshot_id
