"""Conversation memory: ownership (another user's ids are "not found"), saving a real turn,
history shape, cascade delete with audit, stated-only preferences (and their effect on the
validator), feedback, and the limits."""

from __future__ import annotations

import asyncio
import itertools
from decimal import Decimal
from typing import Any

import pytest
from retcom_market.validation.models import Preferences
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from retcom.advisor_chat import memory
from retcom.advisor_chat import orchestrator as orch
from retcom.advisor_chat.models import Analysis, Feedback, Message
from retcom.advisor_chat.tools import base, execute
from retcom.auth.models import AuditLog
from retcom.config import get_settings
from retcom.db import get_engine
from retcom.llm.fake import FakeProvider, FakeTurn
from tests.advisor_chat import seed
from tests.advisor_chat.test_tools import StubKnowledge
from tests.v1.conftest import FakeRedis

NOW = seed.NOW


def _turn(
    db: Session,
    uid: int,
    text: str,
    conv_id: str | None,
    provider: FakeProvider,
    extras: dict[str, Any] | None = None,
) -> tuple[str, Message, Analysis | None, list[Any]]:
    """What the API does for one message (M9 wraps exactly this)."""
    conv = memory.start(db, uid, conv_id, text, NOW)
    hist = memory.history(db, conv)
    user_msg = memory.add_user_message(db, conv, text, NOW)
    ctx = base.ToolContext(
        db=db,
        user_id=uid,
        role="user",
        now=NOW,
        redis=FakeRedis(),
        knowledge=StubKnowledge(),
        extras=extras or {},
    )
    req = orch.TurnRequest(text, conv.id, "req-1", hist, list(conv.active_symbols))
    state = orch.TurnState()

    def on_pref(t: str) -> str:
        upd = memory.parse_preferences(t)
        if not upd.empty():
            memory.apply_preferences(db, uid, upd, user_msg.id, NOW)
        return memory.preference_reply(upd)

    async def go() -> list[Any]:
        return [
            e
            async for e in orch.safe_turn(
                req, ctx, get_settings(), lambda: provider, state, on_pref
            )
        ]

    events = asyncio.run(go())
    msg, analysis = memory.save_turn(db, conv, req, state, NOW)
    db.commit()
    return conv.id, msg, analysis, events


def test_turn_is_saved_with_analysis_and_context(db: Session) -> None:
    seed.market()
    alice = seed.user("alice@example.com")
    fake = FakeProvider(
        [
            FakeTurn("TESTCO looks mixed [E1]. This is research, not advice."),
            FakeTurn("The stop is not in the data [E1]."),
        ]
    )
    cid, msg, analysis, _ = _turn(db, alice, "Analyze TESTCO", None, fake)
    assert analysis is not None and analysis.verdict and analysis.intent == "stock_analysis"
    assert {s["tool"] for s in analysis.steps} >= {"get_technicals", "get_news", "get_quote"}
    assert all(s["status"] != "running" for s in analysis.steps)
    assert analysis.evidence and analysis.evidence[0]["id"] == "E1"
    assert msg.content.startswith("TESTCO looks mixed") and msg.analysis_id == analysis.id
    assert msg.cost_usd > 0 and msg.input_tokens > 0
    conv = memory.get_conversation(db, alice, cid)
    assert conv.active_symbols == ["TESTCO"] and conv.message_count == 2
    assert conv.title == "Analyze TESTCO"
    # follow-up: context symbols and history reach the model; prices are fetched again
    _, _, a2, _ = _turn(db, alice, "and what about the stop?", cid, fake)
    assert a2 is not None and [s["tool"] for s in a2.steps] == ["get_quote"]
    first = fake.requests[-1].messages[0]["content"][0]["text"]
    assert first == "Analyze TESTCO"


def test_other_users_get_not_found(db: Session) -> None:
    seed.market()
    alice, bob = seed.user("alice@example.com"), seed.user("bob@example.com")
    cid, msg, analysis, _ = _turn(
        db, alice, "Analyze TESTCO", None, FakeProvider([FakeTurn("Mixed [E1].")])
    )
    assert analysis is not None
    for call in (
        lambda: memory.get_conversation(db, bob, cid),
        lambda: memory.get_analysis(db, bob, analysis.id),
        lambda: memory.delete_conversation(db, bob, cid),
        lambda: memory.add_feedback(db, bob, msg.id, 1, None, None, NOW),
        lambda: memory.start(db, bob, cid, "hi", NOW),
    ):
        with pytest.raises(memory.NotFound):
            call()
    assert memory.list_conversations(db, bob, 10, None) == []


def test_history_shape(db: Session) -> None:
    alice = seed.user("alice@example.com")
    conv = memory.start(db, alice, None, "q0", NOW)
    for i in range(8):
        memory.add_user_message(db, conv, f"q{i}", NOW)
        db.add(
            Message(
                conversation_id=conv.id,
                user_id=alice,
                role="assistant",
                content="a" * 5000 if i == 7 else f"a{i}",
                created_at=NOW,
                status="error" if i == 6 else "ok",
                input_tokens=0,
                output_tokens=0,
                cache_read_tokens=0,
                cost_usd=Decimal(0),
            )
        )
    memory.add_user_message(db, conv, "unanswered", NOW)
    db.flush()
    h = memory.history(db, conv)
    roles = [m["role"] for m in h]
    assert roles[0] == "user" and roles[-1] == "assistant"
    assert all(a != b for a, b in itertools.pairwise(roles))  # strict alternation
    assert "a6" not in str(h)  # failed answers are not context
    assert len(h[-1]["content"][0]["text"]) == memory.ASSISTANT_CHARS


def test_delete_cascades_and_is_audited(db: Session) -> None:
    seed.market()
    alice = seed.user("alice@example.com")
    cid, msg, _, _ = _turn(
        db, alice, "Analyze TESTCO", None, FakeProvider([FakeTurn("Mixed [E1].")])
    )
    memory.add_feedback(db, alice, msg.id, -1, "wrong_data", None, NOW)
    memory.delete_conversation(db, alice, cid)
    db.commit()
    for model in (Message, Analysis, Feedback):
        assert db.scalar(select(func.count()).select_from(model)) == 0
    acts = db.scalars(select(AuditLog.action).where(AuditLog.user_id == alice)).all()
    assert "advisor_conversation_deleted" in acts


def test_feedback_upsert_and_rules(db: Session) -> None:
    seed.market()
    alice = seed.user("alice@example.com")
    _cid, msg, _, _ = _turn(
        db, alice, "Analyze TESTCO", None, FakeProvider([FakeTurn("Mixed [E1].")])
    )
    memory.add_feedback(db, alice, msg.id, 1, None, None, NOW)
    f = memory.add_feedback(db, alice, msg.id, -1, "not_helpful", "too long", NOW)
    assert f.rating == -1 and db.scalar(select(func.count()).select_from(Feedback)) == 1
    user_msg = db.scalars(select(Message).where(Message.role == "user")).first()
    assert user_msg is not None
    with pytest.raises(memory.NotFound):
        memory.add_feedback(db, alice, user_msg.id, 1, None, None, NOW)


# ── preferences ─────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "I am a conservative long-term investor, no F&O, max 10% per stock",
            memory.PrefUpdate("low", ("long_term",), False, Decimal(10)),
        ),
        ("I'm aggressive and I trade options", memory.PrefUpdate("high", (), True, None)),
        ("I am a swing trader", memory.PrefUpdate(None, ("swing",), None, None)),
        ("remember that I like tea", memory.PrefUpdate()),
        ("max 0% per position", memory.PrefUpdate()),
    ],
)
def test_parse_preferences(text: str, expected: memory.PrefUpdate) -> None:
    assert memory.parse_preferences(text) == expected


def test_preferences_are_stated_only_and_used(db: Session) -> None:
    seed.market("BIGCO", token="9002", volume=20_000_000)
    alice = seed.user("alice@example.com")
    _cid, msg, analysis, _events = _turn(
        db, alice, "I am a long-term investor, no F&O", None, FakeProvider([])
    )
    assert analysis is None and "Saved: horizon long term; F&O no" in msg.content
    p = memory.get_preferences(db, alice)
    assert p is not None and p.horizons == ["long_term"] and p.fno_allowed is False
    assert p.risk_tolerance is None  # nothing inferred
    log = db.scalars(select(AuditLog).where(AuditLog.action == "advisor_preferences_set")).one()
    assert "long" not in str(log.data)  # field names only, not values
    prefs = memory.validation_prefs(p)
    assert prefs == Preferences(horizons=("long_term",), fno_allowed=False)
    # the validator sees them: a swing plan is only conditional for a long-term investor
    ctx = base.ToolContext(
        db=db, user_id=alice, role="user", now=NOW, redis=FakeRedis(), extras={"preferences": prefs}
    )
    r = asyncio.run(execute("plan_entry", {"symbol": "BIGCO", "horizon": "swing"}, ctx))
    assert "pref_horizon" in r.data["validation"]["failed_checks"]
    assert memory.delete_preferences(db, alice) and memory.get_preferences(db, alice) is None


# ── limits ──────────────────────────────────────────────────────────────────────────────────────
def test_limits(db: Session) -> None:
    alice = seed.user("alice@example.com")
    conv = memory.start(db, alice, None, "x", NOW)
    db.add(
        Message(
            conversation_id=conv.id,
            user_id=alice,
            role="assistant",
            content="a",
            created_at=NOW,
            status="ok",
            input_tokens=1,
            output_tokens=1,
            cache_read_tokens=0,
            cost_usd=Decimal("2.5"),
        )
    )
    db.flush()
    s = get_settings()
    q = memory.quota(db, s, alice, NOW)
    assert q.used_today == 1 and q.month_cost_usd == Decimal("2.5")
    redis = FakeRedis()
    tight = s.model_copy(update={"advisor_daily_limit": 1})
    with pytest.raises(memory.LimitReached, match="Daily limit"):
        asyncio.run(memory.check_limits(db, redis, tight, alice, NOW))
    broke = s.model_copy(update={"advisor_monthly_usd_cap": Decimal(2)})
    with pytest.raises(memory.LimitReached, match="monthly"):
        asyncio.run(memory.check_limits(db, FakeRedis(), broke, alice, NOW))
    fast = s.model_copy(update={"advisor_per_minute": 1, "advisor_daily_limit": 50})
    minute = FakeRedis()
    asyncio.run(memory.check_limits(db, minute, fast, alice, NOW))
    with pytest.raises(memory.LimitReached, match="this minute"):
        asyncio.run(memory.check_limits(db, minute, fast, alice, NOW))


@pytest.fixture
def db() -> Any:
    with Session(get_engine()) as s:
        yield s


def test_a_stopped_turn_is_saved_as_stopped(db: Session) -> None:
    conv = memory.start(db, seed.user("alice@example.com"), None, "x", NOW)
    state = orch.TurnState()
    state.error_code = "cancelled"
    msg, _ = memory.save_turn(db, conv, orch.TurnRequest("x", conv.id, "r", [], []), state, NOW)
    assert (msg.status, msg.content) == ("error", memory.STOPPED)
