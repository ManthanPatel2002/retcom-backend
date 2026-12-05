from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from retcom_market.md import db as mdb
from retcom_market.md.candles import MinuteBar
from retcom_market.news import db as ndb
from sqlalchemy import text
from sqlalchemy.orm import Session

from retcom.db import get_engine
from retcom.market import candles as C

from .conftest import FakeRedis, login, make_user

IST_0915 = datetime(2026, 12, 4, 3, 45, tzinfo=UTC)  # 09:15 IST


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    yield
    with get_engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE md.candles_1m, md.candles_1d, news.items, news.sources, "
                "advisor.strategy_versions RESTART IDENTITY CASCADE"
            )
        )


def mb(ts: datetime, px: str, vol: int = 100) -> MinuteBar:
    p = Decimal(px)
    return MinuteBar("1", ts, p, p + 1, p - 1, p, vol, 0, 1)


def test_roll_sessions_does_not_span_days() -> None:
    day1 = [mb(IST_0915 + timedelta(minutes=i), "100") for i in range(10)]
    day2 = [mb(IST_0915 + timedelta(days=3, minutes=i), "200") for i in range(4)]
    out = C.roll_sessions(day1 + day2, 5)
    assert [b.ts for b in out] == [
        IST_0915,
        IST_0915 + timedelta(minutes=5),
        IST_0915 + timedelta(days=3),
    ]
    assert out[0].volume == 500 and out[2].volume == 400 and out[2].close == Decimal(200)


def test_indicators_warmup_and_bad_bar() -> None:
    bars = [mb(IST_0915 + timedelta(minutes=i), str(100 + i)) for i in range(25)]
    bad = MinuteBar(
        "1",
        IST_0915 + timedelta(minutes=25),
        Decimal(5),
        Decimal(4),
        Decimal(6),
        Decimal(5),
        1,
        0,
        1,
    )
    ind = C.indicators([*bars, bad], intraday=True)
    assert ind["ema20"][18] is None and ind["ema20"][19] is not None
    assert ind["ema20"][25] is None  # impossible OHLC is skipped, not plotted
    assert ind["vwap"][0] == "100.0000"
    assert len(ind["rsi14"]) == 26 and "vwap" not in C.indicators(bars, intraday=False)


def test_candles_endpoint(api: TestClient) -> None:
    assert api.get("/api/v1/market/candles/1").status_code == 401
    make_user()
    login(api)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    rows = [
        {
            "token": "1",
            "ts": now - timedelta(minutes=30 - i),
            "open": Decimal(100),
            "high": Decimal(101),
            "low": Decimal(99),
            "close": Decimal(100),
            "volume": 10,
            "oi": 0,
            "source": "live",
            "exchange": "NSE",
        }
        for i in range(30)
    ]
    with get_engine().begin() as c:
        c.execute(mdb.Candle1m.__table__.insert(), rows)
    body = api.get("/api/v1/market/candles/1?tf=1m&days=1").json()
    assert body["tf"] == "1m" and len(body["bars"]) == 30 and body["last_ts"]
    assert set(body["indicators"]) == {"ema20", "ema50", "rsi14", "adx14", "vwap"}
    assert api.get("/api/v1/market/candles/1?tf=2m").status_code == 422
    assert api.get("/api/v1/market/candles/abc").status_code == 422


def test_news_endpoint(api: TestClient) -> None:
    make_user()
    login(api)
    now = datetime.now(UTC)
    with Session(get_engine()) as s:
        src = ndb.Source(
            key="rbi",
            name="RBI",
            kind="rss",
            url="https://rbi.org.in/x",
            region="IN",
            tier=1,
            interval_s=600,
            enabled=True,
        )
        s.add(src)
        s.flush()
        for i, (title, url, impact) in enumerate(
            [
                ("Repo unchanged", "https://rbi.org.in/a", "high"),
                ("Old", "javascript:alert(1)", "low"),
            ]
        ):
            s.add(
                ndb.Item(
                    source_id=src.id,
                    external_id=str(i),
                    url=url,
                    url_hash=f"h{i}",
                    title=title,
                    summary="s",
                    published_at=now - timedelta(minutes=i),
                    published_estimated=False,
                    fetched_at=now,
                    region="IN",
                    tier=1,
                    raw_categories=[],
                    categories=["policy"],
                    impact=impact,
                    impact_reason="rbi",
                    sectors=["banking"],
                    symbols=["HDFCBANK"],
                )
            )
        s.commit()
    items = api.get("/api/v1/news?limit=5").json()["items"]
    assert [i["title"] for i in items] == ["Repo unchanged", "Old"]
    assert items[1]["url"] is None  # only https links are passed to the UI
    assert len(api.get("/api/v1/news?impact=high").json()["items"]) == 1
    assert len(api.get("/api/v1/news?symbol=hdfcbank").json()["items"]) == 2
    assert api.get("/api/v1/news?symbol=bad;drop").status_code == 422
    assert api.get("/api/v1/news/calendar").json() == {"items": []}


def test_broker_holdings_read_only_cache(api: TestClient, redis: FakeRedis) -> None:
    make_user()
    login(api)
    assert api.get("/api/v1/broker/holdings").json()["status"] == "not_available"
    redis.kv["md:holdings"] = json.dumps({"total_value": "1248620.00", "day_change": "18240.00"})
    body = api.get("/api/v1/broker/holdings").json()
    assert body == {"status": "ok", "total_value": "1248620.00", "day_change": "18240.00"}


def test_leaderboard_keeps_losers(api: TestClient) -> None:
    make_user()
    login(api)
    with Session(get_engine()) as s:
        s.add(
            adb.StrategyVersion(
                strategy_id="s1_pullback",
                version=2,
                status="active",
                params={},
                metrics={"out_of_sample": {"profit_factor": "0.8"}, "passed_backtest_gates": False},
            )
        )
        s.add(
            adb.StrategyVersion(strategy_id="s2_breakout", version=1, status="retired", params={})
        )
        s.commit()
    items = api.get("/api/v1/strategies/leaderboard").json()["items"]
    assert [i["strategy_id"] for i in items] == ["s1_pullback"]
    assert items[0]["backtest_oos"]["profit_factor"] == "0.8" and items[0]["paper"] is None
