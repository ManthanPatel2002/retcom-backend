from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retcom_market.md import bus
from retcom_market.md import db as mdb
from sqlalchemy import text
from sqlalchemy.orm import Session

from retcom.auth.service import create_user
from retcom.db import get_engine
from retcom.trading.bridge import get_bridge, get_redis

PASSWORD = "Correct-Horse-9-battery"


class FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.ttls: dict[str, int] = {}
        self.published: list[tuple[str, str]] = []

    async def get(self, k: str) -> str | None:
        return self.kv.get(k)

    async def mget(self, keys: list[str]) -> list[str | None]:
        return [self.kv.get(k) for k in keys]

    async def hset(self, name: str, mapping: dict[str, str]) -> None:
        self.hashes.setdefault(name, {}).update(mapping)

    async def hgetall(self, name: str) -> dict[str, str]:
        return dict(self.hashes.get(name, {}))

    async def incr(self, k: str) -> int:
        n = int(self.kv.get(k, "0")) + 1
        self.kv[k] = str(n)
        return n

    async def expire(self, k: str, s: int) -> bool:
        self.ttls[k] = s
        return True

    async def ttl(self, k: str) -> int:
        return self.ttls.get(k, -2) if k in self.kv else -2

    async def set(self, k: str, v: str, nx: bool = False, ex: int | None = None) -> bool:
        if nx and k in self.kv:
            return False
        self.kv[k] = v
        if ex is not None:
            self.ttls[k] = ex
        return True

    async def publish(self, ch: str, msg: str) -> int:
        self.published.append((ch, msg))
        return 0


class FakeBridge:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, cmd: dict[str, Any]) -> dict[str, Any]:
        self.sent.append(cmd)
        return {"ok": True, "op": cmd["op"]}


@pytest.fixture(scope="session", autouse=True)
def md_tables(migrated_db: None) -> Iterator[None]:
    eng = get_engine()
    with eng.begin() as c:
        c.execute(text("CREATE SCHEMA IF NOT EXISTS md"))
    mdb.metadata.create_all(eng)
    from retcom_market.advisor import db as adb
    from retcom_market.news import db as ndb

    with eng.begin() as c:
        c.execute(text("CREATE SCHEMA IF NOT EXISTS advisor"))
        c.execute(text("CREATE SCHEMA IF NOT EXISTS news"))
    adb.metadata.create_all(eng)
    ndb.metadata.create_all(eng)
    yield


@pytest.fixture(autouse=True)
def clean_v1() -> Iterator[None]:
    yield
    with get_engine().begin() as c:
        c.execute(
            text(
                "TRUNCATE app.users, app.refresh_tokens, app.login_attempts, app.audit_log, "
                "paper.watchlist_items, paper.watchlists, paper.order_events, paper.fills, "
                "paper.ledger_entries, paper.positions, paper.holdings, paper.alerts, "
                "paper.engine_state, paper.orders, paper.accounts, md.instruments RESTART IDENTITY "
                "CASCADE"
            )
        )


@pytest.fixture
def redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def bridge() -> FakeBridge:
    return FakeBridge()


@pytest.fixture
def api(app: Any, redis: FakeRedis, bridge: FakeBridge) -> Iterator[TestClient]:
    async def _r() -> Any:
        yield redis

    async def _b() -> Any:
        return bridge

    app.dependency_overrides[get_redis] = _r
    app.dependency_overrides[get_bridge] = _b
    with TestClient(app) as c:
        yield c


def make_user(email: str = "alice@example.com") -> int:
    with Session(get_engine()) as db:
        return create_user(db, email, PASSWORD, "Alice").id


def login(c: TestClient, email: str = "alice@example.com") -> dict[str, str]:
    r = c.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"X-CSRF-Token": c.cookies["rc_csrf"]}


def seed_instruments() -> None:
    now = datetime.now(UTC)
    rows = [
        {
            "token": "2885",
            "exchange": "NSE",
            "kind": "EQ",
            "symbol": "RELIANCE-EQ",
            "underlying": "RELIANCE",
            "name": "RELIANCE",
            "lot_size": 1,
            "tick_size": Decimal("0.05"),
            "expiry": None,
            "strike": None,
            "multiplier": Decimal(1),
            "settlement": "none",
            "underlying_token": None,
            "is_index_underlying": False,
            "active": True,
            "updated_at": now,
        },
        {
            "token": "26000",
            "exchange": "NSE",
            "kind": "IDX",
            "symbol": "Nifty 50",
            "underlying": "NIFTY",
            "name": "NIFTY",
            "lot_size": 1,
            "tick_size": Decimal("0.05"),
            "expiry": None,
            "strike": None,
            "multiplier": Decimal(1),
            "settlement": "none",
            "underlying_token": None,
            "is_index_underlying": False,
            "active": True,
            "updated_at": now,
        },
    ]
    exp = date.today() + timedelta(days=30)
    for k, strike in enumerate((25600, 25700, 25800)):
        for kind in ("CE", "PE"):
            rows.append(
                {
                    "token": f"4{k}{0 if kind == 'CE' else 1}00",
                    "exchange": "NFO",
                    "kind": kind,
                    "symbol": f"NIFTY{strike}{kind}",
                    "underlying": "NIFTY",
                    "name": "NIFTY",
                    "lot_size": 65,
                    "tick_size": Decimal("0.05"),
                    "expiry": exp,
                    "strike": Decimal(strike),
                    "multiplier": Decimal(1),
                    "settlement": "cash",
                    "underlying_token": "26000",
                    "is_index_underlying": True,
                    "active": True,
                    "updated_at": now,
                }
            )
    with get_engine().begin() as c:
        c.execute(mdb.Instrument.__table__.insert(), rows)


def quote_json(tok: str, px: str) -> str:
    from retcom_market.md.ws import SNAP, Tick
    from retcom_market.sim.types import Level

    p = Decimal(px)
    return bus.tick_to_json(
        Tick(
            mode=SNAP,
            exchange_type=2,
            token=tok,
            seq=1,
            exch_ts=datetime.now(UTC),
            ltp=p,
            bids=(Level(p - Decimal("0.05"), 65),),
            asks=(Level(p + Decimal("0.05"), 65),),
        )
    )


__all__ = ["json"]
