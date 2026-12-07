"""Auto paper trader (runs inside the paper-engine process, next to the watcher).

Every ``INTERVAL_S`` and on each ``rec_proposed`` event it:
1. finds users who turned auto paper trading on (Settings → Risk → ``auto_paper``),
2. makes sure their "Nakshatra Auto" paper account exists (₹5,00,000 = the advisor's sizing capital,
   daily loss limit from the user's ``daily_loss_cap_pct``),
3. places each new, still-valid advisor pick as one paper entry with the pick's stop and first
   target as exits (tag ``rec:<id>``, so the journal links outcomes to the pick),
4. follows up: entry filled → done; pick expired while the entry rests → cancel; a DAY entry that
   expired unfilled while the pick is still valid → placed again next session (max 5 tries).

Rules that can skip a pick (reason saved in ``app.auto_trades``): instrument not found, short sale in
delivery (not allowed in cash equity), option structures (only single long options are supported),
user's per-trade risk cap leaves no quantity, max open positions reached.
Only commands to the in-house paper engine are sent; there is no broker trading call anywhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from retcom_market.advisor import db as adb
from retcom_market.md import db as mdb
from sqlalchemy import func, or_, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from retcom.autopaper.models import AutoTrade
from retcom.paper import models as PM
from retcom.paper.service import CMD_STREAM, reply_key
from retcom.prefs.models import UserSettings
from retcom.system import events as E
from retcom.system.health import market_now

log = logging.getLogger("retcom.autopaper")
INTERVAL_S = 30.0
CAPITAL = Decimal(500000)  # = advisor risk.toml capital_inr, so pick quantities fit as sized
ACCOUNT_NAME = "Nakshatra Auto"
MAX_ATTEMPTS = 5
LOOKBACK = timedelta(days=3)
REPLY_TIMEOUT_S = 5
ACTIVE = frozenset({"OPEN", "TRIGGER_PENDING", "PARTIAL", "AMO"})
DERIV_EXCHANGE = {"NSE": "NFO", "BSE": "BFO", "MCX": "MCX"}


def account_id(user_id: int) -> str:
    return f"u{user_id}-auto"


class Sender(Protocol):
    async def send(self, cmd: dict[str, Any]) -> dict[str, Any]: ...


class StreamSender:
    """Same wire protocol as the API bridge (``paper:cmd`` → ``paper:reply:<rid>``), but returns
    the engine's reply body instead of raising HTTP errors."""

    def __init__(self, r: Any) -> None:
        self.r = r

    async def send(self, cmd: dict[str, Any]) -> dict[str, Any]:
        from retcom.paper.commands import Envelope
        from retcom.trading.bridge import _cmd_adapter

        rid = uuid.uuid4().hex
        env = Envelope(rid=rid, cmd=_cmd_adapter.validate_python(cmd))
        await self.r.xadd(CMD_STREAM, {"c": env.model_dump_json()}, maxlen=10_000, approximate=True)
        got = await self.r.blpop([reply_key(rid)], timeout=REPLY_TIMEOUT_S)
        if got is None:
            return {"ok": False, "error": "paper engine did not reply"}
        body = json.loads(got[1])
        return body if isinstance(body, dict) else {"ok": False, "error": "bad reply"}


# ------------------------------------------------------------------ pure helpers
@dataclass(frozen=True)
class Skip:
    reason: str


def _dec(v: Any) -> Decimal | None:
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and d > 0 else None


def product_for(segment: str, timeframe: str) -> str:
    if timeframe == "intraday" or segment == "intraday":
        return "MIS"
    return "CNC" if segment == "delivery" else "NRML"


def scaled_qty(qty: int, lot: int, rec_risk_pct: Decimal, cap_pct: Decimal) -> int:
    """Shrink the pick's quantity (whole lots) if its risk is above the user's per-trade cap."""
    lot = max(1, lot)
    if rec_risk_pct <= cap_pct or rec_risk_pct <= 0:
        return qty
    lots = math.floor(Decimal(qty) * cap_pct / rec_risk_pct / lot)
    return max(0, lots * lot)


def build_order(rec: Any, token: str, cap_pct: Decimal, attempt: int) -> dict[str, Any] | Skip:
    """One paper entry for a pick (``rec`` = advisor Recommendation row)."""
    cand = (rec.record or {}).get("candidate") or {}
    side = str(rec.side).upper()
    if side not in ("BUY", "SELL"):
        return Skip("bad side")
    product = product_for(str(rec.segment), str(rec.timeframe))
    if product == "CNC" and side == "SELL":
        return Skip("short sale in delivery is not allowed")
    if str(rec.segment) == "options":
        mlu = _dec(cand.get("max_loss_per_unit"))
        if side != "BUY" or mlu is None or mlu != Decimal(rec.entry):
            return Skip("option structures are not supported yet (single long options only)")
    qty = scaled_qty(int(rec.quantity), int(rec.lot_size or 1), Decimal(rec.risk_pct), cap_pct)
    if qty <= 0:
        return Skip("your per-trade risk cap leaves no quantity")
    targets = rec.targets or []
    target = _dec(targets[0].get("price")) if targets and isinstance(targets[0], dict) else None
    order: dict[str, Any] = {
        "token": token,
        "side": side,
        "qty": qty,
        "product": product,
        "validity": "DAY",
        "tag": f"rec:{rec.id}"[:40],
        "exits": {"stop": str(rec.stop_loss), **({"target": str(target)} if target else {})},
    }
    if rec.entry_type == "limit":
        order |= {"order_type": "LIMIT", "price": str(rec.entry)}
    else:  # stop / market_on_trigger: enter at market once price trades through the entry
        order |= {"order_type": "SL_M", "trigger": str(rec.entry)}
    return {"order": order, "client_key": f"auto-{rec.id}-{attempt}"[:64]}


def find_token(db: Session, rec: Any) -> str | None:
    """Advisor instrument → ``md.instruments`` token (active rows only)."""
    inst = ((rec.record or {}).get("candidate") or {}).get("instrument") or {}
    sym, exch, seg = str(rec.symbol), str(rec.exchange), str(rec.segment)
    I = mdb.Instrument
    q = select(I.token).where(I.active)
    if seg in ("delivery", "intraday"):
        q = q.where(
            I.exchange == exch, I.kind == "EQ", or_(I.symbol == sym, I.symbol == f"{sym}-EQ")
        )
        q = q.order_by((I.symbol == f"{sym}-EQ").desc())
    else:
        kind = "FUT" if seg == "futures" else inst.get("option_type")
        if kind not in ("FUT", "CE", "PE") or not inst.get("expiry"):
            return None
        q = q.where(
            I.exchange == DERIV_EXCHANGE.get(exch, exch),
            I.kind == kind,
            I.underlying == sym,
            I.expiry == datetime.fromisoformat(str(inst["expiry"])).date(),
        )
        if kind != "FUT":
            strike = _dec(inst.get("strike"))
            if strike is None:
                return None
            q = q.where(I.strike == strike)
    return db.scalars(q.limit(1)).first()


def open_count(db: Session, acct: str) -> int:
    """Distinct instruments with an open position, a holding or a resting auto entry."""
    toks = set(
        db.scalars(
            select(PM.Position.token).where(PM.Position.account_id == acct, PM.Position.qty != 0)
        )
    )
    toks |= set(
        db.scalars(
            select(PM.Holding.token).where(PM.Holding.account_id == acct, PM.Holding.qty > 0)
        )
    )
    toks |= set(
        db.scalars(
            select(PM.Order.token).where(
                PM.Order.account_id == acct,
                PM.Order.status.in_(ACTIVE),
                PM.Order.tag.like("rec:%"),
            )
        )
    )
    return len(toks)


def enabled_users(db: Session) -> list[tuple[int, dict[str, Any]]]:
    out = []
    for row in db.scalars(select(UserSettings)):
        risk = dict(row.risk or {})
        if risk.get("auto_paper") is True:
            out.append((row.user_id, risk))
    return out


# ------------------------------------------------------------------ the loop
class AutoTrader:
    def __init__(
        self,
        engine: Engine,
        r: Any,
        sender: Sender | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.engine, self.r = engine, r
        self.sender: Sender = sender or StreamSender(r)
        self.now = now_fn or (lambda: datetime.now(UTC))

    async def ensure_account(self, uid: int, risk: dict[str, Any]) -> str | None:
        aid = account_id(uid)
        with Session(self.engine) as db:
            acc = db.get(PM.Account, aid)
            if acc is not None:
                return aid if acc.active else None
            db.add(
                PM.Account(
                    id=aid,
                    owner_user_id=uid,
                    name=ACCOUNT_NAME,
                    kind="advisor",
                    capital=CAPITAL,
                    currency="INR",
                    broker_profile="angelone",
                    risk_config={"auto_paper": True},
                    active=True,
                )
            )
            db.commit()
        got = await self.sender.send(
            {"op": "open_account", "account_id": aid, "capital": str(CAPITAL)}
        )
        if not got.get("ok") and "exists" not in str(got.get("error", "")):
            log.warning("auto account open failed for user %s", uid)
            return None
        cap = _dec(risk.get("daily_loss_cap_pct")) or Decimal(2)
        await self.sender.send(
            {
                "op": "limits",
                "account_id": aid,
                "daily_loss_limit": str((CAPITAL * cap / 100).quantize(Decimal("0.01"))),
            }
        )
        return aid

    def _candidates(self, db: Session, uid: int, now: datetime) -> list[Any]:
        done = select(AutoTrade.rec_id).where(AutoTrade.user_id == uid)
        R = adb.Recommendation
        return list(
            db.scalars(
                select(R)
                .where(
                    R.status == "proposed",
                    R.valid_until > now,
                    R.created_at >= now - LOOKBACK,
                    R.id.not_in(done),
                )
                .order_by(R.created_at)
                .limit(50)
            )
        )

    async def _place(
        self, db: Session, row: AutoTrade, rec: Any, aid: str, risk: dict[str, Any], now: datetime
    ) -> None:
        cap = _dec(risk.get("risk_per_trade_pct")) or Decimal(1)
        max_open = int(risk.get("max_open_positions") or 5)
        token = find_token(db, rec)
        if token is None:
            row.status, row.reason = "skipped", "instrument not found in the instrument list"
            return
        if open_count(db, aid) >= max_open:
            row.status, row.reason = "skipped", f"max open positions ({max_open}) reached"
            return
        built = build_order(rec, token, cap, row.attempts + 1)
        if isinstance(built, Skip):
            row.status, row.reason = "skipped", built.reason
            return
        built["order"]["amo"] = not market_now(now).is_live
        row.attempts += 1
        row.qty = int(built["order"]["qty"])
        got = await self.sender.send({"op": "place", "account_id": aid, **built})
        data = got.get("data") or {}
        if not got.get("ok") or data.get("status") == "REJECTED":
            row.status = "failed"
            row.reason = str(data.get("reject_reason") or got.get("error") or "rejected")[:120]
            return
        row.status, row.order_id, row.reason = "placed", str(data.get("order_id"))[:16], ""

    async def _follow_up(
        self, db: Session, uid: int, aid: str, risk: dict[str, Any], now: datetime
    ) -> None:
        rows = db.scalars(
            select(AutoTrade).where(AutoTrade.user_id == uid, AutoTrade.status == "placed")
        ).all()
        for row in rows:
            o = db.get(PM.Order, row.order_id) if row.order_id else None
            rec = db.get(adb.Recommendation, row.rec_id)
            if o is None or rec is None:
                continue
            if o.filled_qty > 0 and o.status not in ACTIVE:
                row.status, row.updated_at = "done", now
            elif o.status in ACTIVE and rec.valid_until <= now:
                await self.sender.send({"op": "cancel", "account_id": aid, "order_id": o.id})
                row.status, row.reason, row.updated_at = "expired", "pick expired unfilled", now
            elif o.status in ("EXPIRED", "CANCELLED") and o.filled_qty == 0:
                if rec.valid_until > now and row.attempts < MAX_ATTEMPTS:
                    await self._place(db, row, rec, aid, risk, now)
                else:
                    row.status, row.reason = "expired", "entry not reached"
                row.updated_at = now
            elif o.status == "REJECTED":
                row.status, row.reason, row.updated_at = (
                    "failed",
                    (o.reject_reason or "")[:120],
                    now,
                )

    async def sweep(self) -> int:
        """One pass over all enabled users. Returns the number of entries placed."""
        now = self.now()
        placed = 0
        with Session(self.engine) as db:
            users = enabled_users(db)
        for uid, risk in users:
            aid = await self.ensure_account(uid, risk)
            if aid is None:
                continue
            with Session(self.engine) as db:
                for rec in self._candidates(db, uid, now):
                    row = AutoTrade(
                        user_id=uid,
                        rec_id=rec.id,
                        account_id=aid,
                        symbol=str(rec.symbol)[:40],
                        side=str(rec.side).upper()[:4],
                        qty=0,
                        status="skipped",
                        reason="",
                        attempts=0,
                        created_at=now,
                        updated_at=now,
                    )
                    await self._place(db, row, rec, aid, risk, now)
                    placed += row.status == "placed"
                    db.add(row)
                    db.commit()
                await self._follow_up(db, uid, aid, risk, now)
                db.commit()
        return placed

    async def run(self, stop: asyncio.Event) -> None:
        ps = self.r.pubsub()
        await ps.subscribe(E.RECS)
        loop = asyncio.get_running_loop()
        try:
            while not stop.is_set():
                try:
                    await self.sweep()
                except Exception as e:  # noqa: BLE001 - isolation: auto trading must never stop the paper engine
                    log.warning("auto paper sweep failed: %s", type(e).__name__)
                deadline = loop.time() + INTERVAL_S
                while not stop.is_set() and (left := deadline - loop.time()) > 0:
                    msg = await ps.get_message(
                        ignore_subscribe_messages=True, timeout=min(left, 1.0)
                    )
                    if msg and msg.get("type") == "message" and b"rec_proposed" in _raw(msg):
                        await asyncio.sleep(2)  # let the advisor's transaction commit first
                        break
                    if not msg:
                        await asyncio.sleep(0)
        finally:
            with contextlib.suppress(Exception):
                await ps.aclose()


def _raw(msg: dict[str, Any]) -> bytes:
    d = msg.get("data")
    return d if isinstance(d, bytes) else str(d).encode()


def summary(rows: Sequence[AutoTrade]) -> list[dict[str, Any]]:
    return [
        {
            "rec_id": r.rec_id,
            "symbol": r.symbol,
            "side": r.side,
            "qty": r.qty,
            "status": r.status,
            "reason": r.reason,
            "order_id": r.order_id,
            "attempts": r.attempts,
            "created_at": r.created_at.isoformat(),
            "updated_at": r.updated_at.isoformat(),
        }
        for r in rows
    ]


def counts(db: Session, uid: int) -> dict[str, int]:
    rows = db.execute(
        select(AutoTrade.status, func.count())
        .where(AutoTrade.user_id == uid)
        .group_by(AutoTrade.status)
    ).all()
    return {str(s): int(n) for s, n in rows}
