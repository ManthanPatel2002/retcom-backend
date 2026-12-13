"""Lookup and market-data tools: resolve_symbol, get_company_profile, get_quote, get_ohlcv,
get_regime."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from pydantic import Field
from retcom_market.specialists.inputs import IST

from retcom.advisor_api import service as adv
from retcom.advisor_chat.tools import data
from retcom.advisor_chat.tools.base import (
    Tool,
    ToolContext,
    ToolError,
    ToolInput,
    ToolResult,
    register,
)
from retcom.advisor_chat.tools.common import Symbol, known_symbol


class ResolveIn(ToolInput):
    query: Annotated[str, Field(min_length=1, max_length=60, description="Symbol or company name")]


async def resolve_symbol(a: ResolveIn, ctx: ToolContext) -> ToolResult:
    matches = data.resolve(ctx.db, a.query)
    if not matches:
        raise ToolError("not_found", "No active NSE security matches that name.")
    exact = [m for m in matches if m["symbol"] == a.query.strip().upper()]
    return ToolResult(
        tool="resolve_symbol",
        ok=True,
        as_of=ctx.now,
        sources=["hist.securities"],
        data={"matches": matches, "ambiguous": not exact and len(matches) > 1},
    )


class SymbolIn(ToolInput):
    symbol: Symbol


async def get_company_profile(a: SymbolIn, ctx: ToolContext) -> ToolResult:
    sec = data.security(ctx.db, known_symbol(ctx, a.symbol))
    fin = data.fundamentals(ctx.md_data_dir, a.symbol)
    sector = None
    if fin is not None and fin.rows:
        sector = fin.rows[-1].get("sector")
    return ToolResult(
        tool="get_company_profile",
        ok=True,
        as_of=ctx.now,
        sources=["hist.securities"] + ([fin.snapshot_id] if fin else []),
        data={
            "symbol": a.symbol,
            "name": sec.name if sec else None,
            "isin": sec.isin if sec else None,
            "kind": sec.kind if sec else None,
            "sector": sector,
            "first_daily_bar": sec.first_bar_1d.isoformat() if sec and sec.first_bar_1d else None,
        },
        missing=[] if sector else ["sector: not in the fundamentals file"],
    )


async def get_quote(a: SymbolIn, ctx: ToolContext) -> ToolResult:
    q = await data.quote(ctx.db, ctx.redis, known_symbol(ctx, a.symbol), ctx.now)
    if q is None:
        raise ToolError("no_data", f"No quote or daily bar stored for {a.symbol}.")
    return ToolResult(
        tool="get_quote",
        ok=True,
        data=q,
        snapshot_id=q["snapshot_id"],
        as_of=ctx.now,
        sources=[q["snapshot_id"]],
        stale=not q["live"],
        missing=[] if q["live"] else ["live quote: not available, last close shown"],
    )


class OhlcvIn(ToolInput):
    symbol: Symbol
    days: Annotated[int, Field(ge=5, le=400, description="Calendar days of daily bars")] = 120


async def get_ohlcv(a: OhlcvIn, ctx: ToolContext) -> ToolResult:
    ps = data.daily_bars(ctx.db, known_symbol(ctx, a.symbol), a.days, ctx.now)
    if ps is None:
        raise ToolError("no_data", f"No daily bars stored for {a.symbol}.")
    bs = ps.bars
    first, last = bs[0], bs[-1]
    chg = (last.close / first.close - 1) * 100
    tail = [
        {
            "date": b.ts.astimezone(IST).date().isoformat(),
            "open": str(b.open),
            "high": str(b.high),
            "low": str(b.low),
            "close": str(b.close),
            "volume": b.volume,
        }
        for b in bs[-5:]
    ]
    return ToolResult(
        tool="get_ohlcv",
        ok=True,
        snapshot_id=ps.snapshot_id,
        as_of=ctx.now,
        sources=[ps.snapshot_id, ps.source],
        data={
            "symbol": a.symbol,
            "bars": len(bs),
            "source": ps.source,
            "from": first.ts.astimezone(IST).date().isoformat(),
            "to": last.ts.astimezone(IST).date().isoformat(),
            "period_high": str(max(b.high for b in bs)),
            "period_low": str(min(b.low for b in bs)),
            "change_pct": str(chg.quantize(Decimal("0.01"))),
            "last_5": tail,
        },
    )


class EmptyIn(ToolInput):
    pass


async def get_regime(a: EmptyIn, ctx: ToolContext) -> ToolResult:
    r = adv.regime(ctx.db)
    if r is None:
        raise ToolError("no_data", "No market regime snapshot has been stored yet.")
    return ToolResult(
        tool="get_regime",
        ok=True,
        data=r,
        snapshot_id=f"regime:{r['run_id']}",
        as_of=ctx.now,
        sources=[f"regime:{r['run_id']}"],
    )


register(
    Tool(
        "resolve_symbol",
        "Find NSE symbols by symbol or company name. Use it first when the user names a company.",
        ResolveIn,
        resolve_symbol,
    )
)
register(
    Tool(
        "get_company_profile",
        "Name, ISIN, sector and history start of one NSE stock.",
        SymbolIn,
        get_company_profile,
    )
)
register(
    Tool(
        "get_quote",
        "Latest price of one NSE stock. 'live' tells whether it is a live quote "
        "or the last daily close.",
        SymbolIn,
        get_quote,
    )
)
register(
    Tool(
        "get_ohlcv",
        "Summary of recent daily bars (range, change, last 5 sessions).",
        OhlcvIn,
        get_ohlcv,
    )
)
register(
    Tool(
        "get_regime",
        "The latest stored market regime (trend, volatility, breadth, macro).",
        EmptyIn,
        get_regime,
    )
)
