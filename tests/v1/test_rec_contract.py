"""Cross-repo contract test: stock-market pipeline -> Postgres -> backend API -> rec-card.v1.

A recommendation is written by the real ``retcom_market.advisor.store.submit`` (the consensus
path, an approved strategy version), read back through ``GET /api/v1/advisor/recommendations``,
validated against ``RecCardV1`` (extra keys fail) and compared with the golden fixture
``tests/contracts/rec_card.v1.json``. The frontend keeps a byte-identical copy of that fixture
and parses it with its zod schema. Regenerate both after a deliberate contract change with
``UPDATE_CONTRACTS=1`` (then copy the file to the frontend).
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from retcom_market.advisor import notify, store
from retcom_market.advisor.models import RecommendationIn
from retcom_market.advisor.risk import load_risk_config
from retcom_market.advisor.rules import default_rules
from sqlalchemy.orm import Session

from retcom.advisor_api.contracts import RecCardV1
from retcom.db import get_engine

from .conftest import login, make_user
from .test_advisor_api import add_rec

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "contracts" / "rec_card.v1.json"
FRONTEND_COPY = (
    ROOT.parent / "frontend" / "src" / "lib" / "__tests__" / "fixtures" / "rec_card.v1.json"
)
FIXED_NOW = "2026-12-07T14:00:00+00:00"


@pytest.fixture(autouse=True)
def no_redis(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Never publish to a real Redis bus from tests."""
    sent: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(notify, "publish", lambda ch, p: sent.append((ch, p)) or True)
    return sent


def _submit_through_pipeline(now: datetime) -> str:
    with Session(get_engine()) as s:
        rid = store.new_run(s, "eod", now)
        snap_id = store.save_snapshot(
            s,
            kind="regime",
            source="test",
            as_of=now,
            run_id=rid,
            payload={"trend": "up", "vix": "13", "allowed_styles": {"long_breakout": "full"}},
        )
        store.save_snapshot(
            s,
            kind="news_check",
            source="test",
            as_of=now,
            run_id=rid,
            payload={"event_mode": "normal"},
        )
        s.add(
            adb.StrategyVersion(
                strategy_id="swing_s2_breakout", version=1, status="approved", params={}, metrics={}
            )
        )
        s.flush()
        rec = RecommendationIn.model_validate(
            {
                "run_id": rid,
                "candidate": {
                    "strategy_id": "swing_s2_breakout",
                    "timeframe": "swing",
                    "instrument": {
                        "exchange": "NSE",
                        "symbol": "TATAMOTORS",
                        "segment": "delivery",
                        "sector": "auto",
                    },
                    "side": "buy",
                    "entry_type": "stop",
                    "entry": "480",
                    "stop_loss": "461.10",
                    "targets": [{"price": "518", "pct_qty": 50}, {"price": "537", "pct_qty": 50}],
                    "valid_until": (now + timedelta(days=3)).isoformat(),
                    "atr": "12",
                    "holding_days_max": 20,
                    "snapshot_ids": [snap_id],
                    "as_of": now.isoformat(),
                    "impact_cost_pct": "0.01",
                },
                "reasons": {"technical": ["52-week-high breakout on 2x volume"]},
                "knowledge_used": [
                    "knowledge/20-recommendation-playbooks/swing-positional-playbook.md#3"
                ],
                "invalidation": {"text": "Daily close back below 461", "rule": "CLOSE_BELOW(461)"},
                "votes": [{"agent": "technical-trader", "bias": "bull", "strength": "0.9"}],
                "regime": {"trend": "up"},
                "news_check": "no high-impact events in window",
            }
        )
        owner = store.Owner(
            "technical-trader", "swing", "equity", Decimal(100000), True, "dec-0001"
        )
        out = store.submit(
            s, rec, load_risk_config(), default_rules(), now, owner, source="agents.consensus"
        )
        assert out["accepted"] and out["book"] == "leader", out
        s.commit()
        return str(out["id"])


def _normalized(card: dict[str, Any]) -> dict[str, Any]:
    """Replace per-run values (ids, times, versions) with fixed ones so the fixture is stable."""
    c = json.loads(json.dumps(card))
    c.update(id="rec-0001", run_id="run-0001", created_at=FIXED_NOW, decision_id="dec-0001")
    c["valid_until"] = "2026-12-10T14:00:00+00:00"
    # sizing and costs follow risk.toml and the dated charge rules; the contract is the shape
    c.update(
        quantity=121,
        lots=121,
        risk_inr="2484.54",
        risk_pct="0.49690800",
        reward_risk="2.51",
        costs_est_inr="197.64",
        confidence="58",
        confidence_band="medium",
    )
    c["regime_snapshot"].update(snapshot_id="regime-0001", as_of=FIXED_NOW, age_s=0)
    c["provenance"].update(
        correlation_id="run-0001",
        data_as_of=FIXED_NOW,
        sim_version="<sim_version>",
        rules_version="sha256:<rules>",
    )
    return c


def test_pipeline_card_matches_the_contract(api: TestClient) -> None:
    make_user()
    login(api)
    now = datetime.now(UTC).replace(microsecond=0)
    rid = _submit_through_pipeline(now)
    items = api.get("/api/v1/advisor/recommendations").json()["items"]
    (card,) = [x for x in items if x["id"] == rid]
    RecCardV1.model_validate(card)  # strict: unknown or missing keys fail
    assert card["book"] == "leader" and card["validation"] == "validated"
    assert card["lifecycle"] == {"status": "approved", "validation": "validated"}
    assert card["instrument_id"] == "NSE:delivery:TATAMOTORS"
    assert card["provenance"]["source"] == "agents.consensus"
    assert card["provenance"]["pipeline"] == "leader"
    assert card["provenance"]["correlation_id"] == card["run_id"]
    assert card["record_schema_version"] == "rec.v1"
    assert "NOT a probability" in card["confidence_note"]
    norm = _normalized(card)
    if os.environ.get("UPDATE_CONTRACTS") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(norm, indent=2, sort_keys=True) + "\n")
    assert json.loads(GOLDEN.read_text()) == norm, "contract drift: see docs/CONTRACTS.md"


def test_pre_m1_record_still_matches_the_contract(api: TestClient) -> None:
    """Records written before provenance existed: explicit nulls, labelled unvalidated."""
    make_user()
    login(api)
    with Session(get_engine()) as s:
        add_rec(s)
        s.commit()
    (card,) = api.get("/api/v1/advisor/recommendations").json()["items"]
    RecCardV1.model_validate(card)
    assert card["validation"] == "unvalidated" and card["instrument_id"] is None
    assert set(card["provenance"].values()) == {None}


def test_golden_fixture_is_mirrored_in_the_frontend() -> None:
    if not FRONTEND_COPY.parent.parent.parent.is_dir():
        pytest.skip("frontend repo is not checked out next to backend (workspace-only check)")
    assert FRONTEND_COPY.read_text() == GOLDEN.read_text(), "copy tests/contracts to frontend"
