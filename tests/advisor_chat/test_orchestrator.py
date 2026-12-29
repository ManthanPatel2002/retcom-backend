"""Orchestrator end to end on the scripted provider and seeded test data: routing, parallel
specialists with real statuses, verdict fixed before the model writes, grounding and guard
checks on the stream, the allow-list for model tool calls, degradation and safe errors."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy.orm import Session

from retcom.advisor_chat import events as ev
from retcom.advisor_chat import orchestrator as orch
from retcom.advisor_chat import planner, synthesis
from retcom.advisor_chat.tools import base
from retcom.config import get_settings
from retcom.db import get_engine
from retcom.llm.fake import FakeProvider, FakeTurn, Recorded
from retcom.llm.provider import LLMError, LLMProvider
from tests.advisor_chat import seed
from tests.advisor_chat.test_tools import StubKnowledge
from tests.v1.conftest import FakeRedis


@pytest.fixture
def db() -> Iterator[Session]:
    with Session(get_engine()) as s:
        yield s


def ctx(db: Session, **kw: Any) -> base.ToolContext:
    kw.setdefault("redis", FakeRedis())
    kw.setdefault("knowledge", StubKnowledge())
    return base.ToolContext(db=db, user_id=1, role="user", now=seed.NOW, **kw)


def turn(
    text: str,
    c: base.ToolContext,
    provider: LLMProvider | None,
    history: list[dict[str, Any]] | None = None,
    context_symbols: list[str] | None = None,
    factory: Callable[[], LLMProvider] | None = None,
) -> tuple[list[Any], orch.TurnState]:
    state = orch.TurnState()

    def default_factory() -> LLMProvider:
        if provider is None:
            raise LLMError("not_configured")
        return provider

    req = orch.TurnRequest(text, "conv1", "req1", history or [], context_symbols or [])

    async def go() -> list[Any]:
        return [
            e
            async for e in orch.safe_turn(req, c, get_settings(), factory or default_factory, state)
        ]

    return asyncio.run(go()), state


def kinds(events: list[Any]) -> list[str]:
    return [e.type for e in events]


def done(events: list[Any]) -> ev.Done:
    d = events[-1]
    assert isinstance(d, ev.Done), events[-1]
    return d


def pack_of(rec: Recorded) -> dict[str, Any]:
    msg = rec.messages[-1]["content"][0]["text"]
    m = re.search(r"<turn_data>\n(.*)\n</turn_data>", msg, re.DOTALL)
    assert m
    return json.loads(m.group(1))  # type: ignore[no-any-return]


def step(pack: dict[str, Any], tool: str) -> dict[str, Any]:
    return next(s for s in pack["results"] if s["tool"] == tool)


# ── routing ─────────────────────────────────────────────────────────────────────────────────────
def test_routing_policy() -> None:
    cfg = planner.load()
    for name, ic in cfg.intent.items():
        if name != "backtest_request":
            assert "request_backtest" not in ic.llm_tools, name
    from retcom.advisor_chat import intents

    concept = planner.build(intents.IntentResult("concept_explain", [], None, "rules"), "RSI?")
    assert [s.tool for s in concept.steps] == ["search_knowledge"]  # knowledge only
    screen = planner.build(intents.IntentResult("long_term_screen", [], "long_term", "rules"), "x")
    assert [s.tool for s in screen.steps] == ["screen_long_term", "search_knowledge"]
    assert len(screen.pending) == 2  # technicals and news on the top 3, after the screen


# ── happy paths ─────────────────────────────────────────────────────────────────────────────────
def test_concept_uses_knowledge_only(db: Session) -> None:
    fake = FakeProvider(
        [
            FakeTurn(
                "RSI compares average gains and losses over a period [E1]. "
                "This is research, not personalised investment advice."
            )
        ]
    )
    events, state = turn("What is RSI?", ctx(db), fake)
    assert kinds(events)[:2] == ["meta", "plan"]
    assert not any(isinstance(e, ev.AgentStatus) for e in events)
    v = next(e for e in events if isinstance(e, ev.ValidationEv))
    assert v.verdict == "not_applicable"
    d = done(events)
    assert "[E1]" in d.final_text and not d.degraded
    cites = next(e for e in events if isinstance(e, ev.Citations)).items
    assert cites[0].kind == "kb" and cites[0].label.startswith("RSI")
    assert "request_backtest" not in fake.requests[0].tools  # admin tools hidden from users
    assert state.cost_usd > 0


def test_stock_analysis_specialists_and_grounding(db: Session) -> None:
    seed.market()

    def first(rec: Recorded) -> FakeTurn:
        q = step(pack_of(rec), "get_quote")
        return FakeTurn(
            f"TESTCO last close is ₹{q['data']['price']} [{q['evidence'][0]}]. "
            "A hidden level sits at ₹987.65 today."
        )

    def rewrite(rec: Recorded) -> FakeTurn:
        assert "987.65" in rec.messages[-1]["content"][0]["text"]  # the check names it
        return FakeTurn("TESTCO has a mixed picture [E1]. This is research, not advice.")

    fake = FakeProvider([first, rewrite])
    events, state = turn("Analyze TESTCO", ctx(db), fake)
    agents = {
        e.agent: e.status for e in events if isinstance(e, ev.AgentStatus) and e.status != "running"
    }
    assert set(agents) == {"technical", "fundamental", "news", "fundtech"}
    assert agents["technical"] == "ok"
    streamed = "".join(e.text for e in events if isinstance(e, ev.Delta))
    assert "987.65" not in streamed and "[unverified]" in streamed
    d = done(events)
    assert d.final_text.startswith("TESTCO has a mixed picture [E1]")
    assert state.synth.rewrites == 1
    assert any("not a live quote" in n for n in d.notices)
    assert any(
        c.kind == "metrics" for c in next(e for e in events if isinstance(e, ev.Cards)).cards
    )


def test_guard_holds_directive_sentences(db: Session) -> None:
    seed.market()
    bad = FakeTurn("Buy now, this is a sure shot. The data is mixed [E1].")
    events, _state = turn("Analyze TESTCO", ctx(db), FakeProvider([bad, bad]))
    streamed = "".join(e.text for e in events if isinstance(e, ev.Delta))
    assert "sure shot" not in streamed and "The data is mixed [E1]." in streamed
    d = done(events)
    assert "sure shot" not in d.final_text and "Buy now" not in d.final_text
    assert any("could not be verified" in n for n in d.notices)


def test_model_tool_calls_follow_the_allow_list(db: Session) -> None:
    seed.market()
    fake = FakeProvider(
        [
            FakeTurn(
                tool_calls=(
                    ("request_backtest", {"strategy_id": "x"}),
                    ("get_company_profile", {"symbol": "TESTCO"}),
                )
            ),
            FakeTurn("TESTCO Ltd is listed on NSE [E1]."),
        ]
    )
    events, state = turn("Analyze TESTCO", ctx(db), fake)
    results = fake.requests[1].messages[-1]["content"]
    assert results[0]["is_error"] and "not allowed" in results[0]["content"]
    assert "is_error" not in results[1]
    assert state.synth.tool_calls == 1 and not done(events).degraded


def test_entry_plan_card_only_when_the_verdict_allows(db: Session) -> None:
    seed.market()  # thin: below the ADV floor
    seed.market("BIGCO", token="9002", volume=20_000_000)
    say = FakeTurn("See the checked data [E1].")
    events, _ = turn("BIGCO entry and stop loss for swing", ctx(db), FakeProvider([say]))
    v = next(e for e in events if isinstance(e, ev.ValidationEv))
    cards = next(e for e in events if isinstance(e, ev.Cards)).cards
    assert v.verdict == "conditional"
    plan = next(c for c in cards if c.kind == "trade_plan")
    assert plan.data["symbol"] == "BIGCO" and plan.data["stop"]
    events, _ = turn("TESTCO entry and stop loss", ctx(db), FakeProvider([say]))
    v = next(e for e in events if isinstance(e, ev.ValidationEv))
    assert v.verdict == "rejected"
    cards_ev = [e for e in events if isinstance(e, ev.Cards)]
    assert not any(c.kind == "trade_plan" for e in cards_ev for c in e.cards)


def test_follow_up_refetches_prices(db: Session) -> None:
    seed.market()
    history = [
        {"role": "user", "content": [{"type": "text", "text": "Analyze TESTCO"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "Mixed."}]},
    ]
    fake = FakeProvider([FakeTurn("The stop is not in this data [E1].")])
    _events, state = turn("and what about the stop?", ctx(db), fake, history, ["TESTCO"])
    assert state.plan is not None and [s.tool for s in state.plan.steps] == ["get_quote"]
    assert fake.requests[0].messages[0]["content"][0]["text"] == "Analyze TESTCO"


# ── refusals and questions back ─────────────────────────────────────────────────────────────────
def test_execution_requests_are_refused_without_the_model(db: Session) -> None:
    seed.market()
    fake = FakeProvider([])
    events, _ = turn("place an order for TESTCO", ctx(db), fake)
    assert kinds(events) == ["meta", "validation", "done"]
    assert done(events).final_text == orch.EXECUTION_TEXT and not fake.requests


def test_missing_symbol_is_asked_for(db: Session) -> None:
    fake = FakeProvider(
        structured=[{"intent": "stock_analysis", "horizon": None, "company_names": []}]
    )
    events, state = turn("can you look at this one for me", ctx(db), fake)
    assert done(events).final_text == orch.NO_SYMBOL_TEXT
    assert len(fake.structured_prompts) == 1 and state.intent and state.intent.source == "llm"


# ── degradation ─────────────────────────────────────────────────────────────────────────────────
def test_no_model_gives_a_plain_summary(db: Session) -> None:
    seed.market()
    events, _state = turn("Analyze TESTCO", ctx(db), None)
    d = done(events)
    assert d.degraded and "OPENROUTER_API_KEY is missing" in " ".join(d.notices)
    assert "technical" in d.final_text and "not personalised investment advice" in d.final_text
    assert "validation" in kinds(events)


def test_model_outage_mid_turn_degrades(db: Session) -> None:
    seed.market()
    fake = FakeProvider([FakeTurn(error=LLMError("overloaded", "529"))])
    events, _ = turn("Analyze TESTCO", ctx(db), fake)
    d = done(events)
    assert d.degraded and "529" not in d.final_text + " ".join(d.notices)


def test_failed_specialist_is_shown_failed(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    seed.market()

    async def boom(a: Any, c: base.ToolContext) -> base.ToolResult:
        raise RuntimeError("feed parser exploded at /srv/secret")

    monkeypatch.setitem(
        base.REGISTRY, "get_news", dataclasses.replace(base.REGISTRY["get_news"], handler=boom)
    )
    events, _ = turn("Analyze TESTCO", ctx(db), FakeProvider([FakeTurn("Mixed [E1].")]))
    news = [e for e in events if isinstance(e, ev.AgentStatus) and e.agent == "news"]
    assert [e.status for e in news] == ["running", "failed"]
    d = done(events)
    assert any("News could not be checked" in n for n in d.notices)
    assert "secret" not in json.dumps([e.model_dump() for e in events], default=str)


def test_unexpected_error_is_generic(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    seed.market()

    def broken(*a: Any, **k: Any) -> Any:
        raise KeyError("internal detail")

    monkeypatch.setattr(planner, "build", broken)
    events, state = turn("Analyze TESTCO", ctx(db), FakeProvider([]))
    assert isinstance(events[-1], ev.ErrorEv) and "internal" not in events[-1].message
    assert state.error_code == "internal_error"


# ── stream filter ───────────────────────────────────────────────────────────────────────────────
def test_stream_filter_splits_safely() -> None:
    from decimal import Decimal

    f = synthesis.StreamFilter({Decimal("177.75")}, {"E1"})
    out = "".join(
        f.feed(p) for p in ["Price is 17", "7.75 [E1]. Ba", "d 999.99 [E9] here.", "\nEnd"]
    )
    out += f.flush()
    assert out == "Price is 177.75 [E1]. Bad [unverified]  here.\nEnd"
