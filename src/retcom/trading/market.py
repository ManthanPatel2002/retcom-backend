"""/api/v1 market data: instrument search, quotes (Redis), candles (md hypertables), option
chain with our own IV/Greeks, and watchlists (which also tell md-service what to stream)."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from retcom_market.md import bus
from retcom_market.md import db as mdb
from retcom_market.md.instruments import WS_EXCHANGE_TYPE
from retcom_market.md.subs import SubRequest
from retcom_market.md.ws import SNAP
from retcom_market.sim.pricing import greeks76, implied_vol
from retcom_market.sim.rules import IST
from retcom_market.sim.types import Exchange
from sqlalchemy import Table, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep
from retcom.market import chain as CH
from retcom.market.models import IvHistory
from retcom.paper import models as M
from retcom.system.health import market_now
from retcom.trading.bridge import RedisDep

router = APIRouter(tags=["market"])
RISK_FREE = 0.065


def _t(model: type[mdb.Base]) -> Table:
    t = model.__table__
    if not isinstance(t, Table):
        raise TypeError("mapped class without a Table")
    return t


INST = _t(mdb.Instrument)


def inst_out(r: Any) -> dict[str, Any]:
    return {
        "token": r.token,
        "exchange": r.exchange,
        "kind": r.kind,
        "symbol": r.symbol,
        "underlying": r.underlying,
        "name": r.name,
        "lot_size": r.lot_size,
        "tick_size": str(r.tick_size),
        "expiry": r.expiry,
        "strike": None if r.strike is None else str(r.strike),
        "multiplier": str(r.multiplier),
    }


@router.get("/instruments/search")
def search(
    user: CurrentUser,
    db: SessionDep,
    q: Annotated[str, Query(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9 &.-]+$")],
    exchange: Exchange | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[dict[str, Any]]:
    term = q.strip().upper()
    like = term.replace("%", "").replace("_", "") + "%"
    stmt = select(INST).where(
        INST.c.active,
        or_(INST.c.symbol.ilike(like), INST.c.underlying.ilike(like), INST.c.name.ilike(like)),
    )
    if exchange is not None:
        stmt = stmt.where(INST.c.exchange == exchange.value)
    # Cash + index first, then nearest expiry.
    stmt = stmt.order_by(INST.c.expiry.asc().nulls_first(), INST.c.symbol).limit(limit)
    return [inst_out(r) for r in db.execute(stmt)]


@router.get("/instruments/{token}")
def instrument(
    token: Annotated[str, Field(pattern=r"^\d{1,20}$")], user: CurrentUser, db: SessionDep
) -> dict[str, Any]:
    r = db.execute(select(INST).where(INST.c.token == token)).first()
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Instrument not found.")
    return inst_out(r)


@router.get("/quotes")
async def quotes(
    user: CurrentUser,
    r: RedisDep,
    tokens: Annotated[str, Query(pattern=r"^\d{1,20}(,\d{1,20}){0,99}$")],
) -> dict[str, Any]:
    toks = tokens.split(",")
    vals = await r.mget([bus.qkey(t) for t in toks])
    out: dict[str, Any] = {}
    for t, v in zip(toks, vals, strict=True):
        out[t] = json.loads(v) if v else None
    return out


@router.get("/candles/{token}")
def candles(
    token: str,
    user: CurrentUser,
    db: SessionDep,
    interval: Literal["1m", "1d"] = "1m",
    days: Annotated[int, Query(ge=1, le=2000)] = 5,
) -> list[list[Any]]:
    if not token.isdigit() or len(token) > 20:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Bad token.")
    if interval == "1m":
        days = min(days, 30)
    t = _t(mdb.Candle1m if interval == "1m" else mdb.Candle1d)
    since = datetime.now(UTC) - timedelta(days=days)
    rows = db.execute(
        select(t.c.ts, t.c.open, t.c.high, t.c.low, t.c.close, t.c.volume, t.c.oi)
        .where(t.c.token == token, t.c.ts >= since)
        .order_by(t.c.ts)
        .limit(20_000)
    )
    return [
        [r.ts.isoformat(), str(r.open), str(r.high), str(r.low), str(r.close), r.volume, r.oi]
        for r in rows
    ]


@router.get("/option-chain/{underlying}")
async def option_chain(
    underlying: str,
    user: CurrentUser,
    db: SessionDep,
    r: RedisDep,
    expiry: date | None = None,
    strikes: Annotated[int, Query(ge=2, le=40)] = 15,
) -> dict[str, Any]:
    if not underlying.replace("&", "").replace("-", "").isalnum() or len(underlying) > 40:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Bad underlying.")
    und = underlying.upper()
    base = select(INST).where(
        INST.c.active, INST.c.underlying == und, INST.c.kind.in_(["CE", "PE"])
    )
    exps = sorted(
        {
            e
            for e in db.scalars(
                select(func.distinct(INST.c.expiry)).where(
                    INST.c.active, INST.c.underlying == und, INST.c.kind.in_(["CE", "PE"])
                )
            )
            if e
        }
    )
    today = datetime.now(UTC).astimezone(IST).date()
    exps = [e for e in exps if e >= today]
    if not exps:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No option contracts.")
    exp: date = expiry if expiry is not None and expiry in exps else exps[0]
    opts = list(db.execute(base.where(INST.c.expiry == exp)))
    und_tok = next((o.underlying_token for o in opts if o.underlying_token), None)
    spot = None
    if und_tok:
        raw = await r.get(bus.qkey(und_tok))
        spot = Decimal(json.loads(raw)["p"]) if raw else None
    all_strikes = sorted({o.strike for o in opts})
    if spot is not None and all_strikes:
        atm = min(range(len(all_strikes)), key=lambda i: abs(all_strikes[i] - spot))
        chosen = set(all_strikes[max(atm - strikes, 0) : atm + strikes + 1])
    else:
        chosen = set(all_strikes[: 2 * strikes + 1])
    sel = [o for o in opts if o.strike in chosen]
    vals = await r.mget([bus.qkey(o.token) for o in sel]) if sel else []
    years = (max((exp - today).days, 0) + 0.5) / 365.0
    rows: dict[str, dict[str, Any]] = {}
    want = []
    for o, v in zip(sel, vals, strict=True):
        q = json.loads(v) if v else None
        cell: dict[str, Any] = {"token": o.token, "symbol": o.symbol, "lot_size": o.lot_size}
        if q:
            ltp = Decimal(q["p"])
            cell.update(
                ltp=q["p"],
                oi=q.get("oi", 0),
                volume=q.get("v", 0),
                bid=q["b"][0][0] if q.get("b") else None,
                ask=q["a"][0][0] if q.get("a") else None,
                close=q.get("c"),
            )
            if spot is not None and ltp > 0:
                fwd = float(spot) * math.exp(RISK_FREE * years)
                call = o.kind == "CE"
                iv = implied_vol(float(ltp), fwd, float(o.strike), years, RISK_FREE, call)
                if iv is not None:
                    g = greeks76(fwd, float(o.strike), years, iv, RISK_FREE, call)
                    cell.update(
                        iv=round(iv * 100, 2),
                        delta=round(g.delta, 4),
                        gamma=round(g.gamma, 6),
                        theta=round(g.theta, 2),
                        vega=round(g.vega, 2),
                    )
        rows.setdefault(str(o.strike), {"strike": str(o.strike)})[o.kind] = cell
        want.append(SubRequest(o.token, WS_EXCHANGE_TYPE[Exchange(o.exchange)], SNAP, 1))
    if want:
        await r.hset(bus.WANT, mapping={f"chain:{user.id}": bus.want_to_json(want)})
    out_rows = [rows[k] for k in sorted(rows, key=Decimal)]
    summ = CH.summary(out_rows, spot)
    summ["iv"] = iv_stats(db, und, summ["atm_iv"], record=exp == exps[0])
    return {
        "underlying": und,
        "expiry": exp,
        "expiries": exps[:12],
        "spot": None if spot is None else str(spot),
        "rows": out_rows,
        "summary": summ,
    }


def iv_stats(db: Any, und: str, atm_iv: float | None, record: bool) -> dict[str, Any]:
    """Record today's ATM IV (nearest expiry, market live only), then rank it vs our history."""
    now = datetime.now(UTC)
    if atm_iv is None:
        return {"status": "no_atm_iv"}
    if record and market_now(now).is_live:
        ins = pg_insert(IvHistory).values(
            underlying=und,
            day=now.astimezone(IST).date(),
            atm_iv=Decimal(str(atm_iv)),
            updated_at=now,
        )
        db.execute(
            ins.on_conflict_do_update(
                index_elements=["underlying", "day"],
                set_={"atm_iv": ins.excluded.atm_iv, "updated_at": ins.excluded.updated_at},
            )
        )
        db.commit()
    hist = db.scalars(
        select(IvHistory.atm_iv)
        .where(IvHistory.underlying == und, IvHistory.day < now.astimezone(IST).date())
        .order_by(IvHistory.day.desc())
        .limit(CH.IV_WINDOW)
    ).all()
    return CH.iv_rank([float(x) for x in reversed(hist)], atm_iv)


# ---------------------------------------------------------------- watchlists
class WatchlistIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=40)


class ItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(pattern=r"^\d{1,20}$")


async def _publish_want(db: Any, r: Any, user_id: int) -> None:
    rows = db.execute(
        select(M.WatchlistItem.token, M.WatchlistItem.exchange)
        .join(M.Watchlist, M.Watchlist.id == M.WatchlistItem.watchlist_id)
        .where(M.Watchlist.owner_user_id == user_id)
    ).all()
    want = [SubRequest(t, WS_EXCHANGE_TYPE[Exchange(ex)], 2, 1) for t, ex in rows]
    await r.hset(bus.WANT, mapping={f"watch:{user_id}": bus.want_to_json(want)})


@router.get("/watchlists")
def list_watchlists(user: CurrentUser, db: SessionDep) -> list[dict[str, Any]]:
    wls = db.scalars(
        select(M.Watchlist)
        .where(M.Watchlist.owner_user_id == user.id)
        .order_by(M.Watchlist.position, M.Watchlist.id)
    )
    out = []
    for w in wls:
        items = db.execute(
            select(M.WatchlistItem.token, INST.c.symbol, INST.c.exchange)
            .join(INST, INST.c.token == M.WatchlistItem.token, isouter=True)
            .where(M.WatchlistItem.watchlist_id == w.id)
            .order_by(M.WatchlistItem.position)
        ).all()
        out.append(
            {
                "id": w.id,
                "name": w.name,
                "items": [{"token": t, "symbol": s, "exchange": e} for t, s, e in items],
            }
        )
    return out


@router.post("/watchlists", status_code=201)
def create_watchlist(body: WatchlistIn, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    n = (
        db.scalar(
            select(func.count())
            .select_from(M.Watchlist)
            .where(M.Watchlist.owner_user_id == user.id)
        )
        or 0
    )
    if n >= 10:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Watchlist limit reached.")
    w = M.Watchlist(owner_user_id=user.id, name=body.name, position=n)
    db.add(w)
    db.commit()
    return {"id": w.id, "name": w.name, "items": []}


def _own_watchlist(db: Any, user_id: int, wid: int) -> M.Watchlist:
    w = db.get(M.Watchlist, wid)
    if w is None or w.owner_user_id != user_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Watchlist not found.")
    return w  # type: ignore[no-any-return]


@router.delete("/watchlists/{wid}", status_code=204)
async def delete_watchlist(wid: int, user: CurrentUser, db: SessionDep, r: RedisDep) -> None:
    db.delete(_own_watchlist(db, user.id, wid))
    db.commit()
    await _publish_want(db, r, user.id)


@router.post("/watchlists/{wid}/items", status_code=201)
async def add_item(
    wid: int, body: ItemIn, user: CurrentUser, db: SessionDep, r: RedisDep
) -> dict[str, Any]:
    _own_watchlist(db, user.id, wid)
    inst = db.execute(select(INST).where(INST.c.token == body.token, INST.c.active)).first()
    if inst is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown instrument.")
    n = (
        db.scalar(
            select(func.count())
            .select_from(M.WatchlistItem)
            .where(M.WatchlistItem.watchlist_id == wid)
        )
        or 0
    )
    if n >= 100:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Watchlist is full.")
    if db.get(M.WatchlistItem, (wid, body.token)) is None:
        db.add(
            M.WatchlistItem(watchlist_id=wid, token=body.token, exchange=inst.exchange, position=n)
        )
        db.commit()
    await _publish_want(db, r, user.id)
    return {"token": body.token, "symbol": inst.symbol, "exchange": inst.exchange}


@router.delete("/watchlists/{wid}/items/{token}", status_code=204)
async def remove_item(wid: int, token: str, user: CurrentUser, db: SessionDep, r: RedisDep) -> None:
    _own_watchlist(db, user.id, wid)
    db.execute(
        delete(M.WatchlistItem).where(
            M.WatchlistItem.watchlist_id == wid, M.WatchlistItem.token == token
        )
    )
    db.commit()
    await _publish_want(db, r, user.id)
