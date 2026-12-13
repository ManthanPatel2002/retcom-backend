"""Read-only data loaders for the tools. Each returns specialist inputs with a ``snapshot_id`` that
names the source and the data's own timestamp, so every number can be traced.

Sources: daily bars from ``hist.candles_1d`` (the backfilled history, prices in paise), falling back
to ``md.candles_1d``; quotes from Redis ``md:q:<token>`` (live) or the last daily close (labelled
not live); the trading calendar from ``hist.calendar``; fundamentals from the
``fundamentals_hist.json`` file the strategies use; news and events from the ``news`` schema; option
chains from ``md.chain_snapshots``. Market data is untrusted: values are re-checked before use."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any

from retcom_market.advisor.indicators import Bar
from retcom_market.advisor.options import Chain, Quote, Strike
from retcom_market.hist import db as hdb
from retcom_market.md import bus
from retcom_market.md import db as mdb
from retcom_market.news import db as ndb
from retcom_market.specialists.inputs import (
    IST,
    ChainInput,
    EventItem,
    FundamentalsInput,
    NewsInput,
    NewsItem,
    PriceSeries,
)
from retcom_market.strategies.data import FUND_FILE, load_fundamentals
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

PAISE = Decimal(100)
SESSION_CLOSE = time(15, 30)
MAX_BAR_DAYS = 2000


def _dec(v: Any) -> Decimal | None:
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


# ── symbols ─────────────────────────────────────────────────────────────────────────────────────
def resolve(db: Session, query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Active NSE securities matching a symbol (exact, then prefix) or a company name."""
    s = hdb.Security
    term = query.strip().upper()
    exact = db.scalars(
        select(s).where(s.symbol == term, s.exchange == "NSE", s.active).limit(limit)
    ).all()
    if exact:
        rows = list(exact)
    else:
        like = term.replace("%", "").replace("_", "") + "%"
        name_like = "%" + query.strip().replace("%", "").replace("_", "") + "%"
        rows = list(
            db.scalars(
                select(s)
                .where(
                    s.exchange == "NSE",
                    s.active,
                    or_(s.symbol.ilike(like), s.name.ilike(name_like)),
                )
                .order_by(s.kind, s.symbol)
                .limit(limit)
            )
        )
    return [
        {
            "symbol": r.symbol,
            "name": r.name,
            "kind": r.kind,
            "isin": r.isin,
            "first_daily_bar": r.first_bar_1d.isoformat() if r.first_bar_1d else None,
        }
        for r in rows
    ]


def security(db: Session, symbol: str) -> hdb.Security | None:
    s = hdb.Security
    return db.scalars(
        select(s).where(s.symbol == symbol, s.exchange == "NSE", s.active).limit(1)
    ).first()


def _eq(db: Session, symbol: str) -> mdb.Instrument | None:
    """The NSE cash instrument of a symbol (Angel master: symbol "RELIANCE-EQ", underlying
    "RELIANCE"); the EQ series wins over BE/BZ/SM."""
    i = mdb.Instrument
    rows = db.scalars(
        select(i)
        .where(i.underlying == symbol, i.exchange == "NSE", i.kind == "EQ", i.active)
        .limit(5)
    ).all()
    return min(rows, key=lambda r: (r.symbol != f"{symbol}-EQ", r.symbol), default=None)


def nse_token(db: Session, symbol: str) -> str | None:
    inst = _eq(db, symbol)
    return inst.token if inst else None


# ── bars, calendar, quotes ──────────────────────────────────────────────────────────────────────
def daily_bars(db: Session, symbol: str, days: int, now: datetime) -> PriceSeries | None:
    since = now - timedelta(days=min(days, MAX_BAR_DAYS))
    bars: list[Bar] = []
    source = ""
    sec = security(db, symbol)
    if sec is not None:
        c = hdb.Candle1d
        rows = db.execute(
            select(c.ts, c.open_p, c.high_p, c.low_p, c.close_p, c.volume)
            .where(c.security_id == sec.security_id, c.ts >= since, c.ts <= now)
            .order_by(c.ts)
            .limit(MAX_BAR_DAYS)
        ).all()
        bars = [
            Bar(
                r.ts,
                Decimal(r.open_p) / PAISE,
                Decimal(r.high_p) / PAISE,
                Decimal(r.low_p) / PAISE,
                Decimal(r.close_p) / PAISE,
                int(r.volume),
            )
            for r in rows
        ]
        source = "hist.candles_1d"
    if not bars:
        tok = nse_token(db, symbol)
        if tok is not None:
            m = mdb.Candle1d
            mrows = db.execute(
                select(m.ts, m.open, m.high, m.low, m.close, m.volume)
                .where(m.token == tok, m.ts >= since, m.ts <= now)
                .order_by(m.ts)
                .limit(MAX_BAR_DAYS)
            ).all()
            bars = [
                Bar(
                    r.ts,
                    Decimal(r.open),
                    Decimal(r.high),
                    Decimal(r.low),
                    Decimal(r.close),
                    int(r.volume),
                )
                for r in mrows
            ]
            source = "md.candles_1d"
    if not bars:
        return None
    last = bars[-1].ts.astimezone(IST).date().isoformat()
    return PriceSeries(
        symbol=symbol,
        bars=tuple(bars),
        snapshot_id=f"bars1d:{symbol}:{last}",
        source=source,
        fetched_at=now,
    )


def last_session(db: Session, now: datetime) -> date | None:
    """The last completed NSE equity session (from the calendar)."""
    local = now.astimezone(IST)
    cutoff = local.date() if local.time() >= SESSION_CLOSE else local.date() - timedelta(days=1)
    t = hdb.TradingDay
    return db.scalar(select(func.max(t.day)).where(t.segment == "NSE_EQ", t.day <= cutoff))


async def quote(db: Session, redis: Any, symbol: str, now: datetime) -> dict[str, Any] | None:
    """Live tick from Redis when present, else the last daily close (``live`` = False)."""
    tok = nse_token(db, symbol)
    if tok is not None and redis is not None:
        raw = await redis.get(bus.qkey(tok))
        if raw:
            q = json.loads(raw)
            ltp, prev = _dec(q.get("p")), _dec(q.get("c"))
            if ltp is not None and ltp > 0:
                ts = str(q.get("ts") or "")
                return {
                    "symbol": symbol,
                    "price": str(ltp),
                    "prev_close": None if prev is None else str(prev),
                    "live": True,
                    "label": "live quote",
                    "ts": ts,
                    "snapshot_id": f"quote:{symbol}:{ts or now.isoformat()}",
                }
    ps = daily_bars(db, symbol, 10, now)
    if ps is None:
        return None
    b = ps.bars[-1]
    return {
        "symbol": symbol,
        "price": str(b.close),
        "prev_close": str(ps.bars[-2].close) if len(ps.bars) > 1 else None,
        "live": False,
        "label": "last close, not live",
        "ts": b.ts.isoformat(),
        "snapshot_id": ps.snapshot_id,
    }


# ── fundamentals ────────────────────────────────────────────────────────────────────────────────
@lru_cache(maxsize=2)
def _fund_file(path: str, mtime_ns: int) -> tuple[dict[str, list[dict[str, Any]]], str]:
    p = Path(path)
    digest = hashlib.sha256(p.read_bytes()).hexdigest()[:12]
    return load_fundamentals(p), digest


def fundamentals(md_dir: Path | None, symbol: str) -> FundamentalsInput | None:
    if md_dir is None:
        return None
    p = md_dir / FUND_FILE
    if not p.is_file():
        return None
    rows, digest = _fund_file(str(p), p.stat().st_mtime_ns)
    got = rows.get(symbol)
    if not got:
        return None
    return FundamentalsInput(
        rows=tuple(got),
        snapshot_id=f"fund:{symbol}:{digest}",
        source=f"{FUND_FILE} (Yahoo annual history)",
    )


# ── news and events ─────────────────────────────────────────────────────────────────────────────
def news(
    db: Session, symbol: str | None, now: datetime, hours: int, days_ahead: int = 7
) -> NewsInput:
    it = ndb.Item
    q = (
        select(it)
        .where(
            it.duplicate_of.is_(None),
            it.published_at >= now - timedelta(hours=hours),
            it.published_at <= now,
        )
        .order_by(it.published_at.desc())
        .limit(40)
    )
    if symbol:
        q = q.where(it.symbols.contains([symbol]))
    items = tuple(
        NewsItem(
            id=i.id,
            title=i.title[:300],
            url=i.url[:500],
            published_at=i.published_at,
            tier=int(i.tier),
            impact=str(i.impact),
            categories=tuple(i.categories)[:5],
        )
        for i in db.scalars(q)
    )
    ev = ndb.CalendarEvent
    events = tuple(
        EventItem(at=e.scheduled_at, title=e.title[:300], impact=e.impact, country=e.country)
        for e in db.scalars(
            select(ev)
            .where(ev.scheduled_at >= now, ev.scheduled_at <= now + timedelta(days=days_ahead))
            .order_by(ev.scheduled_at)
            .limit(30)
        )
    )
    runs = ndb.FetchRun
    last_ok = db.scalar(
        select(func.max(runs.started_at)).where(runs.status.in_(("ok", "not_modified")))
    )
    feed_ok = last_ok is not None and last_ok >= now - timedelta(hours=6)
    return NewsInput(
        feed_ok=feed_ok,
        items=items,
        events=events,
        snapshot_id=f"news:{symbol or 'all'}:{now.replace(second=0, microsecond=0).isoformat()}",
    )


# ── option chain ────────────────────────────────────────────────────────────────────────────────
def option_chain(db: Session, underlying: str, now: datetime) -> ChainInput | None:
    cs = mdb.ChainSnapshot
    ts = db.scalar(select(func.max(cs.ts)).where(cs.underlying == underlying, cs.ts <= now))
    if ts is None:
        return None
    rows = db.scalars(select(cs).where(cs.underlying == underlying, cs.ts == ts)).all()
    expiry = min(r.expiry for r in rows)
    rows = [r for r in rows if r.expiry == expiry]
    inst = mdb.Instrument
    lot = db.scalar(select(inst.lot_size).where(inst.token.in_([r.token for r in rows])).limit(1))
    spot = next((r.underlying_px for r in rows if r.underlying_px), None)
    if not lot or spot is None or spot <= 0:
        return None
    by_strike: dict[Decimal, dict[str, Quote]] = {}
    for r in rows:
        by_strike.setdefault(r.strike, {})[r.opt] = Quote(
            bid=r.bid or Decimal(0),
            ask=r.ask or Decimal(0),
            oi=int(r.oi),
            oi_change=0,
            volume=int(r.volume),
            iv=None if r.iv is None else r.iv * 100,
        )
    strikes = tuple(
        Strike(strike=k, call=v["CE"], put=v["PE"])
        for k, v in sorted(by_strike.items())
        if "CE" in v and "PE" in v
    )
    if not strikes:
        return None
    is_index = bool(
        db.scalar(
            select(inst.is_index_underlying).where(inst.token.in_([r.token for r in rows])).limit(1)
        )
    )
    chain = Chain(
        underlying=underlying, spot=spot, lot_size=int(lot), strikes=strikes, is_index=is_index
    )
    return ChainInput(
        chain=chain,
        expiry=expiry,
        fetched_at=ts,
        snapshot_id=f"chain:{underlying}:{ts.astimezone(UTC).isoformat()}",
    )


# ── instrument facts ────────────────────────────────────────────────────────────────────────────
def tick_size(db: Session, symbol: str) -> Decimal:
    inst = _eq(db, symbol)
    if inst is None or inst.tick_size <= 0:
        return Decimal("0.05")
    t = inst.tick_size.normalize()  # the column stores 6 dp; 0.050000 -> 0.05
    return t.quantize(Decimal(1)) if int(t.as_tuple().exponent) > 0 else t


def option_lot_size(db: Session, underlying: str, now: datetime) -> int | None:
    """Lot size of the nearest unexpired option on ``underlying`` (instrument master)."""
    i = mdb.Instrument
    return db.scalar(
        select(i.lot_size)
        .where(
            i.underlying == underlying,
            i.kind.in_(("CE", "PE")),
            i.active,
            i.expiry >= now.astimezone(IST).date(),
        )
        .order_by(i.expiry)
        .limit(1)
    )


def index_bars(db: Session, name: str, days: int, now: datetime) -> PriceSeries | None:
    """Daily bars of an index from ``hist`` (Angel master names, e.g. "Nifty 50")."""
    s = hdb.Security
    sec = db.scalars(
        select(s).where(s.kind == "IDX", func.upper(s.symbol) == name.upper()).limit(1)
    ).first()
    if sec is None:
        return None
    c = hdb.Candle1d
    rows = db.execute(
        select(c.ts, c.open_p, c.high_p, c.low_p, c.close_p, c.volume)
        .where(c.security_id == sec.security_id, c.ts >= now - timedelta(days=days), c.ts <= now)
        .order_by(c.ts)
        .limit(MAX_BAR_DAYS)
    ).all()
    if not rows:
        return None
    bars = tuple(
        Bar(
            r.ts,
            Decimal(r.open_p) / PAISE,
            Decimal(r.high_p) / PAISE,
            Decimal(r.low_p) / PAISE,
            Decimal(r.close_p) / PAISE,
            int(r.volume),
        )
        for r in rows
    )
    last = bars[-1].ts.astimezone(IST).date().isoformat()
    return PriceSeries(
        symbol=name,
        bars=bars,
        snapshot_id=f"bars1d:{name}:{last}",
        source="hist.candles_1d",
        fetched_at=now,
    )
