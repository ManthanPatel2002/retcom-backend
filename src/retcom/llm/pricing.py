"""USD cost of LLM usage from token counts (Decimal, rounded half-up to 6 dp).

Prices come from settings: [Changes often]. Check Anthropic's pricing page before changing them."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from retcom.llm.types import Usage

_M = Decimal(1_000_000)
_Q = Decimal("0.000001")


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: Decimal
    output: Decimal
    cache_read: Decimal
    cache_write: Decimal

    def __post_init__(self) -> None:
        for v in (self.input, self.output, self.cache_read, self.cache_write):
            if v < 0:
                raise ValueError("prices cannot be negative")


def cost_usd(price: Price, usage: Usage) -> Decimal:
    """Cost of one usage record. ``input_tokens`` excludes cached tokens (API convention)."""
    counts = (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    )
    if any(c < 0 for c in counts):
        raise ValueError("token counts cannot be negative")
    total = (
        Decimal(usage.input_tokens) * price.input
        + Decimal(usage.output_tokens) * price.output
        + Decimal(usage.cache_read_tokens) * price.cache_read
        + Decimal(usage.cache_write_tokens) * price.cache_write
    ) / _M
    return total.quantize(_Q, rounding=ROUND_HALF_UP)
