"""Shared input types and the specialist → ToolResult conversion."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated

from pydantic import BeforeValidator, Field
from retcom_market.specialists.contract import SpecialistResult
from retcom_market.specialists.inputs import Request

from retcom.advisor_chat.tools import data
from retcom.advisor_chat.tools.base import ToolContext, ToolError, ToolResult


def _upper(v: object) -> object:
    return v.strip().upper() if isinstance(v, str) else v


Symbol = Annotated[
    str,
    BeforeValidator(_upper),
    Field(pattern=r"^[A-Z0-9&\-]{1,20}$", description="NSE symbol, e.g. RELIANCE, M&M, BAJAJ-AUTO"),
]


def inr(d: Decimal) -> str:
    """Rupees at the display boundary: 2 dp, half-up (values stay Decimal until here)."""
    return str(Decimal(d).quantize(Decimal("0.01"), ROUND_HALF_UP))


def known_symbol(ctx: ToolContext, symbol: str) -> str:
    """The symbol must be an active NSE security: no analysis of unknown names."""
    if data.security(ctx.db, symbol) is None and data.nse_token(ctx.db, symbol) is None:
        raise ToolError("not_found", f"{symbol} is not an active NSE symbol. Use resolve_symbol.")
    return symbol


def request(ctx: ToolContext, symbol: str, horizon: str) -> Request:
    return Request(
        instrument=symbol,
        horizon=horizon,  # type: ignore[arg-type]
        now=ctx.now,
        last_session=data.last_session(ctx.db, ctx.now),
    )


def from_specialist(tool: str, r: SpecialistResult) -> ToolResult:
    if r.status in ("failed", "timeout", "cancelled"):
        return ToolResult(
            tool=tool,
            ok=False,
            error_code="unavailable",
            message=f"{r.agent} could not run ({r.status}).",
        )
    return ToolResult(
        tool=tool,
        ok=True,
        data=r.model_dump(mode="json", exclude={"started_at", "finished_at", "schema_version"}),
        snapshot_id=r.evidence_refs[0] if r.evidence_refs else None,
        as_of=r.finished_at,
        sources=list(r.evidence_refs),
        stale=any(not f.ok for f in r.data_freshness.values()),
        missing=list(r.missing_data),
    )
