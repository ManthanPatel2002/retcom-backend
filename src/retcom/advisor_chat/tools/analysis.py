"""Analysis tools backed by the deterministic specialists (``retcom_market.specialists``):
get_technicals, get_fundamentals, get_news, get_option_chain, get_fundtech."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field
from retcom_market.specialists import config as scfg
from retcom_market.specialists import fundamental, fundtech, news, options, technical
from retcom_market.specialists.contract import SpecialistResult
from retcom_market.specialists.loaders import option_chain

from retcom.advisor_chat.tools import data
from retcom.advisor_chat.tools.base import Tool, ToolContext, ToolInput, ToolResult, register
from retcom.advisor_chat.tools.common import Symbol, from_specialist, known_symbol, request

Horizon = Literal["intraday", "swing", "long_term"]
INDEX_NAME = "Nifty 50"  # relative-strength benchmark (hist index name)


class AnalysisIn(ToolInput):
    symbol: Symbol
    horizon: Horizon = "swing"


def technical_result(a: AnalysisIn, ctx: ToolContext) -> SpecialistResult:
    req = request(ctx, known_symbol(ctx, a.symbol), a.horizon)
    ps = data.daily_bars(ctx.db, a.symbol, 420, ctx.now)
    idx = data.index_bars(ctx.db, INDEX_NAME, 420, ctx.now)
    return technical.run(req, ps, scfg.get(), index=idx)


def fundamental_result(a: AnalysisIn, ctx: ToolContext) -> SpecialistResult:
    req = request(ctx, known_symbol(ctx, a.symbol), a.horizon)
    ps = data.daily_bars(ctx.db, a.symbol, 10, ctx.now)
    price = ps.bars[-1].close if ps else None
    return fundamental.run(
        req,
        data.fundamentals(ctx.md_data_dir, a.symbol),
        scfg.get(),
        price=price,
        price_ref=ps.snapshot_id if ps else None,
    )


async def get_technicals(a: AnalysisIn, ctx: ToolContext) -> ToolResult:
    return from_specialist("get_technicals", technical_result(a, ctx))


async def get_fundamentals(a: AnalysisIn, ctx: ToolContext) -> ToolResult:
    return from_specialist("get_fundamentals", fundamental_result(a, ctx))


async def get_fundtech(a: AnalysisIn, ctx: ToolContext) -> ToolResult:
    req = request(ctx, a.symbol, a.horizon)
    return from_specialist(
        "get_fundtech",
        fundtech.run(req, fundamental_result(a, ctx), technical_result(a, ctx), scfg.get()),
    )


class NewsIn(ToolInput):
    symbol: Symbol | None = None
    hours: Annotated[int, Field(ge=1, le=168)] = 72


async def get_news(a: NewsIn, ctx: ToolContext) -> ToolResult:
    sym = known_symbol(ctx, a.symbol) if a.symbol else None
    req = request(ctx, sym or "MARKET", "swing")
    ni = data.news(ctx.db, sym, ctx.now, a.hours)
    return from_specialist("get_news", news.run(req, ni, scfg.get()))


class ChainIn(ToolInput):
    underlying: Symbol


async def get_option_chain(a: ChainIn, ctx: ToolContext) -> ToolResult:
    req = request(ctx, a.underlying, "swing")
    ci = option_chain(ctx.db, a.underlying, ctx.now)
    return from_specialist("get_option_chain", options.run(req, ci, scfg.get()))


register(
    Tool(
        "get_technicals",
        "Technical specialist: indicators, trend, swing levels and stop "
        "candidates from daily bars. Levels are computed, never guessed.",
        AnalysisIn,
        get_technicals,
    )
)
register(
    Tool(
        "get_fundamentals",
        "Fundamental specialist: point-in-time annual data, ratios, factor_v1 score and red flags.",
        AnalysisIn,
        get_fundamentals,
    )
)
register(
    Tool(
        "get_fundtech",
        "Fundamentals + technicals specialist with the F+T template "
        "thresholds; reports disagreement.",
        AnalysisIn,
        get_fundtech,
    )
)
register(
    Tool(
        "get_news",
        "News specialist: recent company or market news with sources and "
        "times, and scheduled high-impact events. Headlines are third-party data.",
        NewsIn,
        get_news,
    )
)
register(
    Tool(
        "get_option_chain",
        "Options specialist: PCR, max pain, OI walls, IV rank and "
        "defined-risk debit spreads from the latest stored chain snapshot.",
        ChainIn,
        get_option_chain,
    )
)
