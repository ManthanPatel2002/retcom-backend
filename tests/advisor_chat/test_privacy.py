"""What the AI provider may see: no balances, account names, sizes from the user's capital or
preferences; the app's cards keep the full amounts."""

from __future__ import annotations

import json
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from retcom_market.validation.models import Preferences
from sqlalchemy.orm import Session

from retcom.advisor_chat import privacy
from retcom.db import get_engine
from retcom.llm.fake import FakeProvider, FakeTurn
from retcom.paper import models as pm
from tests.advisor_chat import seed
from tests.advisor_chat.test_orchestrator import ctx, done, turn
from tests.v1.conftest import make_user

NAME, CAPITAL = "Zebra Secret Book", Decimal("731245.50")


@pytest.fixture
def db() -> Iterator[Session]:
    with Session(get_engine()) as s:
        yield s


@pytest.fixture
def owner(db: Session) -> int:
    uid = make_user()
    db.add(
        pm.Account(
            id="acc-privacy",
            kind="manual",
            name=NAME,
            owner_user_id=uid,
            capital=CAPITAL,
            created_at=seed.NOW,
        )
    )
    db.commit()
    return uid


def sent(fake: FakeProvider) -> str:
    return "".join(r.system + json.dumps(r.messages, ensure_ascii=False) for r in fake.requests)


def test_portfolio_question_sends_no_amounts_or_names(db: Session, owner: int) -> None:
    fake = FakeProvider([FakeTurn("You hold nothing yet. Research only.")])
    c = ctx(db)
    c.user_id = owner
    events, state = turn("Review my paper portfolio", c, fake)
    assert not done(events).degraded
    body = sent(fake)
    for secret in (NAME, "731245", "7,31,245", "@example.com", "capital_inr", "cash_inr"):
        assert secret not in body, secret
    cards = json.dumps([x.model_dump(mode="json") for x in state.cards])
    assert "731245.50" in cards and NAME in cards  # the user still sees them


def test_entry_plan_size_stays_in_the_app(db: Session, owner: int) -> None:
    seed.market()
    fake = FakeProvider([FakeTurn("See the plan card. Research only.")] * 2)
    c = ctx(db, extras={"preferences": Preferences(risk_tolerance="low")})
    c.user_id = owner
    turn("TESTCO entry and stop loss for swing", c, fake)
    body = sent(fake)
    assert "plan_entry" in body and NAME not in body
    for key in ("capital_source", "position_value_inr", "risk_tolerance", "user_preferences"):
        assert key not in body, key


def test_position_size_keeps_only_what_the_user_typed() -> None:
    d: dict[str, Any] = {
        "quantity": 10,
        "risk_inr": "50.00",
        "capital_inr": "5000.00",
        "risk_pct": "1",
    }
    typed = privacy.for_model("calc_position_size", {**d, "capital_source": "user input"})
    assert typed["quantity"] == 10
    own = privacy.for_model("calc_position_size", {**d, "capital_source": f"paper account {NAME}"})
    assert "5000" not in json.dumps(own) and "quantity" not in own and NAME not in json.dumps(own)
    assert own["risk_pct"] == "1"


def test_option_budget_from_the_account_is_withheld() -> None:
    d = {
        "budget_inr": "7312.46",
        "budget_source": f"risk % of paper account {NAME}",
        "reasons": ["long_call: max loss 9000 per lot is above the budget 7312.46."],
        "structures": [{"kind": "x", "lots": 2, "total_max_loss_inr": "7000", "breakeven": "1"}],
    }
    out = json.dumps(privacy.for_model("plan_options", d))
    assert "7312" not in out and NAME not in out and "7000" not in out and "breakeven" in out


def test_market_data_passes_unchanged() -> None:
    d = {"price": "3120.50"}
    assert privacy.for_model("get_quote", d) == d
