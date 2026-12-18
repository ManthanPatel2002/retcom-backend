"""Paper funds contract ``paper-funds.v1`` (Milestone E, docs/CONTRACTS.md §8).

One authority for the funds view the backend serves (``GET /accounts/{id}/funds``) and pushes
on the WebSocket ``funds`` channel. Every value is a string (exact decimals, flags "0"/"1").
Two shapes:

- live (``stale`` "0"): the paper engine's view, every field present;
- stale (``stale`` "1"): the engine has not published a view; only the ledger cash is known,
  the other fields are absent (not zero).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

FUNDS_VERSION: Literal["paper-funds.v1"] = "paper-funds.v1"
DecStr = Annotated[str, Field(pattern=r"^-?\d+(\.\d+)?$", max_length=32)]
Flag = Literal["0", "1"]
LIVE_FIELDS = (
    "margin_used",
    "available",
    "equity",
    "day_pnl",
    "kill_switch",
    "daily_loss_breached",
)
_CCY = re.compile(r"^[A-Z]{3}$")


class PaperFundsV1(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["paper-funds.v1"] = FUNDS_VERSION
    currency: Annotated[str, Field(pattern=_CCY.pattern)]
    cash: DecStr
    stale: Flag
    margin_used: DecStr | None = None
    available: DecStr | None = None
    equity: DecStr | None = None
    day_pnl: DecStr | None = None
    kill_switch: Flag | None = None
    daily_loss_breached: Flag | None = None

    @model_validator(mode="after")
    def _shape(self) -> PaperFundsV1:
        have = [f for f in LIVE_FIELDS if getattr(self, f) is not None]
        if self.stale == "0" and len(have) != len(LIVE_FIELDS):
            raise ValueError("a live funds view needs every field")
        if self.stale == "1" and have:
            raise ValueError("a stale funds view carries only the ledger cash")
        return self


_MONEY_FIELDS = ("cash", "margin_used", "available", "equity", "day_pnl")


def plain(v: Decimal | str) -> str:
    """Exact decimal as plain digits: ``Decimal("0E-12")`` -> ``"0.000000000000"`` (B-05: the
    engine's ``str()`` can produce exponent notation, which the contract and the UI reject)."""
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v).strip())
    except InvalidOperation:
        return str(v)
    if not d.is_finite():
        return str(v)
    return format(d, "f")


def to_wire(view: Mapping[str, str]) -> dict[str, str]:
    """Validate and serialise; a view written before the contract (no ``schema_version`` /
    ``stale``, e.g. still in Redis from an older engine) is read as a live view. Money values in
    exponent notation are rewritten as plain digits (same value) before validation."""
    data = dict(view)
    for f in _MONEY_FIELDS:
        if data.get(f) is not None:
            data[f] = plain(data[f])
    data.setdefault("schema_version", FUNDS_VERSION)
    data.setdefault("stale", "0")
    m = PaperFundsV1.model_validate(data)
    return {k: v for k, v in m.model_dump().items() if v is not None}
