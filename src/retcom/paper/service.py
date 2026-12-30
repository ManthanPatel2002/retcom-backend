"""paper-engine service (single writer for ``paper.*``).

Loop (one asyncio task, so state changes are serialised):
  read up to 500 ticks from ``md:ticks`` + commands from ``paper:cmd`` -> apply -> clock tick ->
  persist (one DB transaction) -> publish events to ``paper:ev:<account>`` -> reply to commands.
Commands older than ``CMD_MAX_AGE_S`` (e.g. sent while the engine was down) are rejected, never
replayed late. The engine asks md-service for every token it needs at priority 0.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time as _time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import ValidationError
from retcom_market.md import bus
from retcom_market.md import store as md_store
from retcom_market.md.instruments import WS_EXCHANGE_TYPE
from retcom_market.md.subs import SubRequest
from retcom_market.md.ws import SNAP
from retcom_market.sim import events as paper_events
from retcom_market.sim import snapshot
from retcom_market.sim.engine import Event
from retcom_market.sim.rules import load_rules
from sqlalchemy import Engine

from retcom.paper import persist
from retcom.paper.commands import Envelope
from retcom.paper.core import Clock, CommandError, PaperCore, funds

log = logging.getLogger(__name__)

CMD_STREAM = "paper:cmd"
REPLY_TIMEOUT_S = 5  # how long the API and the auto trader wait for a reply
# Shorter than the wait: a command the caller has given up on is never executed afterwards.
CMD_MAX_AGE_S = REPLY_TIMEOUT_S - 1
EXPIRED = "The paper engine was busy, so nothing was done. Try again."
COMMAND_FAILED = "The request could not be completed. Check your orders before you try again."
TICK_BATCH = 500
WANT_CLIENT = "paper-engine"


def reply_key(rid: str) -> str:
    return f"paper:reply:{rid}"


def event_channel(account_id: str) -> str:
    return f"paper:ev:{account_id}"


def funds_key(account_id: str) -> str:
    return f"paper:funds:{account_id}"


def event_json(ev: Event) -> str | None:
    """Contract paper-event.v1 (stock-market sim/events.py, the one authority). An event that
    breaks it is logged by kind and error count and not published (never crashes the engine;
    the state change itself was already persisted)."""
    try:
        return paper_events.to_wire(ev)
    except ValidationError as e:
        log.warning("paper event %r not published: %d contract errors", ev.kind, e.error_count())
        return None


@dataclass
class PaperService:
    db: Engine
    redis: Any
    core: PaperCore = field(init=False)
    tick_id: str = "$"
    cmd_id: str = "$"
    now_fn: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    wall_fn: Callable[[], float] = _time.time
    _funds_at: float = 0.0
    _last_want: list[SubRequest] | None = None

    def __post_init__(self) -> None:
        self.core = PaperCore(load_rules(), self._load)

    def _load(self, tokens: Iterable[str]) -> list[Any]:
        return md_store.load_instruments(self.db, tokens=list(tokens))

    # ------------------------------------------------------------------ startup
    def warm_start(self) -> None:
        state = persist.load_state(self.db)
        if not state:
            return
        snap = state["engine"]
        toks = {o["token"] for o in snap["orders"]} | {g["token"] for g in snap["gtts"]}
        for a in snap["accounts"]:
            toks |= {p["token"] for p in a["positions"]} | {h["token"] for h in a["holdings"]}
        self.core.ensure_instruments(toks)
        snapshot.restore(self.core.engine, snap)
        self.core.clock = Clock.from_dict(state.get("clock", {}))
        self.cmd_id = str(state.get("cmd_id", "$"))
        log.info(
            "warm start: %d accounts, %d orders",
            len(self.core.engine.accounts),
            len(self.core.engine.orders),
        )

    # ------------------------------------------------------------------ one iteration
    async def step(self, block_ms: int = 200) -> int:
        streams = {bus.TICKS: self.tick_id, CMD_STREAM: self.cmd_id}
        resp = await self.redis.xread(streams, count=TICK_BATCH, block=block_ms) or []
        now = self.now_fn()
        replies: list[tuple[str, dict[str, Any]]] = []
        n = 0
        for stream, entries in resp:
            name = stream.decode() if isinstance(stream, bytes) else str(stream)
            for entry_id, fields in entries:
                eid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
                if name == bus.TICKS:
                    self.tick_id = eid
                    self._on_tick(fields, now)
                else:
                    self.cmd_id = eid
                    replies.append(self._on_cmd(eid, fields, now))
                n += 1
        self.core.on_time(now)
        events, dirty = self.core.drain()
        if events or dirty or replies:
            extra = {"clock": self.core.clock.to_dict(), "cmd_id": self.cmd_id}
            keep = now - timedelta(days=1)
            await asyncio.to_thread(
                persist.write, self.db, self.core.engine, events, dirty, extra, now, keep
            )
        if events or replies:
            pipe = self.redis.pipeline(transaction=False)
            for ev in events:
                wire = event_json(ev)
                if wire is not None:
                    pipe.publish(event_channel(ev.account_id), wire)
            for rid, body in replies:
                if rid:
                    pipe.rpush(reply_key(rid), json.dumps(body, default=str))
                    pipe.expire(reply_key(rid), 60)
            await pipe.execute()
        await self._publish_funds()
        await self._update_want()
        return n

    async def _publish_funds(self) -> None:
        wall = self.wall_fn()
        if wall - self._funds_at < 1.0 or not self.core.engine.accounts:
            return
        self._funds_at = wall
        pipe = self.redis.pipeline(transaction=False)
        for aid in self.core.engine.accounts:
            pipe.set(funds_key(aid), json.dumps(funds(self.core, aid)), ex=3600)
        await pipe.execute()

    def _on_tick(self, fields: dict[Any, Any], now: datetime) -> None:
        raw = fields.get("t") or fields.get(b"t")
        if raw is None:
            return
        try:
            t = bus.tick_from_json(raw)
        except (ValueError, KeyError, TypeError):
            return
        self.core.on_quote(t.to_quote(), now)

    def _on_cmd(
        self, eid: str, fields: dict[Any, Any], now: datetime
    ) -> tuple[str, dict[str, Any]]:
        raw = fields.get("c") or fields.get(b"c")
        try:
            env = Envelope.model_validate_json(raw or b"")
        except ValidationError:
            return "", {}
        age_s = self.wall_fn() - int(eid.split("-")[0]) / 1000
        if age_s > CMD_MAX_AGE_S:
            return env.rid, {"ok": False, "error": EXPIRED}
        try:
            return env.rid, {"ok": True, "data": self.core.apply(env.cmd, now)}
        except CommandError as e:
            return env.rid, {"ok": False, "error": str(e)[:200]}
        except Exception:  # one bad request must not stop the step for every other account
            log.exception("paper command %s failed", type(env.cmd).__name__)
            return env.rid, {"ok": False, "error": COMMAND_FAILED}

    async def _update_want(self) -> None:
        e = self.core.engine
        want = sorted(
            (
                SubRequest(t, WS_EXCHANGE_TYPE[e.instruments[t].exchange], SNAP, 0)
                for t in self.core.tokens_in_use()
                if t in e.instruments
            ),
            key=lambda r: r.token,
        )
        if want != self._last_want:
            await self.redis.hset(bus.WANT, mapping={WANT_CLIENT: bus.want_to_json(want)})
            self._last_want = want

    async def run(self, stop: asyncio.Event) -> None:
        self.warm_start()
        while not stop.is_set():
            try:
                await self.step()
            except Exception:  # keep the engine alive; details go to the server log only
                log.exception("paper engine step failed")
                await asyncio.sleep(1)
