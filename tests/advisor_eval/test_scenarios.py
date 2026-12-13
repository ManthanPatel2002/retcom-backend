"""M12 response evaluation: the 15 user scenarios of the master prompt (§18), end to end through
the orchestrator on seeded test data with a scripted model (FakeProvider). Each scenario checks
both sides: which tools and specialists ran (with their real statuses), and what the user gets
(verdict, cards, citations that resolve, grounded numbers, uncertainty notices, contradictions).

The scripted model only phrases; every number it writes is taken from the turn data it was given,
or is an injected wrong number that must be caught. Live-model runs are separate and opt-in."""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from retcom.advisor_chat import events as ev
from retcom.advisor_chat import orchestrator as orch
from retcom.advisor_chat.tools import base
from retcom.db import get_engine
from retcom.llm.fake import FakeProvider, FakeTurn, Recorded
from tests.advisor_chat import seed
from tests.advisor_chat.test_lifecycle import registry
from tests.advisor_chat.test_orchestrator import ctx, done, pack_of, step, turn
from tests.v1.conftest import FakeRedis

DISCLAIMER = "This is research, not personalised investment advice."


@pytest.fixture
def db() -> Iterator[Session]:
    with Session(get_engine()) as s:
        yield s


def statuses(events: list[Any]) -> dict[str, str]:
    """Final status per specialist agent and per tool step (``running`` never counts as done)."""
    out: dict[str, str] = {}
    for e in events:
        if isinstance(e, ev.AgentStatus) and e.status != "running":
            out[e.agent] = e.status
        if isinstance(e, ev.ToolStatus) and e.status != "running":
            out[e.tool] = e.status
    return out


def verdict(events: list[Any]) -> str:
    return next(e for e in events if isinstance(e, ev.ValidationEv)).verdict


def validation(events: list[Any]) -> ev.ValidationEv:
    return next(e for e in events if isinstance(e, ev.ValidationEv))


def cards(events: list[Any]) -> list[ev.Card]:
    return [c for e in events if isinstance(e, ev.Cards) for c in e.cards]


def citations(events: list[Any]) -> list[ev.Citation]:
    return [c for e in events if isinstance(e, ev.Citations) for c in e.items]


def cited_resolve(events: list[Any]) -> bool:
    """Every [E#] in the final text is a citation the user can open."""
    ids = set(re.findall(r"\[(E\d+)\]", done(events).final_text))
    return ids <= {c.id for c in citations(events)}


def evid(rec: Recorded, tool: str, n: int = 0) -> str:
    return str(step(pack_of(rec), tool)["evidence"][n])


def fundamentals_file(tmp: Path, symbol: str, *, healthy: bool) -> Path:
    rows = []
    for i in range(4):
        y = 2022 + i
        rev = 1000 + 250 * i
        rows.append(
            {
                "symbol": symbol,
                "period_end": f"{y}-03-31",
                "filed_on": f"{y}-05-20",
                "revenue_cr": str(rev),
                "pat_cr": str(rev // 10),
                "cfo_cr": str(rev // 9) if healthy else "-80",
                "ebit_cr": str(rev // 5) if healthy else "60",
                "equity_cr": "1000",
                "total_debt_cr": "100" if healthy else "4000",
                "interest_cr": "10" if healthy else "300",
                "shares_cr": "10",
            }
        )
    (tmp / "fundamentals_hist.json").write_text(
        json.dumps({"schema_version": "fundamentals_hist.v2", "rows": {symbol: rows}})
    )
    return tmp


# 1 ─ Find multibagger stocks ─────────────────────────────────────────────────────────────────────
def test_s01_multibagger_screen(db: Session, tmp_path: Path) -> None:
    seed.market("BIGCO", token="9002", volume=20_000_000)

    def say(rec: Recorded) -> FakeTurn:
        top = step(pack_of(rec), "screen_long_term")["data"]["ranked"][0]["symbol"]
        return FakeTurn(
            f"{top} ranks first on the quality screen [{evid(rec, 'screen_long_term')}]. {DISCLAIMER}"
        )

    c = ctx(db, md_data_dir=fundamentals_file(tmp_path, "BIGCO", healthy=True))
    events, _ = turn("Find multibagger stocks", c, FakeProvider([say]))
    st = statuses(events)
    assert st["screen_long_term"] == "ok" and "search_knowledge" in st
    assert {"technical", "news"} <= set(st)  # wave 2 on the screen's top names
    assert any(c.kind == "screen" for c in cards(events))
    assert not any(c.kind == "trade_plan" for c in cards(events))
    d = done(events)
    assert d.final_text.startswith("BIGCO ranks first") and cited_resolve(events)
    assert "multibagger" not in d.final_text.lower()  # never promised
    assert any("urvivorship" in n for n in d.notices) or any(
        "urvivorship" in json.dumps(c.data) for c in cards(events)
    )


# 2 ─ Analyze Reliance Industries ─────────────────────────────────────────────────────────────────
def test_s02_analyze_reliance(db: Session) -> None:
    seed.market("RELIANCE", token="9003")

    def say(rec: Recorded) -> FakeTurn:
        px = step(pack_of(rec), "get_quote")["data"]["price"]
        return FakeTurn(f"RELIANCE last closed at ₹{px} [{evid(rec, 'get_quote')}]. {DISCLAIMER}")

    events, _ = turn("Analyze Reliance Industries", ctx(db), FakeProvider([say]))
    st = statuses(events)
    assert {"technical", "fundamental", "news", "fundtech"} <= set(st)
    assert st["technical"] == "ok" and st["fundamental"] == "insufficient_data"
    d = done(events)
    assert "[unverified]" not in d.final_text and cited_resolve(events)
    assert any("not a live quote" in n for n in d.notices)
    assert any(c.kind == "metrics" for c in cards(events))
    assert verdict(events) in {"insufficient_data", "not_applicable", "conflicting_evidence"}


# 3 ─ Compare HDFC Bank and ICICI Bank ────────────────────────────────────────────────────────────
def test_s03_compare_banks(db: Session) -> None:
    seed.market("HDFCBANK", token="9004", volume=5_000_000)
    seed.market("ICICIBANK", token="9005", volume=5_000_000, drift="-0.10")
    fake = FakeProvider([FakeTurn(f"Both are compared on the same day's data. {DISCLAIMER}")])
    events, state = turn("Compare HDFC Bank and ICICI Bank", ctx(db), fake)
    assert state.intent is not None and state.intent.intent == "compare"
    assert sorted(state.intent.symbols) == ["HDFCBANK", "ICICIBANK"]
    assert statuses(events)["compare_symbols"] == "ok"
    data = step(pack_of(fake.requests[0]), "compare_symbols")["data"]
    assert set(data["symbols"]) == {"HDFCBANK", "ICICIBANK"} and data["rows"]
    assert any(c.kind == "metrics" and c.title == "Comparison" for c in cards(events))


# 4 ─ When should I buy Lenskart? (not in the data) ───────────────────────────────────────────────
def test_s04_unknown_company_is_not_invented(db: Session) -> None:
    seed.market()
    fake = FakeProvider(
        structured=[{"intent": "entry_plan", "horizon": None, "company_names": ["Lenskart"]}]
    )
    events, _ = turn("When should I buy Lenskart?", ctx(db), fake)
    assert done(events).final_text == orch.NO_SYMBOL_TEXT
    assert not fake.requests and statuses(events) == {}  # no data, no levels, no model answer
    assert not cards(events)


# 5 ─ What stop-loss should I consider? ───────────────────────────────────────────────────────────
def test_s05_stop_loss_general_then_from_code(db: Session) -> None:
    """No stock named: a general answer from the knowledge base, no levels. With a stock: the
    stop comes from code (structure or ATR), and targets are R multiples of the real risk."""
    seed.market("BIGCO", token="9002", volume=20_000_000)
    fake = FakeProvider(
        [FakeTurn(f"Place a stop where the setup is proven wrong [E1]. {DISCLAIMER}")],
        structured=[{"intent": "risk_sizing", "horizon": None, "company_names": []}],
    )
    events, _ = turn("What stop-loss should I consider?", ctx(db), fake)
    assert set(statuses(events)) == {"search_knowledge"} and not cards(events)
    assert verdict(events) == "not_applicable" and cited_resolve(events)
    events, _ = turn(
        "What stop-loss should I consider for BIGCO?",
        ctx(db),
        FakeProvider([FakeTurn(f"The stop comes from the checked plan [E1]. {DISCLAIMER}")]),
    )
    plan = next(c for c in cards(events) if c.kind == "trade_plan").data
    stop = Decimal(plan["stop"])
    low, high = Decimal(plan["entry_zone"][0]), Decimal(plan["entry_zone"][1])
    assert stop < low <= high and plan["stop_method"]
    rps = Decimal(plan["risk_per_share"])  # risk from the middle of the entry zone
    ref = stop + rps
    assert low <= ref <= high
    for tgt, r in zip(plan["targets"], plan["target_r"], strict=True):
        assert abs(Decimal(tgt) - (ref + rps * Decimal(r))) <= Decimal("0.10"), (tgt, r)


# 6 ─ Explain RSI ─────────────────────────────────────────────────────────────────────────────────
def test_s06_explain_rsi_uses_knowledge_only(db: Session) -> None:
    fake = FakeProvider([FakeTurn(f"RSI compares average gains and losses [E1]. {DISCLAIMER}")])
    events, _ = turn("Explain RSI", ctx(db), fake)
    assert set(statuses(events)) == {"search_knowledge"}
    assert verdict(events) == "not_applicable" and cited_resolve(events)
    assert citations(events)[0].kind == "kb"


# 7 ─ Find swing-trading setups ───────────────────────────────────────────────────────────────────
def test_s07_swing_setups_none_passed(db: Session) -> None:
    seed.market()
    fake = FakeProvider(
        [FakeTurn(f"No setup passed every rule today [E1]. {DISCLAIMER}")],
        structured=[{"intent": "swing_ideas", "horizon": "swing", "company_names": []}],
    )
    events, _ = turn("Find swing-trading setups", ctx(db), fake)
    st = statuses(events)
    assert st["get_recommendations"] == "ok" and st["get_regime"] in {"ok", "failed"}
    assert verdict(events) == "no_suitable_setup"
    assert not any(c.kind == "trade_plan" for c in cards(events))


# 8 ─ Defined-risk NIFTY options strategy ─────────────────────────────────────────────────────────
def test_s08_nifty_options_without_a_chain(db: Session) -> None:
    seed.market()
    fake = FakeProvider(
        [FakeTurn(f"The option chain is not available, so no strikes [E1]. {DISCLAIMER}")]
    )
    events, state = turn("Suggest a defined-risk NIFTY options strategy", ctx(db), fake)
    assert state.intent is not None and state.intent.intent == "options_strategy"
    assert "plan_options" in statuses(events)
    assert verdict(events) == "insufficient_data"
    assert any("9 out of 10" in n for n in done(events).notices)  # SEBI F&O risk disclosure
    assert not any(
        c.kind in {"trade_plan", "options_plan"} and c.data.get("legs") for c in cards(events)
    )


# 9 ─ Explain why a strategy failed ───────────────────────────────────────────────────────────────
def test_s09_why_a_strategy_failed(db: Session) -> None:
    registry(db)

    def answer(rec: Recorded) -> FakeTurn:
        res = json.loads(rec.messages[-1]["content"][0]["content"])
        missing = res["data"]["versions"][0]["approval_missing"]
        assert missing  # v3 lacks Gate 6 and out-of-sample evidence
        return FakeTurn(f"Version 3 has not passed Gate 6 yet [E1]. {DISCLAIMER}")

    fake = FakeProvider(
        [FakeTurn(tool_calls=(("get_strategy", {"strategy_id": "s2_breakout"}),)), answer]
    )
    events, state = turn("Explain why a strategy failed: s2_breakout", ctx(db), fake)
    assert statuses(events)["list_strategies"] == "ok"
    assert state.synth.tool_calls == 1 and not done(events).degraded


# 10 ─ Compare two paper-trading strategies ───────────────────────────────────────────────────────
def test_s10_compare_two_strategies(db: Session) -> None:
    registry(db)
    calls = (
        ("get_strategy", {"strategy_id": "s2_breakout"}),
        ("get_strategy", {"strategy_id": "t1_trend"}),
    )

    def answer(rec: Recorded) -> FakeTurn:
        results = rec.messages[-1]["content"]
        assert len(results) == 2 and not any(r.get("is_error") for r in results)
        return FakeTurn(f"Neither has validated paper results [E1]. {DISCLAIMER}")

    fake = FakeProvider([FakeTurn(tool_calls=calls), answer])
    events, state = turn("Compare two paper-trading strategies", ctx(db), fake)
    assert state.synth.tool_calls == 2 and cited_resolve(events)


# 11 ─ Missing market data ────────────────────────────────────────────────────────────────────────
def test_s11_missing_market_data(db: Session) -> None:
    seed.market()
    seed.market("THINCO", token="9006", n=20)
    events, _ = turn(
        "THINCO entry and stop loss",
        ctx(db),
        FakeProvider(
            [FakeTurn(f"There is not enough price history for levels [E1]. {DISCLAIMER}")]
        ),
    )
    assert verdict(events) == "insufficient_data"
    assert not any(c.kind == "trade_plan" for c in cards(events))
    v = validation(events)
    assert v.reasons  # the user is told why


# 12 ─ The News agent fails ───────────────────────────────────────────────────────────────────────
def test_s12_news_agent_fails(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    seed.market()

    async def down(a: Any, c: base.ToolContext) -> base.ToolResult:
        raise TimeoutError("news feed")

    monkeypatch.setitem(
        base.REGISTRY, "get_news", dataclasses.replace(base.REGISTRY["get_news"], handler=down)
    )
    events, _ = turn(
        "Analyze TESTCO", ctx(db), FakeProvider([FakeTurn(f"Mixed picture [E1]. {DISCLAIMER}")])
    )
    st = statuses(events)
    assert st["news"] in {"failed", "timeout"} and st["technical"] == "ok"
    d = done(events)
    assert any("News could not be checked" in n for n in d.notices) and not d.degraded


# 13 ─ Contradictory fundamental and technical signals ────────────────────────────────────────────
def test_s13_contradiction_is_surfaced(db: Session, tmp_path: Path) -> None:
    seed.market("BIGCO", token="9002", volume=20_000_000)
    c = ctx(db, md_data_dir=fundamentals_file(tmp_path, "BIGCO", healthy=False))
    fake = FakeProvider(
        [FakeTurn(f"The technical and fundamental views disagree [E1]. {DISCLAIMER}")]
    )
    events, _ = turn("Analyze BIGCO", c, fake)
    v = validation(events)
    assert v.verdict == "conflicting_evidence", (v.verdict, v.reasons)
    assert any("fundamental" in x and "technical" in x for x in v.contradictions)
    assert pack_of(fake.requests[0])["contradictions"]  # the model is told, it cannot hide it


# 14 ─ Stale market prices ────────────────────────────────────────────────────────────────────────
def test_s14_stale_price_is_labelled_and_blocks_a_clean_ok(db: Session) -> None:
    seed.market("BIGCO", token="9002", volume=20_000_000)
    say = FakeTurn(f"See the checked plan [E1]. {DISCLAIMER}")
    events, _ = turn("BIGCO entry and stop loss for swing", ctx(db), FakeProvider([say]))
    plan = next(c for c in cards(events) if c.kind == "trade_plan").data
    assert plan["quote_live"] is False and verdict(events) == "conditional"
    assert any("live" in r.lower() for r in validation(events).reasons)
    red = FakeRedis()
    seed.live_quote(red, "176.00", token="9002")
    events, _ = turn("BIGCO entry and stop loss for swing", ctx(db, redis=red), FakeProvider([say]))
    plan = next(c for c in cards(events) if c.kind == "trade_plan").data
    assert plan["quote_live"] is True


# 15 ─ Follow-up on the previous analysis ─────────────────────────────────────────────────────────
def test_s15_follow_up_refetches_and_never_reuses_old_numbers(db: Session) -> None:
    seed.market()
    history = [
        {"role": "user", "content": [{"type": "text", "text": "Analyze TESTCO"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "TESTCO closed at ₹999.10."}]},
    ]
    fake = FakeProvider(
        [FakeTurn(f"Earlier it was ₹999.10; check the current data [E1]. {DISCLAIMER}")]
    )
    events, state = turn("and what about the stop?", ctx(db), fake, history, ["TESTCO"])
    assert state.plan is not None and [s.tool for s in state.plan.steps] == ["get_quote"]
    assert state.plan.symbols == ["TESTCO"]
    assert "999.10" not in done(events).final_text  # an old price is never shown as fact
