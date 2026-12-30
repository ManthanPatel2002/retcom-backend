"""Paper engine core: command handling + daily clock around ``retcom_market.sim.Engine``.
No I/O here (the service does Redis/DB), so everything is unit-testable and deterministic.

Daily clock (IST), on trading days:
- 08:55  start of day: T+1 settlement, day-start equity, kill switches reset; MCX pre-tender close.
- every tick: AMO release, MIS square-off, day-order expiry, RMS (``Engine.on_time``).
- 23:58  expiry settlement for contracts expiring today (settle price = last underlying price;
         [Uncertain] the exchange uses a final settlement price / RBI reference rate - see notes),
         then EOD futures MTM.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from retcom_market.sim.engine import AccountLimits, Engine, Event, OrderError
from retcom_market.sim.rules import IST, SimRules
from retcom_market.sim.settlement import force_close_before_tender, settle_expiry
from retcom_market.sim.types import Exchange, Instrument, Kind, Order, Product, Quote

from retcom.paper import commands as C
from retcom.paper.contracts import plain

log = logging.getLogger(__name__)

SOD = time(8, 55)
EOD = time(23, 58)
InstrumentLoader = Callable[[Iterable[str]], list[Instrument]]


class CommandError(Exception):
    """User-facing, safe message."""


def _order_error(o: Order, e: Exception) -> None:
    """The engine stops this one order; the account id stays out of the log."""
    log.error("order %s stopped by an internal error", o.id, exc_info=e)


@dataclass
class Clock:
    sod_done: date | None = None
    eod_done: date | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "sod": self.sod_done.isoformat() if self.sod_done else None,
            "eod": self.eod_done.isoformat() if self.eod_done else None,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Clock:
        return cls(
            date.fromisoformat(d["sod"]) if d.get("sod") else None,
            date.fromisoformat(d["eod"]) if d.get("eod") else None,
        )


@dataclass
class PaperCore:
    rules: SimRules
    loader: InstrumentLoader
    engine: Engine = field(init=False)
    clock: Clock = field(default_factory=Clock)
    dirty: set[str] = field(default_factory=set)
    events: list[Event] = field(default_factory=list)
    unloaded_quotes: dict[str, Quote] = field(default_factory=dict)  # <= subscription budget

    def __post_init__(self) -> None:
        self.engine = Engine(self.rules, on_order_error=_order_error)

    # ------------------------------------------------------------------ instruments
    def ensure_instruments(self, tokens: Iterable[str]) -> None:
        missing = {t for t in tokens if t not in self.engine.instruments}
        if not missing:
            return
        loaded = self.loader(missing)
        unders = (
            {i.underlying_token for i in loaded if i.underlying_token}
            - set(self.engine.instruments)
            - missing
        )
        if unders:
            loaded += self.loader(unders)
        for inst in loaded:
            self.engine.add_instrument(inst)
            q = self.unloaded_quotes.pop(inst.token, None)
            if q is not None:
                self.engine.quotes[inst.token] = q

    def tokens_in_use(self) -> set[str]:
        e = self.engine
        toks = {o.token for o in e.orders.values() if not o.status.is_final}
        for acc in e.accounts.values():
            toks |= {t for (t, _), p in acc.positions.items() if p.qty}
            toks |= {t for t, h in acc.holdings.items() if h.qty}
        toks |= {g.token for g in e.gtts.values() if g.status == "ACTIVE"}
        under = {e.instruments[t].underlying_token for t in toks if t in e.instruments}
        return toks | {u for u in under if u}

    # ------------------------------------------------------------------ commands
    def _account(self, account_id: str) -> None:
        if account_id not in self.engine.accounts:
            raise CommandError("unknown account")

    def _own_order(self, account_id: str, order_id: str) -> Order:
        o = self.engine.orders.get(order_id)
        if o is None or o.account_id != account_id:  # never reveal other accounts' orders
            raise CommandError("order not found")
        return o

    def apply(self, cmd: Any, now: datetime) -> dict[str, Any]:
        """Run one validated command. Returns a JSON-safe reply; raises CommandError."""
        try:
            return self._apply(cmd, now)
        except OrderError as e:
            raise CommandError(str(e)) from e
        finally:
            self._collect()

    def _apply(self, cmd: Any, now: datetime) -> dict[str, Any]:
        e = self.engine
        if isinstance(cmd, C.OpenAccount):
            if cmd.account_id in e.accounts:
                raise CommandError("account exists")
            e.open_account(cmd.account_id, cmd.capital, now)
            return {"account_id": cmd.account_id}
        self._account(cmd.account_id)
        if isinstance(cmd, C.PlaceOrder):
            self.ensure_instruments([cmd.order.token])
            if cmd.order.token not in e.instruments:
                raise CommandError("unknown instrument")
            o = e.place(cmd.order.to_request(cmd.account_id, cmd.client_key), now)
            return order_reply(o)
        if isinstance(cmd, C.ModifyOrder):
            self._own_order(cmd.account_id, cmd.order_id)
            return order_reply(
                e.modify(cmd.order_id, now, price=cmd.price, trigger=cmd.trigger, qty=cmd.qty)
            )
        if isinstance(cmd, C.CancelOrder):
            o = self._own_order(cmd.account_id, cmd.order_id)
            if o.status.is_final:
                raise CommandError("order is not open")
            return order_reply(e.cancel(cmd.order_id, now))
        if isinstance(cmd, C.CancelAll):
            return {"cancelled": e.cancel_all(cmd.account_id, now)}
        if isinstance(cmd, C.PlaceBasket):
            self.ensure_instruments([o.token for o in cmd.orders])
            if any(o.token not in e.instruments for o in cmd.orders):
                raise CommandError("unknown instrument")
            reqs = [o.to_request(cmd.account_id, None) for o in cmd.orders]
            return {"orders": [order_reply(o) for o in e.place_basket(reqs, now, cmd.combined)]}
        if isinstance(cmd, C.CreateGtt):
            self.ensure_instruments([cmd.token])
            legs = [(leg.trigger, leg.order.to_request(cmd.account_id, None)) for leg in cmd.legs]
            new = e.create_gtt(cmd.account_id, cmd.token, legs, now, now + timedelta(days=cmd.days))
            return {"gtt_id": new.id, "status": new.status}
        if isinstance(cmd, C.CancelGtt):
            g = e.gtts.get(cmd.gtt_id)
            if g is None or g.account_id != cmd.account_id:
                raise CommandError("GTT not found")
            e.cancel_gtt(cmd.gtt_id, now)
            return {"gtt_id": g.id, "status": g.status}
        if isinstance(cmd, C.ClosePosition):
            acc = e.accounts[cmd.account_id]
            if cmd.product is Product.CNC:
                h = acc.holdings.get(cmd.token)
                has = h is not None and h.qty > 0
            else:
                p = acc.positions.get((cmd.token, cmd.product))
                has = p is not None and p.qty != 0
            if not has:
                raise CommandError("no open position")
            closing = e.close_position(cmd.account_id, cmd.token, cmd.product, now)
            return order_reply(closing) if closing is not None else {"closed": True}
        if isinstance(cmd, C.AddFunds):
            from retcom_market.sim.account import Entry

            e.post_cash(cmd.account_id, now, Entry.DEPOSIT, cmd.amount, "virtual funds added")
            return {"cash": str(e.accounts[cmd.account_id].cash)}
        if isinstance(cmd, C.SetLimits):
            # Change only what was sent. The rest stays, also a daily loss limit that was hit.
            sent = {k: getattr(cmd, k) for k in cmd.model_fields_set - {"op", "account_id"}}
            old = e.limits.get(cmd.account_id, AccountLimits())
            e.limits[cmd.account_id] = replace(old, **sent)
            self.dirty.add(cmd.account_id)
            return {"ok": True}
        raise CommandError("unsupported command")

    # ------------------------------------------------------------------ market + clock
    def on_quote(self, q: Quote, now: datetime) -> None:
        if q.token in self.engine.instruments:
            self.engine.on_quote(q, now)
            self._collect()
        elif len(self.unloaded_quotes) < 5000 or q.token in self.unloaded_quotes:
            self.unloaded_quotes[q.token] = q

    def on_time(self, now: datetime) -> None:
        day = now.astimezone(IST).date()
        local = now.astimezone(IST).time()
        trading = any(self.rules.is_trading_day(x, day) for x in (Exchange.NSE, Exchange.MCX))
        if trading and local >= SOD and self.clock.sod_done != day:
            self.engine.start_of_day(now)
            force_close_before_tender(self.engine, day, now)
            self.clock.sod_done = day
            self.dirty |= set(self.engine.accounts)
        self.engine.on_time(now)
        if trading and local >= EOD and self.clock.eod_done != day:
            self._settle_and_close(day, now)
            self.clock.eod_done = day
            self.dirty |= set(self.engine.accounts)
        self._collect()

    def _settle_and_close(self, day: date, now: datetime) -> None:
        e = self.engine
        expiring = [i for i in e.instruments.values() if i.expiry == day and i.is_derivative]
        if expiring:
            finals: dict[str, Decimal] = {}
            devolve: dict[str, str] = {}
            for i in expiring:
                px = e.underlying_price(i)
                if px is not None:
                    finals[i.underlying] = px
                if (
                    i.exchange is Exchange.MCX
                    and i.kind in (Kind.CE, Kind.PE)
                    and i.underlying_token
                ):
                    devolve[i.token] = i.underlying_token
            settle_expiry(e, day, now, finals, devolve)
        e.end_of_day(now)

    def _collect(self) -> None:
        evs = self.engine.drain_events()
        self.events.extend(evs)
        self.dirty |= {ev.account_id for ev in evs if ev.account_id}

    def drain(self) -> tuple[list[Event], set[str]]:
        evs, dirty = self.events, self.dirty
        self.events, self.dirty = [], set()
        return evs, dirty


def funds(core: PaperCore, account_id: str) -> dict[str, str]:
    """Live funds view (strings for exact decimals)."""
    e = core.engine
    acc = e.accounts[account_id]
    equity = e.equity(account_id)
    start = e._day_start_equity.get(account_id, equity)
    lim = e.limits.get(account_id)
    return {
        "schema_version": "paper-funds.v1",  # retcom/paper/contracts.py
        "stale": "0",
        "currency": acc.currency,
        "cash": plain(acc.cash),
        "margin_used": plain(acc.margin_used),
        "available": plain(e.available(account_id)),
        "equity": plain(equity),
        "day_pnl": plain(equity - start),
        "kill_switch": "1" if lim and lim.kill_switch else "0",
        # daily loss limit hit this session: new entries blocked, exits allowed (engine RMS)
        "daily_loss_breached": "1" if lim and lim.loss_breached_at is not None else "0",
    }


def order_reply(o: Order) -> dict[str, Any]:
    return {
        "order_id": o.id,
        "status": o.status.value,
        "filled_qty": o.filled_qty,
        "avg_price": str(o.avg_price),
        "reject_reason": o.reject_reason,
    }
