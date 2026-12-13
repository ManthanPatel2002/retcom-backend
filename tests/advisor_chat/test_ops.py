"""Operations (M14): circuit breakers for the model and Qdrant, and in-process metrics."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest

from retcom.advisor_chat import ops
from retcom.llm.fake import FakeProvider, FakeTurn
from retcom.llm.provider import LLMError
from retcom.llm.types import TurnResult, Usage


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture(autouse=True)
def reset_breakers() -> Iterator[None]:
    for b in (ops.LLM_BREAKER, ops.KNOWLEDGE_BREAKER):
        b.success()
    yield
    for b in (ops.LLM_BREAKER, ops.KNOWLEDGE_BREAKER):
        b.success()


def test_breaker_opens_half_opens_and_closes() -> None:
    clock = Clock()
    b = ops.Breaker("x", threshold=3, cooldown_s=60, clock=clock)
    for _ in range(2):
        b.failure()
    assert b.state == "closed" and b.allow()
    b.failure()
    assert b.state == "open" and not b.allow() and b.trips == 1
    clock.t += 59
    assert not b.allow()
    clock.t += 1
    assert b.allow() and b.state == "half_open"  # one trial call
    b.failure()  # the trial failed: open again at once, a new cool-down
    assert b.state == "open" and not b.allow() and b.trips == 2
    clock.t += 60
    assert b.allow()
    b.success()
    assert b.state == "closed" and b.failures == 0 and b.allow()


def _drain(p: Any) -> list[Any]:
    async def go() -> list[Any]:
        return [
            x
            async for x in p.stream_turn(
                system="s", messages=[], tools=[], effort="low", max_tokens=10
            )
        ]

    return asyncio.run(go())


def test_guarded_provider_fails_fast_when_open_and_ignores_refusals() -> None:
    b = ops.Breaker("llm-test", threshold=2, cooldown_s=60, clock=Clock())
    refused = FakeProvider([FakeTurn(error=LLMError("refusal"))] * 3)
    g = ops.GuardedProvider(refused, b)
    for _ in range(3):
        with pytest.raises(LLMError):
            _drain(g)
    assert b.state == "closed"  # a refusal is an answer, not an outage

    down = FakeProvider([FakeTurn(error=LLMError("overloaded"))] * 5)
    g = ops.GuardedProvider(down, b)
    for _ in range(2):
        with pytest.raises(LLMError):
            _drain(g)
    assert b.state == "open"
    calls = len(down.requests)
    with pytest.raises(LLMError) as e:
        _drain(g)
    assert e.value.code == "overloaded" and len(down.requests) == calls  # not called

    ok = ops.GuardedProvider(FakeProvider([FakeTurn("fine")]), ops.Breaker("y"))
    out = _drain(ok)
    assert isinstance(out[-1], TurnResult) and ok.model == "fake-model"


class Flaky:
    def __init__(self) -> None:
        self.calls = 0

    def search(self, q: Any, now: Any = None) -> Any:
        self.calls += 1
        raise ConnectionError("qdrant down")


def test_guarded_knowledge_stops_calling_a_dead_qdrant() -> None:
    inner = Flaky()
    g = ops.GuardedKnowledge(inner, ops.Breaker("kb", threshold=3, clock=Clock()))
    for _ in range(3):
        with pytest.raises(ConnectionError):
            g.search("q")
    with pytest.raises(ops.BreakerOpen):
        g.search("q")
    assert inner.calls == 3


def test_metrics_count_turns_without_text() -> None:
    m = ops.ChatMetrics()
    m.turn(
        intent="stock_analysis",
        verdict="conditional",
        degraded=False,
        error_code=None,
        steps=[("get_quote", "ok"), ("specialist_news", "failed")],
        usage=Usage(input_tokens=100, output_tokens=20),
        cost_usd=Decimal("0.0012"),
        seconds=4.2,
    )
    m.turn(
        intent=None,
        verdict=None,
        degraded=True,
        error_code="cancelled",
        steps=[],
        usage=Usage(),
        cost_usd=Decimal(0),
        seconds=75,
    )
    m.limited()
    s = m.snapshot()
    assert s["turns"] == 2 and s["degraded"] == 1 and s["cancelled"] == 1 and s["rate_limited"] == 1
    assert s["errors"] == {"cancelled": 1}
    assert s["steps"] == {"get_quote:ok": 1, "specialist_news:failed": 1}
    assert s["latency"] == {"le_5s": 1, "gt_60s": 1}
    assert s["tokens"]["input"] == 100 and s["cost_usd"] == "0.0012"
    assert set(s["breakers"]) == {"llm", "qdrant"}
