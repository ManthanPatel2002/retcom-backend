"""Candles in any UI timeframe + indicators, computed server-side with the same indicator code the
scanners use (``retcom_market.advisor.indicators``). 5m/15m/1h are rolled up from stored 1m bars
per session (anchored at 09:15 IST); 1d comes from the daily table."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import groupby
from typing import Any, Literal

from retcom_market.advisor import indicators as ind
from retcom_market.md import db as mdb
from retcom_market.md.candles import MinuteBar, roll_up
from retcom_market.sim.rules import IST
from sqlalchemy import select
from sqlalchemy.orm import Session

Tf = Literal["1m", "5m", "15m", "1h", "1d"]
MINUTES: dict[str, int] = {"1m": 1, "5m": 5, "15m": 15, "1h": 60}
MAX_DAYS: dict[str, int] = {"1m": 5, "5m": 20, "15m": 45, "1h": 120, "1d": 2000}
SESSION_OPEN = time(9, 15)
Q4 = Decimal("0.0001")


def load_minutes(db: Session, token: str, since: datetime) -> list[MinuteBar]:
    c = mdb.Candle1m
    rows = db.execute(
        select(c.ts, c.open, c.high, c.low, c.close, c.volume, c.oi)
        .where(c.token == token, c.ts >= since)
        .order_by(c.ts)
        .limit(60_000)
    ).all()
    return [
        MinuteBar(
            token,
            r.ts,
            Decimal(r.open),
            Decimal(r.high),
            Decimal(r.low),
            Decimal(r.close),
            int(r.volume),
            int(r.oi or 0),
            0,
        )
        for r in rows
    ]


def roll_sessions(bars: Sequence[MinuteBar], minutes: int) -> list[MinuteBar]:
    """Roll 1m bars up per IST session so a bar never spans two days."""
    out: list[MinuteBar] = []
    for day, group in groupby(bars, key=lambda b: b.ts.astimezone(IST).date()):
        anchor = datetime.combine(day, SESSION_OPEN, tzinfo=IST).astimezone(UTC)
        out.extend(roll_up(list(group), minutes, anchor))
    return out


def load_daily(db: Session, token: str, since: datetime) -> list[MinuteBar]:
    c = mdb.Candle1d
    rows = db.execute(
        select(c.ts, c.open, c.high, c.low, c.close, c.volume, c.oi)
        .where(c.token == token, c.ts >= since)
        .order_by(c.ts)
        .limit(5_000)
    ).all()
    return [
        MinuteBar(
            token,
            r.ts,
            Decimal(r.open),
            Decimal(r.high),
            Decimal(r.low),
            Decimal(r.close),
            int(r.volume),
            int(r.oi or 0),
            0,
        )
        for r in rows
    ]


def _q(v: Decimal | None) -> str | None:
    return None if v is None else str(v.quantize(Q4, ROUND_HALF_UP))


def session_vwap(bars: Sequence[ind.Bar]) -> list[Decimal | None]:
    out: list[Decimal | None] = []
    for _, group in groupby(bars, key=lambda b: b.ts.astimezone(IST).date()):
        out.extend(ind.vwap(list(group)))
    return out


def indicators(bars: Sequence[MinuteBar], intraday: bool) -> dict[str, list[str | None]]:
    """EMA 20/50, RSI 14, ADX 14 and (intraday only) session VWAP; None until warmed up.
    Bars with impossible OHLC (bad ticks) are not used for indicators and show as None."""
    good: list[ind.Bar] = []
    idx: list[int] = []
    for i, b in enumerate(bars):
        try:
            good.append(ind.Bar(b.ts, b.open, b.high, b.low, b.close, b.volume))
            idx.append(i)
        except ValueError:
            continue
    n = len(bars)

    def spread(series: Sequence[Decimal | None]) -> list[str | None]:
        full: list[str | None] = [None] * n
        for j, v in zip(idx, series, strict=True):
            full[j] = _q(v)
        return full

    closes = [b.close for b in good]
    out: dict[str, list[str | None]] = {
        "ema20": spread(ind.ema(closes, 20)) if good else [None] * n,
        "ema50": spread(ind.ema(closes, 50)) if good else [None] * n,
        "rsi14": spread(ind.rsi(closes, 14)) if good else [None] * n,
        "adx14": spread(ind.adx(good, 14)) if good else [None] * n,
    }
    if intraday:
        out["vwap"] = spread(session_vwap(good)) if good else [None] * n
    return out


def series(db: Session, token: str, tf: Tf, days: int, now: datetime) -> dict[str, Any]:
    days = min(days, MAX_DAYS[tf])
    since = now - timedelta(days=days)
    if tf == "1d":
        bars = load_daily(db, token, since)
    else:
        mins = load_minutes(db, token, since)
        bars = mins if tf == "1m" else roll_sessions(mins, MINUTES[tf])
    return {
        "token": token,
        "tf": tf,
        "bars": [
            [b.ts.isoformat(), str(b.open), str(b.high), str(b.low), str(b.close), b.volume]
            for b in bars
        ],
        "indicators": indicators(bars, tf != "1d"),
        "last_ts": bars[-1].ts.isoformat() if bars else None,
    }
