"""Index and sector definitions, token resolution from the instrument master, and quote maths.

Angel's index rows (AMXIDX) are matched by symbol, case-insensitive. The exact names are
[Verify] against a live master (SMARTAPI-NOTES); an unmatched index is reported as ``missing``
instead of being guessed."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from retcom_market.md import bus
from retcom_market.md import db as mdb
from retcom_market.md.instruments import WS_EXCHANGE_TYPE
from retcom_market.md.subs import SubRequest
from retcom_market.md.ws import QUOTE
from retcom_market.sim.types import Exchange
from sqlalchemy import func, select
from sqlalchemy.orm import Session


@dataclass(frozen=True, slots=True)
class IndexDef:
    key: str
    label: str
    exchange: str
    names: tuple[str, ...]


HEADLINE: tuple[IndexDef, ...] = (
    IndexDef("NIFTY", "Nifty 50", "NSE", ("Nifty 50",)),
    IndexDef("BANKNIFTY", "Bank Nifty", "NSE", ("Nifty Bank",)),
    IndexDef("SENSEX", "Sensex", "BSE", ("SENSEX",)),
    IndexDef("FINNIFTY", "Fin Nifty", "NSE", ("Nifty Fin Service",)),
    IndexDef("INDIAVIX", "India VIX", "NSE", ("India VIX", "INDIA VIX")),
)
SECTORS: tuple[IndexDef, ...] = (
    IndexDef("AUTO", "Auto", "NSE", ("Nifty Auto",)),
    IndexDef("BANK", "Bank", "NSE", ("Nifty Bank",)),
    IndexDef("METAL", "Metal", "NSE", ("Nifty Metal",)),
    IndexDef("IT", "IT", "NSE", ("Nifty IT",)),
    IndexDef("FMCG", "FMCG", "NSE", ("Nifty FMCG",)),
    IndexDef("PHARMA", "Pharma", "NSE", ("Nifty Pharma",)),
    IndexDef("REALTY", "Realty", "NSE", ("Nifty Realty",)),
    IndexDef("ENERGY", "Energy", "NSE", ("Nifty Energy",)),
    IndexDef("PSUBANK", "PSU Bank", "NSE", ("Nifty PSU Bank",)),
    IndexDef("MEDIA", "Media", "NSE", ("Nifty Media",)),
)
WANT_KEY = "ui:indices"
_CACHE_S = 600
_cache: dict[str, tuple[float, dict[str, str | None]]] = {}


def resolve(db: Session, defs: tuple[IndexDef, ...]) -> dict[str, str | None]:
    """index key -> token (None when the master has no matching index row)."""
    ck = ",".join(d.key for d in defs)
    hit = _cache.get(ck)
    if hit is not None and time.monotonic() - hit[0] < _CACHE_S:
        return hit[1]
    inst = mdb.Instrument
    out: dict[str, str | None] = {}
    for d in defs:
        lowered = [n.lower() for n in d.names]
        tok = db.scalar(
            select(inst.token)
            .where(
                inst.active,
                inst.kind == "IDX",
                inst.exchange == d.exchange,
                func.lower(inst.symbol).in_(lowered),
            )
            .limit(1)
        )
        out[d.key] = tok
    if any(v is not None for v in out.values()):
        _cache[ck] = (time.monotonic(), out)
    return out


def clear_cache() -> None:
    _cache.clear()


def want(tokens: dict[str, str | None], defs: tuple[IndexDef, ...]) -> str:
    by_key = {d.key: d for d in defs}
    reqs = [
        SubRequest(t, WS_EXCHANGE_TYPE[Exchange(by_key[k].exchange)], QUOTE, 0)
        for k, t in tokens.items()
        if t is not None
    ]
    return bus.want_to_json(reqs)


def _dec(v: Any) -> Decimal | None:
    if v is None:
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def change(ltp: Decimal | None, prev_close: Decimal | None) -> tuple[str | None, str | None]:
    """Absolute and % change vs the previous close, rounded half-up to 2 dp (display boundary)."""
    if ltp is None or prev_close is None or prev_close <= 0:
        return None, None
    diff = ltp - prev_close
    pct = (diff / prev_close * 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return str(diff.quantize(Decimal("0.01"), ROUND_HALF_UP)), str(pct)


def quote_row(key: str, label: str, token: str | None, raw: str | bytes | None) -> dict[str, Any]:
    if token is None:
        return {"key": key, "label": label, "token": None, "status": "missing"}
    if not raw:
        return {"key": key, "label": label, "token": token, "status": "no_data"}
    q = json.loads(raw)
    ltp, prev = _dec(q.get("p")), _dec(q.get("c"))
    chg, pct = change(ltp, prev)
    return {
        "key": key,
        "label": label,
        "token": token,
        "status": "ok",
        "ltp": None if ltp is None else str(ltp),
        "prev_close": None if prev is None else str(prev),
        "change": chg,
        "change_pct": pct,
        "ts": q.get("ts"),
    }


def last_close(db: Session, token: str) -> dict[str, Any] | None:
    """Fallback when no live quote exists (market closed for > 1 day): last two daily candles."""
    c = mdb.Candle1d
    got = db.execute(
        select(c.ts, c.close).where(c.token == token).order_by(c.ts.desc()).limit(2)
    ).all()
    if not got:
        return None
    ltp = Decimal(got[0].close)
    prev = Decimal(got[1].close) if len(got) > 1 else None
    chg, pct = change(ltp, prev)
    return {
        "status": "last_close",
        "ltp": str(ltp),
        "prev_close": None if prev is None else str(prev),
        "change": chg,
        "change_pct": pct,
        "ts": got[0].ts.isoformat(),
    }


async def rows(
    r: Any, db: Session, tokens: dict[str, str | None], defs: tuple[IndexDef, ...]
) -> list[dict[str, Any]]:
    toks = [t for t in tokens.values() if t is not None]
    vals = await r.mget([bus.qkey(t) for t in toks]) if toks else []
    by_tok = dict(zip(toks, vals, strict=True))
    out = []
    for d in defs:
        tok = tokens.get(d.key)
        row = quote_row(d.key, d.label, tok, by_tok.get(tok or ""))
        if row["status"] == "no_data" and tok is not None:
            lc = last_close(db, tok)
            if lc is not None:
                row.update(lc)
        out.append(row)
    return out
