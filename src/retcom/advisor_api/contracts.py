"""API contract for recommendation cards (``rec-card.v1``; workspace docs/CONTRACTS.md).

This is the one definition of what ``advisor_api.service.card`` returns to the frontend. Tests
validate real card output against it (``extra="forbid"``: an unlisted key fails), and a golden
fixture generated from it is mirrored in the frontend (``src/lib/__tests__/fixtures/``).

Money, prices and percentages are decimal *strings* (never floats). Times are ISO-8601 with a
UTC offset. Nullable fields are spelled out: ``None`` means "not known for this record" (older
records have no provenance), never "zero".
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

DecStr = Annotated[str, StringConstraints(pattern=r"^-?\d+(\.\d+)?$")]
Validation = Literal["validated", "unvalidated"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TargetV1(_Strict):
    price: DecStr
    pct_qty: Annotated[int, Field(gt=0, le=100)]


class OptionTermsV1(_Strict):
    expiry: str | None
    strike: DecStr | None
    type: Literal["CE", "PE"] | None


class LifecycleV1(_Strict):
    status: str | None  # strategy version status when published; None on pre-M1 records
    validation: Validation  # only "validated" passed the promotion gates


class RiskV1(_Strict):
    verdict: Literal["approved", "reduced"] | None  # stored cards passed the veto
    reasons: list[str]


class ProvenanceV1(_Strict):
    pipeline: Literal["leader", "agent", "direct"] | None
    source: Literal["agents.consensus", "strategies.scan", "advisor.cli", "direct"] | None
    correlation_id: str | None  # the advisor run id
    decision_id: str | None
    data_as_of: AwareDatetime | None
    sim_version: str | None
    rules_version: str | None


class RegimeRefV1(_Strict):
    """The regime snapshot the record was judged on (Milestone C, P-7); None before C."""

    snapshot_id: str
    source: Literal["same_run", "other_run"]  # other_run: the run had none; checked and named
    as_of: AwareDatetime
    age_s: Annotated[int, Field(ge=0)]


class OpportunityRefV1(_Strict):
    """The scanner opportunity this rec came from (market-intelligence Phase 3); None if the rec
    was not produced from a tracked setup."""

    id: str
    state: str


class VoteV1(_Strict):
    """One trader agent's vote in the leader's consensus (``advisor.decisions.votes``)."""

    agent: str
    signed: DecStr  # -1..1: direction x conviction
    weight: DecStr
    source: str  # candidate | view | dropped


class CalibrationV1(_Strict):
    """Closed paper trades in this rec's confidence band (``advisor.calibration_reports``,
    scope "all"). A rate is shown only when the band has enough trades; it is a past paper
    result, never a probability of profit."""

    status: Literal["calibrated", "uncalibrated", "none"]
    band: Literal["low", "medium", "high"]
    n: Annotated[int, Field(ge=0)]
    win_rate: DecStr | None
    ci_low: DecStr | None
    ci_high: DecStr | None
    as_of: AwareDatetime | None
    note: str


class RecCardV1(_Strict):
    id: str
    run_id: str
    created_at: AwareDatetime
    valid_until: AwareDatetime
    live: bool
    status: str
    style: Literal["intraday", "swing", "long_term", "options"]
    timeframe: str
    strategy_id: str
    strategy_version: int
    validation: Validation
    agent: str | None
    horizon: str | None
    book: Literal["leader", "agent"]
    decision_id: str | None
    symbol: str
    exchange: str
    segment: str
    sector: str
    option: OptionTermsV1 | None
    side: Literal["BUY", "SELL"]
    entry_type: str
    entry: DecStr
    stop_loss: DecStr
    targets: list[TargetV1]
    quantity: int
    lots: int
    lot_size: int
    risk_inr: DecStr | None
    risk_pct: DecStr
    reward_risk: DecStr | None
    costs_est_inr: DecStr | None
    confidence: DecStr  # a ranking score, NOT a probability of profit
    confidence_band: Literal["low", "medium", "high"]
    confidence_note: str
    why: str
    phase: str
    currency: Literal["INR"]
    schema_version: Literal["rec-card.v1"]
    record_schema_version: str | None
    instrument_id: str | None
    lifecycle: LifecycleV1
    risk: RiskV1
    provenance: ProvenanceV1
    regime_snapshot: RegimeRefV1 | None
    # market-intelligence Phase 6 (additive): None/[] when not known for this record
    opportunity: OpportunityRefV1 | None = None
    votes: list[VoteV1] = Field(default_factory=list)
    calibration: CalibrationV1 | None = None
    evidence_note: str | None = None  # the exact insufficient-data text when not validated
