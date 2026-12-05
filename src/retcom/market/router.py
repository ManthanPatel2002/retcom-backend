"""/api/v1/market: headline indices, sector indices, top movers in the seed universe.

Every row says where its number came from: ``ok`` (live quote), ``last_close`` (daily candle),
``no_data`` or ``missing`` (index not in the instrument master)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Annotated, Any

from fastapi import APIRouter, Path, Query
from retcom_market.advisor.data.market import UniverseMember, load_universe
from retcom_market.md import bus
from retcom_market.md import db as mdb
from sqlalchemy import select

from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep
from retcom.market import candles as C
from retcom.market import quotes as Q
from retcom.system.health import market_now
from retcom.trading.bridge import RedisDep

router = APIRouter(prefix="/market", tags=["market"])


@lru_cache
def universe() -> tuple[UniverseMember, ...]:
    return tuple(load_universe())


async def index_payload(db: Any, r: Any, defs: tuple[Q.IndexDef, ...]) -> dict[str, Any]:
    tokens = Q.resolve(db, defs)
    await r.hset(bus.WANT, mapping={Q.WANT_KEY + ":" + defs[0].key: Q.want(tokens, defs)})
    m = market_now()
    return {"market_phase": m.phase.value, "rows": await Q.rows(r, db, tokens, defs)}


@router.get("/indices")
async def indices(user: CurrentUser, db: SessionDep, r: RedisDep) -> dict[str, Any]:
    return await index_payload(db, r, Q.HEADLINE)


@router.get("/sectors")
async def sectors(user: CurrentUser, db: SessionDep, r: RedisDep) -> dict[str, Any]:
    return await index_payload(db, r, Q.SECTORS)


async def universe_rows(db: Any, r: Any) -> list[dict[str, Any]]:
    """Quote rows (with sector) for the seed universe members that have a quote now."""
    members = universe()
    syms = [f"{m.symbol}-EQ" for m in members]
    inst = mdb.Instrument
    tok_by_sym = dict(
        db.execute(
            select(inst.symbol, inst.token).where(
                inst.active, inst.exchange == "NSE", inst.symbol.in_(syms)
            )
        ).all()
    )
    pairs = [(m, tok_by_sym.get(f"{m.symbol}-EQ")) for m in members]
    toks = [t for _, t in pairs if t]
    vals = await r.mget([bus.qkey(t) for t in toks]) if toks else []
    raw_by_tok = dict(zip(toks, vals, strict=True))
    rows = []
    for m, tok in pairs:
        if tok is None:
            continue
        row = Q.quote_row(m.symbol, m.name, tok, raw_by_tok.get(tok))
        if row["status"] != "ok" or row.get("change_pct") is None:
            continue
        row["sector"] = m.sector
        rows.append(row)
    return rows


@router.get("/screener")
async def screener(user: CurrentUser, db: SessionDep, r: RedisDep) -> dict[str, Any]:
    """Every universe member with a live quote; filtering/sorting happens client-side (<= ~100 rows)."""
    rows = await universe_rows(db, r)
    rows.sort(key=lambda x: Decimal(x["change_pct"]), reverse=True)
    return {
        "universe": "seed (news symbol map, Nifty 50-style)",
        "universe_size": len(universe()),
        "rows": rows,
    }


@router.get("/movers")
async def movers(
    user: CurrentUser,
    db: SessionDep,
    r: RedisDep,
    n: Annotated[int, Query(ge=1, le=25)] = 5,
) -> dict[str, Any]:
    """Top gainers/losers by % change among the seed universe that have a quote now."""
    members = universe()
    rows = await universe_rows(db, r)
    rows.sort(key=lambda x: Decimal(x["change_pct"]), reverse=True)
    gainers = [x for x in rows if Decimal(x["change_pct"]) > 0][:n]
    losers = [x for x in reversed(rows) if Decimal(x["change_pct"]) < 0][:n]
    return {
        "universe": "seed (news symbol map, Nifty 50-style)",
        "universe_size": len(members),
        "with_quotes": len(rows),
        "gainers": gainers,
        "losers": losers,
    }


@router.get("/candles/{token}")
def candles(
    user: CurrentUser,
    db: SessionDep,
    token: Annotated[str, Path(pattern=r"^\d{1,20}$")],
    tf: C.Tf = "15m",
    days: Annotated[int, Query(ge=1, le=2000)] = 10,
) -> dict[str, Any]:
    """OHLCV in the requested timeframe + EMA/RSI/ADX(/VWAP), same maths as the scanners."""
    return C.series(db, token, tf, days, datetime.now(UTC))
