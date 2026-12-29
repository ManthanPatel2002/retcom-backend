"""OpenRouterProvider against a fake transport: request shape, streamed text and tool calls, the
history translation, error codes, the shared budget and call log. No network, no real key."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, SecretStr
from retcom_market.advisor import db as adb
from retcom_market.llm.config import default_cfg
from retcom_market.llm.openrouter import OpenRouter
from retcom_market.llm.router import ModelRouter
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from retcom.db import get_engine
from retcom.llm.openrouter_provider import OpenRouterProvider, to_messages
from retcom.llm.provider import LLMError
from retcom.llm.types import TextDelta, ToolOutcome, ToolSpec, Transcript, TurnResult

KEY = "sk-or-test-not-real"
CFG = default_cfg()
FIRST, SECOND = CFG.roles["chat"].models[:2]


class Q(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str


TOOL = ToolSpec("get_quote", "Quote.", Q)


@pytest.fixture(autouse=True)
def empty_log() -> Iterator[None]:
    yield
    with Session(get_engine()) as s, s.begin():
        s.execute(delete(adb.LlmCall))


def chunk(delta: dict[str, Any], finish: str | None = None, **kw: Any) -> dict[str, Any]:
    return {
        "model": FIRST,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        **kw,
    }


USAGE = {
    "prompt_tokens": 100,
    "completion_tokens": 20,
    "prompt_tokens_details": {"cached_tokens": 30},
    "cost": 0.0012,
}


def tool_part(i: int, args: str, name: str | None = None, cid: str | None = None) -> dict[str, Any]:
    fn = {"arguments": args} | ({"name": name} if name else {})
    return {"index": i, "function": fn} | ({"id": cid} if cid else {})


class Net:
    def __init__(self, *replies: Any) -> None:
        self.replies, self.sent = list(replies), []  # type: list[Any], list[dict[str, Any]]

    def models(self, req: httpx.Request) -> httpx.Response:
        params = ["structured_outputs", "tools"]
        rows = [
            {
                "id": m,
                "context_length": 1000,
                "supported_parameters": params,
                "pricing": {"prompt": "0", "completion": "0"},
            }
            for m in CFG.roles["chat"].models
        ]
        return httpx.Response(200, json={"data": rows})

    def chat(self, req: httpx.Request) -> httpx.Response:
        self.sent.append(json.loads(req.content))
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        if isinstance(r, httpx.Response):
            return r
        return httpx.Response(200, text="".join(f"data: {json.dumps(c)}\n\n" for c in r))


def provider(net: Net, **limits: int) -> OpenRouterProvider:
    cfg = CFG.model_copy(update={"limits": CFG.limits.model_copy(update=limits)})
    client = OpenRouter(
        cfg.openrouter,
        SecretStr(KEY),
        httpx.MockTransport(net.models),
        httpx.MockTransport(net.chat),
    )
    now: Callable[[], datetime] = lambda: datetime(2026, 12, 29, 6, tzinfo=UTC)
    return OpenRouterProvider(ModelRouter(get_engine(), client, cfg, now=now))


def run(p: OpenRouterProvider, allow_tools: bool = True) -> list[Any]:
    async def go() -> list[Any]:
        return [
            e
            async for e in p.stream_turn(
                system="sys",
                messages=[{"role": "user", "content": "q"}],
                tools=[TOOL],
                effort="medium",
                max_tokens=99_999,
                allow_tools=allow_tools,
            )
        ]

    return asyncio.run(go())


def log() -> list[adb.LlmCall]:
    with Session(get_engine()) as s:
        return list(s.scalars(select(adb.LlmCall).order_by(adb.LlmCall.id)))


def test_request_shape_text_usage_and_log() -> None:
    net = Net([chunk({"content": "RSI "}), chunk({"content": "is 58."}, "stop", usage=USAGE)])
    evs = run(provider(net))
    assert [e.text for e in evs[:-1]] == ["RSI ", "is 58."]
    assert all(isinstance(e, TextDelta) for e in evs[:-1])
    end = evs[-1]
    assert isinstance(end, TurnResult) and end.stop_reason == "end_turn"
    assert (end.usage.input_tokens, end.usage.cache_read_tokens) == (70, 30)
    assert end.usage.cost_usd == Decimal("0.0012") and end.served_by == FIRST
    sent = net.sent[0]
    assert sent["models"] == list(CFG.roles["chat"].models)
    assert sent["max_tokens"] == CFG.roles["chat"].max_tokens  # never above the configured cap
    assert sent["reasoning"] == {"effort": "medium", "exclude": True}
    assert sent["tool_choice"] == "auto" and sent["tools"][0]["function"]["name"] == "get_quote"
    (row,) = log()
    assert (row.role, row.status, row.model) == ("chat", "ok", FIRST)
    assert (row.prompt_tokens, row.completion_tokens) == (100, 20)
    assert KEY not in json.dumps(sent) and KEY not in repr(vars(row))


def test_tool_calls_are_joined_from_pieces() -> None:
    net = Net(
        [
            chunk({"tool_calls": [tool_part(0, '{"sym', "get_quote", "c1")]}),
            chunk({"tool_calls": [tool_part(0, 'bol": "TCS"}')]}),
            chunk({"tool_calls": [tool_part(1, '{"symbol": "INFY"}', "get_quote", "c2")]}),
            chunk({}, "tool_calls"),
        ]
    )
    end = run(provider(net))[-1]
    assert end.stop_reason == "tool_use"
    assert [(c.id, c.input["symbol"]) for c in end.tool_calls] == [("c1", "TCS"), ("c2", "INFY")]
    assert [b["type"] for b in end.assistant_content] == ["tool_use", "tool_use"]


def test_the_last_request_asks_for_text_only() -> None:
    net = Net([chunk({"content": "ok"}, "stop")])
    run(provider(net), allow_tools=False)
    assert net.sent[0]["tool_choice"] == "none"


def test_the_model_that_answered_stays_first() -> None:
    a = [chunk({"content": "x"}, "stop") | {"model": SECOND}]
    net = Net(a, a)
    p = provider(net)
    run(p)
    run(p)
    assert net.sent[1]["models"][0] == SECOND and set(net.sent[1]["models"]) == set(
        net.sent[0]["models"]
    )


def test_history_translation() -> None:
    t = Transcript()
    t.user_text("hi")
    t.assistant(
        [
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "c1", "name": "get_quote", "input": {"symbol": "TCS"}},
        ]
    )
    t.tool_results([ToolOutcome("c1", '{"ok": true}'), ToolOutcome("c2", "err", is_error=True)])
    t.user_text("again")
    out = to_messages("sys", t.messages)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool", "tool", "user"]
    call = out[2]["tool_calls"][0]
    assert call["id"] == "c1" and json.loads(call["function"]["arguments"]) == {"symbol": "TCS"}
    assert out[3] == {"role": "tool", "tool_call_id": "c1", "content": '{"ok": true}'}


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (httpx.Response(401, json={}), "auth"),
        (httpx.Response(429, json={}), "rate_limited"),
        (httpx.Response(402, json={}), "budget"),
        (httpx.Response(400, json={}), "provider_error"),
        (httpx.ReadTimeout("t"), "timeout"),
        (httpx.ConnectError("c"), "connection"),
        ([chunk({"content": "half"})], "provider_error"),  # ended without a finish reason
        ([chunk({"content": "x"}), {"error": {"code": 502}}], "provider_error"),
        ([chunk({"tool_calls": [tool_part(0, "{bad", "get_quote")]}, "tool_calls")], "invalid_output"),
        ([chunk({"tool_calls": [tool_part(0, "[1]", "get_quote")]}, "tool_calls")], "invalid_output"),
        ([chunk({"tool_calls": [tool_part(0, "{}")]}, "tool_calls")], "invalid_output"),
    ],
)  # fmt: skip
def test_failures_have_stable_codes_and_are_logged(reply: Any, code: str) -> None:
    with pytest.raises(LLMError) as e:
        run(provider(Net(reply)))
    assert e.value.code == code and KEY not in str(e.value) + e.value.detail
    assert log()[0].status == "error"


def test_daily_limit_stops_before_a_request() -> None:
    net = Net([chunk({"content": "ok"}, "stop")])
    p = provider(net, chat_daily_requests=1)
    run(p)
    with pytest.raises(LLMError) as e:
        run(p)
    assert e.value.code == "budget" and len(net.sent) == 1


def test_oversized_prompt_is_refused() -> None:
    net = Net()
    with pytest.raises(LLMError):
        run(provider(net, chat_prompt_chars=5))
    assert net.sent == [] and log() == []


def test_a_reader_that_leaves_is_logged_as_cancelled() -> None:
    p = provider(Net([chunk({"content": "a"}), chunk({"content": "b"}, "stop")]))

    async def go() -> None:
        gen = p.stream_turn(
            system="s",
            messages=[{"role": "user", "content": "q"}],
            tools=[],
            effort="low",
            max_tokens=100,
        )
        await anext(gen)
        await gen.aclose()  # type: ignore[attr-defined]

    asyncio.run(go())
    assert [(r.status, r.error_code) for r in log()] == [("error", "cancelled")]


def test_structured_answers_are_validated() -> None:
    def ask(text: str, finish: str = "stop") -> Any:
        net = Net([chunk({"content": text}, finish)])
        out = asyncio.run(
            provider(net).structured(system="s", prompt="p", output=Q, effort="low", max_tokens=100)
        )
        fmt = net.sent[0]["response_format"]
        assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
        assert "tools" not in net.sent[0]
        return out

    assert ask('{"symbol": "TCS"}')[0].symbol == "TCS"
    assert log()[0].role == "chat_intent"
    cases = (("not json", "stop", "invalid_output"), ('{"x": 1}', "stop", "invalid_output"),
             ("", "length", "max_tokens"), ("", "content_filter", "refusal"))  # fmt: skip
    for text, finish, code in cases:
        with pytest.raises(LLMError) as e:
            ask(text, finish)
        assert e.value.code == code


def test_missing_key_is_not_configured() -> None:
    router = ModelRouter(get_engine(), OpenRouter(CFG.openrouter, None), CFG)
    with pytest.raises(LLMError) as e:
        OpenRouterProvider(router)
    assert e.value.code == "not_configured"
