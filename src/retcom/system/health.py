"""Pure helpers for system health: market phase + feed state. No I/O here (tested directly)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, Literal

from retcom_market.sim.clock import MarketStatus, market_status
from retcom_market.sim.rules import SimRules, load_rules

FeedState = Literal["live", "replay", "stale", "idle", "down"]
TICK_STALE_S = 10  # no tick for this long while the market is live = stale
STATUS_STALE_S = 30  # md-service writes its status every second; older = service down


@lru_cache
def rules() -> SimRules:
    return load_rules()


def market_now(now: datetime | None = None) -> MarketStatus:
    return market_status(rules(), now or datetime.now(UTC))


def market_out(s: MarketStatus) -> dict[str, Any]:
    return {
        "phase": s.phase.value,
        "is_live": s.is_live,
        "trading_day": s.trading_day,
        "next_open": s.next_open.isoformat(),
        "last_close": s.last_close.isoformat(),
        "holiday_list_verified": s.holiday_list_verified,
        "server_time": s.now.isoformat(),
    }


@dataclass(frozen=True, slots=True)
class Feed:
    state: FeedState
    connected: int
    subscribed: int
    last_tick: datetime | None
    updated: datetime | None
    source: str


def _ts(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(v)
    except ValueError:
        return None
    return d if d.tzinfo is not None else None


def _int(v: str | None) -> int:
    try:
        return max(int(v or 0), 0)
    except ValueError:
        return 0


def feed_state(raw: dict[str, str], market_live: bool, now: datetime) -> Feed:
    """Classify the md-service status hash (``md:status``)."""
    updated = _ts(raw.get("updated"))
    last_tick = _ts(raw.get("last_tick"))
    connected = _int(raw.get("connected"))
    source = raw.get("source") or "live"
    if source not in ("live", "replay"):
        source = "live"
    if updated is None or (now - updated).total_seconds() > STATUS_STALE_S:
        state: FeedState = "down"
    elif source == "replay":
        state = "replay"
    elif connected == 0:
        state = "down" if market_live else "idle"
    elif not market_live:
        state = "idle"
    elif last_tick is None or (now - last_tick).total_seconds() > TICK_STALE_S:
        state = "stale"
    else:
        state = "live"
    return Feed(state, connected, _int(raw.get("subscribed")), last_tick, updated, source)


def feed_out(f: Feed) -> dict[str, Any]:
    return {
        "state": f.state,
        "source": f.source,
        "connected": f.connected,
        "subscribed": f.subscribed,
        "last_tick": f.last_tick.isoformat() if f.last_tick else None,
        "updated": f.updated.isoformat() if f.updated else None,
    }
