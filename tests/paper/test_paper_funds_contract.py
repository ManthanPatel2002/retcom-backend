"""paper-funds.v1 (retcom/paper/contracts.py): the funds view the API serves and the WebSocket
pushes. The golden fixture comes from a real PaperCore scenario; regenerate it with
``UPDATE_CONTRACTS=1`` (then copy the file to the frontend)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError
from retcom_market.sim.rules import load_rules

from retcom.paper import contracts as FC
from retcom.paper.core import PaperCore, funds

from .test_paper_core import at, cmd, loader, place, q

GOLDEN = Path(__file__).parent.parent / "contracts" / "paper_funds.v1.json"
FRONTEND_COPY = (
    Path(__file__).resolve().parents[3]
    / "frontend"
    / "src"
    / "lib"
    / "__tests__"
    / "fixtures"
    / "paper_funds.v1.json"
)


@pytest.fixture
def core() -> PaperCore:
    c = PaperCore(load_rules(), loader)
    for a in ("u1-main", "u2-main"):
        c.apply(cmd({"op": "open_account", "account_id": a, "capital": "500000"}), at(9, 0))
    c.on_quote(q("2885", "1000", at(10, 0)), at(10, 0))
    return c


def scenario(c: PaperCore) -> list[dict[str, str]]:
    c.on_time(at(9, 0))
    c.apply(cmd({"op": "limits", "account_id": "u1-main", "daily_loss_limit": "500"}), at(10, 0))
    assert place(c, qty=100)["status"] == "FILLED"
    c.on_quote(q("2885", "990", at(10, 5)), at(10, 5))
    c.on_time(at(10, 5))
    live = FC.to_wire(funds(c, "u1-main"))
    fresh = FC.to_wire(funds(c, "u2-main"))
    stale = FC.to_wire({"currency": "INR", "cash": "500000.00", "stale": "1"})
    return [live, fresh, stale]


def test_real_views_match_the_golden_fixture(core: PaperCore) -> None:
    views = scenario(core)
    assert views[0]["daily_loss_breached"] == "1" and views[2] == {
        "schema_version": "paper-funds.v1",
        "currency": "INR",
        "cash": "500000.00",
        "stale": "1",
    }
    text = json.dumps(views, indent=1, sort_keys=True) + "\n"
    if os.environ.get("UPDATE_CONTRACTS") == "1":
        GOLDEN.write_text(text)
    assert GOLDEN.read_text() == text, "run with UPDATE_CONTRACTS=1 and review the diff"


def test_the_engine_view_already_is_the_contract(core: PaperCore) -> None:
    raw = funds(core, "u1-main")
    assert FC.to_wire(raw) == raw  # nothing added or dropped on the way out


def test_a_view_from_before_the_contract_still_reads_as_live(core: PaperCore) -> None:
    old = {k: v for k, v in funds(core, "u1-main").items() if k not in ("schema_version", "stale")}
    assert FC.to_wire(old)["stale"] == "0"


@pytest.mark.parametrize(
    "bad",
    [
        {"currency": "INR", "cash": "1", "stale": "1", "equity": "5"},  # stale with live fields
        {"currency": "INR", "cash": "1", "stale": "0"},  # live missing fields
        {"currency": "inr", "cash": "1", "stale": "1"},
        {"currency": "INR", "cash": "1.2.3", "stale": "1"},
        {"currency": "INR", "cash": "1", "stale": "1", "token": "x"},  # unknown field
        {"currency": "INR", "cash": "1", "stale": "1", "schema_version": "paper-funds.v9"},
    ],
)
def test_broken_views_are_refused(bad: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        FC.to_wire(bad)


def test_golden_fixture_is_mirrored_in_the_frontend() -> None:
    if not FRONTEND_COPY.parent.parent.parent.is_dir():
        pytest.skip("frontend repo is not checked out next to backend (workspace-only check)")
    assert FRONTEND_COPY.read_text() == GOLDEN.read_text(), "copy tests/contracts to frontend"
