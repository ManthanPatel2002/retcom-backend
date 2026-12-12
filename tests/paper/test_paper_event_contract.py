"""paper-event.v1 on the backend: the paper service publishes the stock-market contract's wire
form, drops (and logs) an event that breaks it instead of crashing, and the stock-market golden
fixture parses here (cross-repo parity)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from retcom_market.sim import events as paper_events
from retcom_market.sim.engine import Event

from retcom.paper.service import event_json

NOW = datetime(2026, 12, 11, 4, 0, tzinfo=UTC)
FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "stock-market"
    / "tests"
    / "contracts"
    / "paper_event.v1.json"
)


def test_published_form_is_the_contract_wire_form() -> None:
    ev = Event("gtt", NOW, "u1-main", {"id": "G1", "status": "TRIGGERED", "token": "2885"})
    wire = event_json(ev)
    assert wire == paper_events.to_wire(ev)
    body = json.loads(wire or "")
    assert body["schema_version"] == "paper-event.v1" and body["account_id"] == "u1-main"


def test_a_broken_event_is_logged_and_not_published() -> None:
    seen: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    log = logging.getLogger("retcom.paper.service")
    h = Grab(level=logging.WARNING)
    was_disabled = log.disabled  # app logging config may disable existing loggers
    log.disabled = False
    log.addHandler(h)
    try:
        assert event_json(Event("fill", NOW, "u1-main", {"id": "F1"})) is None
    finally:
        log.removeHandler(h)
        log.disabled = was_disabled
    assert len(seen) == 1 and "not published" in seen[0]
    assert "F1" not in seen[0]  # kind and error count only, never the payload


def test_the_stock_market_golden_fixture_parses_here() -> None:
    items = json.loads(FIXTURE.read_text(encoding="utf-8"))
    kinds = [paper_events.PaperEventV1.model_validate(x).kind for x in items]
    assert {"order", "fill", "ledger", "gtt", "alert"} <= set(kinds)
