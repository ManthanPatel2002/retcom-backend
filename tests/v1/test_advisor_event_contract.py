"""advisor-event.v1 golden fixture (docs/CONTRACTS.md): produced from a REAL chat stream (seeded
market data, the real tools, validator and orchestrator; only the model is scripted and the clock
fixed), normalised, and mirrored byte-for-byte in the frontend.

Regenerate after an additive change: ``UPDATE_CONTRACTS=1 pytest tests/v1/test_advisor_event_contract.py``
then copy the file to the frontend path below."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from retcom.advisor_chat import events as ev
from retcom.advisor_chat import router as chat_router
from retcom.llm.fake import FakeProvider, FakeTurn
from tests.advisor_chat import seed
from tests.advisor_chat.test_tools import StubKnowledge

from .conftest import login, make_user
from .test_advisor_chat_api import events

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "contracts" / "advisor_event.v1.json"
FRONTEND_COPY = (
    ROOT.parent
    / "frontend"
    / "src"
    / "features"
    / "advisorChat"
    / "__tests__"
    / "fixtures"
    / "advisor_event.v1.json"
)
IDS = {"request_id", "conversation_id", "message_id", "analysis_id"}


def _norm(x: Any) -> Any:
    if isinstance(x, dict):
        out = {}
        for k, v in x.items():
            if k in IDS and v is not None:
                out[k] = f"<{k}>"
            elif k == "duration_ms" and v is not None:
                out[k] = 0
            elif k == "usage":
                out[k] = {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cost_usd": "0.000000",
                }
            else:
                out[k] = _norm(v)
        return out
    if isinstance(x, list):
        return [_norm(v) for v in x]
    return x


def _fixture(evs: list[dict[str, Any]]) -> dict[str, Any]:
    """One example per event type; statuses sorted by step (completion order varies)."""
    first = {}
    for e in evs:
        first.setdefault(e["type"], e)
    fin = sorted(
        (
            e
            for e in evs
            if e["type"] in ("agent_status", "tool_status") and e["status"] != "running"
        ),
        key=lambda e: int(e["step_id"][1:]),
    )
    err = ev.ErrorEv(code="internal_error", message="Something went wrong. Please try again.")
    return _norm(
        {
            "schema_version": "advisor-event.v1",
            "sequence": [
                e["type"] for e in evs if e["type"] not in ("agent_status", "tool_status", "delta")
            ],
            "events": {**first, "error": err.model_dump(mode="json")},
            "statuses": fin,
        }
    )


@pytest.fixture
def stream(api: TestClient, app: Any) -> list[dict[str, Any]]:
    seed.market("BIGCO", token="9002", volume=20_000_000)
    uid = make_user()
    seed.account(uid, "main")
    p = FakeProvider(
        [
            FakeTurn(
                "The entry plan for BIGCO is conditional [E1]. Research only, "
                "not personalised investment advice."
            )
        ]
    )
    app.dependency_overrides[chat_router.provider_factory] = lambda: lambda: p
    app.dependency_overrides[chat_router.knowledge] = lambda: StubKnowledge()
    app.dependency_overrides[chat_router.clock] = lambda: seed.NOW
    try:
        h = login(api)
        r = api.post(
            "/api/v1/advisor/chat", json={"message": "BIGCO entry and stop loss"}, headers=h
        )
        assert r.status_code == 200, r.text
        return events(r.text)
    finally:
        for dep in (chat_router.provider_factory, chat_router.knowledge, chat_router.clock):
            app.dependency_overrides.pop(dep, None)


def test_every_event_parses_with_the_producer_model(stream: list[dict[str, Any]]) -> None:
    from pydantic import TypeAdapter

    ta: TypeAdapter[Any] = TypeAdapter(ev.Event)
    for e in stream:
        ta.validate_python(e)
    kinds = {e["type"] for e in stream}
    assert {
        "meta",
        "plan",
        "agent_status",
        "tool_status",
        "delta",
        "validation",
        "cards",
        "citations",
        "done",
    } <= kinds
    cards = next(e for e in stream if e["type"] == "cards")["cards"]
    assert any(c["kind"] == "trade_plan" for c in cards)


def test_golden_fixture(stream: list[dict[str, Any]]) -> None:
    norm = _fixture(stream)
    if os.environ.get("UPDATE_CONTRACTS") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(norm, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
    assert json.loads(GOLDEN.read_text()) == norm, "contract drift: see docs/CONTRACTS.md"


def test_golden_fixture_is_mirrored_in_the_frontend() -> None:
    if not (ROOT.parent / "frontend" / "src").is_dir():
        pytest.skip("frontend repo is not checked out next to backend (workspace-only check)")
    assert FRONTEND_COPY.read_text() == GOLDEN.read_text(), "copy tests/contracts to frontend"
