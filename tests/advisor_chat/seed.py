"""Synthetic fixture data for advisor-chat tests (safe mock data, tests only)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from retcom_market.hist import db as hdb
from retcom_market.md import bus
from retcom_market.md import db as mdb
from retcom_market.news import db as ndb
from sqlalchemy.orm import Session

from retcom.auth.service import create_user
from retcom.db import get_engine
from retcom.paper import models as pm

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)  # Friday 17:30 IST, after the close
PASSWORD = "Correct-Horse-9-battery"


def user(email: str, role: str = "user") -> int:
    with Session(get_engine()) as db:
        return create_user(db, email, PASSWORD, "Test", role).id


def sessions(n: int, end: date) -> list[date]:
    out: list[date] = []
    d = end
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return sorted(out)


def _bar(sid: int, ts: datetime, p: Decimal, vol: int) -> hdb.Candle1d:
    paise = int(p * 100)
    return hdb.Candle1d(
        security_id=sid,
        ts=ts,
        open_p=paise - 50,
        high_p=paise + 150,
        low_p=paise - 150,
        close_p=paise,
        volume=vol,
        vintage=NOW.date(),
    )


def _inst(
    token: str,
    kind: str,
    symbol: str,
    underlying: str,
    lot: int,
    expiry: date | None = None,
    strike: Decimal | None = None,
) -> mdb.Instrument:
    return mdb.Instrument(
        token=token,
        exchange="NSE" if kind == "EQ" else "NFO",
        kind=kind,
        symbol=symbol,
        underlying=underlying,
        name=underlying,
        lot_size=lot,
        tick_size=Decimal("0.05"),
        expiry=expiry,
        strike=strike,
        multiplier=Decimal(1),
        settlement="none" if kind == "EQ" else "physical",
        underlying_token=None,
        is_index_underlying=False,
        active=True,
        updated_at=NOW,
    )


def market(
    symbol: str = "TESTCO",
    n: int = 300,
    start_px: int = 100,
    token: str = "9001",
    volume: int = 500_000,
    drift: str = "0.25",
) -> list[date]:
    """An uptrending EQ security with n daily bars and its NSE instrument. The first call also
    adds the Nifty 50 index, the calendar and one option contract on TESTCO."""
    days = sessions(n, NOW.date())
    with Session(get_engine()) as db:
        first = db.get(hdb.TradingDay, (days[0], "NSE_EQ")) is None
        sec = hdb.Security(
            exchange="NSE",
            token=token,
            kind="EQ",
            symbol=symbol,
            series="EQ",
            name=f"{symbol} Ltd",
            isin=None,
            first_seen=days[0],
            last_seen=days[-1],
            active=True,
            first_bar_1d=days[0],
        )
        db.add(sec)
        idx = None
        if first:
            idx = hdb.Security(
                exchange="NSE",
                token="99926000",
                kind="IDX",
                symbol="Nifty 50",
                series="",
                name="Nifty 50",
                isin=None,
                first_seen=days[0],
                last_seen=days[-1],
                active=True,
                first_bar_1d=days[0],
            )
            db.add(idx)
        db.flush()
        for i, d in enumerate(days):
            ts = datetime.combine(d, datetime.min.time(), tzinfo=UTC) + timedelta(
                hours=3, minutes=45
            )
            px = Decimal(start_px) + Decimal(i) * Decimal(drift) + Decimal((i % 7) - 3)
            db.add(_bar(sec.security_id, ts, px, volume))
            if idx is not None:
                db.add(_bar(idx.security_id, ts, Decimal(20000) + i * 5, 0))
                db.add(hdb.TradingDay(day=d, segment="NSE_EQ", kind="normal", source="test"))
        db.add(_inst(token, "EQ", f"{symbol}-EQ", symbol, 1))
        if first:
            db.add(
                _inst(
                    "70001",
                    "CE",
                    f"{symbol}26DEC100CE",
                    symbol,
                    500,
                    date(2026, 12, 29),
                    Decimal(100),
                )
            )
        db.commit()
    return days


def live_quote(redis: object, px: str, token: str = "9001") -> None:
    redis.kv[bus.qkey(token)] = json.dumps({"p": px, "c": "170", "ts": NOW.isoformat()})  # type: ignore[attr-defined]


def account(owner: int, name: str, capital: str = "500000") -> None:
    with Session(get_engine()) as db:
        db.add(
            pm.Account(
                id=f"acc{owner}{name}"[:32],
                owner_user_id=owner,
                name=name,
                kind="manual",
                capital=Decimal(capital),
                currency="INR",
            )
        )
        db.flush()
        db.add(
            pm.Position(
                account_id=f"acc{owner}{name}"[:32],
                token="9001",
                product="CNC",
                qty=0,
                avg_price=Decimal(0),
                realized=Decimal("1234.50"),
                charges=Decimal("40.10"),
                buy_qty=10,
                sell_qty=10,
                buy_value=Decimal(1000),
                sell_value=Decimal("2234.50"),
                updated_at=NOW,
            )
        )
        db.commit()


def news(symbol: str) -> None:
    with Session(get_engine()) as db:
        src = ndb.Source(
            key="t",
            name="T",
            kind="rss",
            url="https://example.com/rss",
            region="IN",
            tier=1,
            interval_s=600,
            enabled=True,
        )
        db.add(src)
        db.flush()
        db.add(
            ndb.Item(
                source_id=src.id,
                external_id="1",
                url="https://example.com/a",
                url_hash="h1",
                title=f"{symbol} wins an order",
                summary="s",
                published_at=NOW - timedelta(hours=3),
                published_estimated=False,
                fetched_at=NOW,
                region="IN",
                tier=1,
                raw_categories=[],
                categories=["corporate"],
                impact="medium",
                impact_reason="order",
                sectors=[],
                symbols=[symbol],
            )
        )
        db.commit()
