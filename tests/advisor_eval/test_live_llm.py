"""Opt-in live-model evaluation (uses real OpenRouter requests): the configured model answers five
seeded questions end to end. Skipped unless ``ADVISOR_LIVE_EVAL=1`` and ``OPENROUTER_LIVE_KEY`` are
set (the suite clears OPENROUTER_API_KEY); the run stops once its cost passes
``ADVISOR_LIVE_EVAL_USD`` (default 3; free models cost 0). Run only with the owner's OK:

    ADVISOR_LIVE_EVAL=1 EVAL_REPORT=live.json pytest -m llm_eval tests/advisor_eval/test_live_llm.py

Measured per answer: citations that resolve, sentences the guard held, numbers the grounding
filter removed, fallback to the plain summary, cost and latency. No pass threshold is claimed
from five questions; the test fails only on a broken contract (unresolved citation, an error)."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from retcom_market.llm.config import default_cfg
from retcom_market.llm.openrouter import OpenRouter
from retcom_market.llm.router import ModelRouter
from sqlalchemy.orm import Session

from retcom.advisor_chat import events as ev
from retcom.db import get_engine
from retcom.llm.openrouter_provider import OpenRouterProvider
from retcom.llm.provider import LLMProvider
from tests.advisor_chat import seed
from tests.advisor_chat.test_orchestrator import ctx, done, turn

pytestmark = pytest.mark.llm_eval

QUESTIONS: tuple[tuple[str, Callable[[], None]], ...] = (
    ("Explain RSI in simple words", lambda: None),
    ("Analyze TESTCO for a swing trade", lambda: seed.market()),
    ("Compare TESTCO and BIGCO", lambda: seed.market("BIGCO", token="9002", volume=20_000_000)),
    ("Suggest a defined-risk NIFTY options strategy", lambda: None),
    ("BIGCO entry and stop loss for swing", lambda: None),
)


def _provider() -> LLMProvider:
    if os.environ.get("ADVISOR_LIVE_EVAL") != "1":
        pytest.skip("live model eval is opt-in (ADVISOR_LIVE_EVAL=1)")
    key = os.environ.get("OPENROUTER_LIVE_KEY", "").strip()
    if not key:
        pytest.skip("OPENROUTER_LIVE_KEY is not set")
    client = OpenRouter(default_cfg().openrouter, SecretStr(key))
    return OpenRouterProvider(ModelRouter(get_engine(), client))


@pytest.fixture
def db() -> Iterator[Session]:
    with Session(get_engine()) as s:
        yield s


def test_live_model_answers(db: Session) -> None:
    provider = _provider()
    cap = Decimal(os.environ.get("ADVISOR_LIVE_EVAL_USD", "3"))
    spent = Decimal(0)
    rows: list[dict[str, Any]] = []
    for text, setup in QUESTIONS:
        if spent >= cap:
            rows.append({"question": text, "skipped": "cost cap reached"})
            continue
        setup()
        t0 = time.monotonic()
        events, state = turn(text, ctx(db), provider)
        assert not isinstance(events[-1], ev.ErrorEv), text
        d = done(events)
        cites = {c.id for e in events if isinstance(e, ev.Citations) for c in e.items}
        used = set(re.findall(r"\[(E\d+)\]", d.final_text))
        assert used <= cites, text  # every citation in the answer resolves
        spent += state.cost_usd
        rows.append(
            {
                "question": text,
                "verdict": next(e.verdict for e in events if isinstance(e, ev.ValidationEv)),
                "citations_used": len(used),
                "unverified_numbers": d.final_text.count("[unverified]"),
                "rewrites": state.synth.rewrites,
                "degraded": d.degraded,
                "notices": d.notices,
                "seconds": round(time.monotonic() - t0, 1),
                "cost_usd": str(state.cost_usd),
                "answer": d.final_text,
            }
        )
    out = os.environ.get("EVAL_REPORT")
    if out:
        report = {"model": provider.model, "spent_usd": str(spent), "rows": rows}
        Path(out).write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
