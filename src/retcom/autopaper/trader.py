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
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from retcom_market.advisor import db as adb
from retcom_market.md import db as mdb
from sqlalchemy import func, or_, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from retcom.autopaper.models import AutoTrade
from retcom.paper import models as PM
from retcom.paper.service import CMD_STREAM, REPLY_TIMEOUT_S, reply_key
from retcom.prefs.models import UserSettings
from retcom.system import events as E
from retcom.system.health import market_now

log = logging.getLogger("retcom.autopaper")
INTERVAL_S = 30.0
IST = ZoneInfo("Asia/Kolkata")
CAPITAL = Decimal(500000)  # = advisor risk.toml capital_inr, so pick quantities fit as sized
ACCOUNT_NAME = "Nakshatra Auto"
MAX_ATTEMPTS = 5
LOOKBACK = timedelta(days=3)
ACTIVE = frozenset({"OPEN", "TRIGGER_PENDING", "PARTIAL", "AMO"})
DERIV_EXCHANGE = {"NSE": "NFO", "BSE": "BFO", "MCX": "MCX"}


# One paper account per 5-style strategy (strategies/PLAN-5-STYLES.md P5); everything else
# (the advisor's own setups) trades in the shared "Nakshatra Auto" account.
STRATEGY_ACCOUNTS = {
    "swing_ft": ("swing", "Auto · Swing"),
    "longterm_ft": ("lt", "Auto · Long term"),
    "intraday_news": ("idn", "Auto · Intraday news"),
    "options_intraday": ("opi", "Auto · Options intraday"),
    "options_weekly": ("opw", "Auto · Options weekly"),
}
# Agent books (multi-agent advisor): every risk-passed candidate of a trader agent, published or
# not, trades in that agent's own paper sub-account, so each agent is judged on all its ideas.
AGENT_ACCOUNTS = {
    "news-trader": ("nw", "Agent · News"),
    "fundamental-trader": ("fd", "Agent · Fundamental"),
    "technical-trader": ("tc", "Agent · Technical"),
    "fundtech-trader": ("ft", "Agent · Fund+Tech"),
    "option-trader": ("op", "Agent · Options"),
}
BASKET_EXIT = time(15, 10)  # option baskets are squared off on expiry day at this IST time


# Validated (approved-strategy) picks trade in their own accounts, ``…-v``, never mixed with the
# unvalidated (paper-status) picks, whose results must not look like validated performance (M1).
VALIDATED_SUFFIX = "-v"


def rec_validation(rec: Any) -> str:
    """'validated' only when the advisor recorded the pick's strategy version as approved at
    publish time (record.computed.lifecycle); anything else, including old picks, is unvalidated."""
    lc = (((getattr(rec, "record", None) or {}).get("computed") or {}).get("lifecycle")) or {}
    return "validated" if lc.get("validation") == "validated" else "unvalidated"


def account_id(
    user_id: int, strategy_id: str = "", agent: str = "", validated: bool = False
) -> str:
    sfx = VALIDATED_SUFFIX if validated else ""
    if agent in AGENT_ACCOUNTS:
        return f"u{user_id}-ag-{AGENT_ACCOUNTS[agent][0]}{sfx}"
    code = STRATEGY_ACCOUNTS.get(strategy_id, ("", ""))[0]
    return f"u{user_id}-auto-{code}{sfx}" if code else f"u{user_id}-auto{sfx}"


def account_name(strategy_id: str, agent: str = "", validated: bool = False) -> str:
    base = (
        AGENT_ACCOUNTS[agent][1]
        if agent in AGENT_ACCOUNTS
        else STRATEGY_ACCOUNTS.get(strategy_id, ("", ACCOUNT_NAME))[1]
    )
    return f"{base} · validated" if validated else base


def book_agent(rec: Any) -> str:
    """Agent whose sub-account trades this pick: unpublished (agent-book) picks go to the owner
    agent's account; published picks keep the leader's strategy accounts."""
    agent = str(getattr(rec, "agent", "") or "")
    return agent if agent in AGENT_ACCOUNTS and not getattr(rec, "published", True) else ""


def _lifecycle_block(db: Session, rec: Any) -> str:
    """Re-check the strategy version NOW: a pick published before its strategy was suspended,
    retired or had unvalidated paper trading switched off must not be placed, even on paper."""
    from retcom_market.agents.lifecycle import trade_eligibility

    e = trade_eligibility(db, str(rec.strategy_id), int(rec.strategy_version))
    return "" if e.allowed else f"lifecycle: {e.reason}"[:120]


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
        raw = env.model_dump_json(exclude_unset=True)
        await self.r.xadd(CMD_STREAM, {"c": raw}, maxlen=10_000, approximate=True)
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


def basket_orders(
    rec: Any, leg_tokens: Sequence[str], cap_pct: Decimal, attempt: int
) -> list[dict[str, Any]] | Skip:
    """Market NRML entries for a defined-risk option structure: bought legs first (a sold leg is
    never naked, even for a moment), then sold legs. No per-leg stops: the structure's max loss is
    fixed at entry, and it is squared off on expiry day."""
    legs = ((rec.record or {}).get("candidate") or {}).get("legs") or []
    if not legs or len(legs) != len(leg_tokens):
        return Skip("option leg not found in the instrument list")
    lot = int(rec.lot_size or 1)
    qty = scaled_qty(int(rec.quantity), lot, Decimal(rec.risk_pct), cap_pct)
    lots = qty // max(1, lot)
    if lots <= 0:
        return Skip("your per-trade risk cap leaves no quantity")
    seq = sorted(range(len(legs)), key=lambda i: 0 if str(legs[i]["side"]) == "buy" else 1)
    out = []
    for n, i in enumerate(seq):
        out.append(
            {
                "order": {
                    "token": leg_tokens[i],
                    "side": str(legs[i]["side"]).upper(),
                    "qty": lots * lot * int(legs[i].get("ratio", 1)),
                    "product": "NRML",
                    "validity": "DAY",
                    "order_type": "MARKET",
                    "tag": f"rec:{rec.id}"[:40],
                },
                "client_key": f"auto-{rec.id}-{attempt}-L{n}"[:64],
            }
        )
    return out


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


class _LegRec:
    """A recommendation seen as one of its legs (input for ``find_token``)."""

    def __init__(self, rec: Any, inst: dict[str, Any]) -> None:
        self.symbol, self.exchange, self.segment = rec.symbol, rec.exchange, rec.segment
        self.record = {"candidate": {"instrument": inst}}


def leg_tokens(db: Session, rec: Any) -> list[str]:
    """Tokens of every leg of an option structure (same underlying and expiry); [] if any is
    missing."""
    cand = (rec.record or {}).get("candidate") or {}
    inst = cand.get("instrument") or {}
    out = []
    for leg in cand.get("legs") or []:
        one = {**inst, "option_type": leg.get("option_type"), "strike": leg.get("strike")}
        tok = find_token(db, _LegRec(rec, one))
        if tok is None:
            return []
        out.append(tok)
    return out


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

    async def ensure_account(
        self,
        uid: int,
        risk: dict[str, Any],
        strategy_id: str = "",
        agent: str = "",
        validated: bool = False,
    ) -> str | None:
        aid = account_id(uid, strategy_id, agent, validated)
        with Session(self.engine) as db:
            acc = db.get(PM.Account, aid)
            if acc is not None:
                return aid if acc.active else None
            db.add(
                PM.Account(
                    id=aid,
                    owner_user_id=uid,
                    name=account_name(strategy_id, agent, validated),
                    kind="agent" if agent in AGENT_ACCOUNTS else "advisor",
                    capital=CAPITAL,
                    currency="INR",
                    broker_profile="angelone",
                    risk_config={
                        "auto_paper": True,
                        "strategy_id": strategy_id,
                        "agent": agent,
                        "validation": "validated" if validated else "unvalidated",
                    },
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
        if ((rec.record or {}).get("candidate") or {}).get("legs"):
            await self._place_basket(db, row, rec, aid, cap, max_open, now)
            return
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

    async def _place_basket(
        self,
        db: Session,
        row: AutoTrade,
        rec: Any,
        aid: str,
        cap: Decimal,
        max_open: int,
        now: datetime,
    ) -> None:
        toks = leg_tokens(db, rec)
        if not toks:
            row.status, row.reason = "skipped", "option leg not found in the instrument list"
            return
        if open_count(db, aid) >= max_open:
            row.status, row.reason = "skipped", f"max open positions ({max_open}) reached"
            return
        built = basket_orders(rec, toks, cap, row.attempts + 1)
        if isinstance(built, Skip):
            row.status, row.reason = "skipped", built.reason
            return
        row.attempts += 1
        amo = not market_now(now).is_live
        legs: list[dict[str, Any]] = []
        for b in built:
            b["order"]["amo"] = amo
            got = await self.sender.send({"op": "place", "account_id": aid, **b})
            data = got.get("data") or {}
            if not got.get("ok") or data.get("status") == "REJECTED":
                await self._close_legs(aid, legs, f"auto-{rec.id}-undo")
                why = str(data.get("reject_reason") or got.get("error") or "rejected")
                row.status, row.reason, row.legs = "failed", f"leg rejected: {why}"[:120], legs
                return
            o = b["order"]
            legs.append(
                {
                    "token": o["token"],
                    "side": o["side"],
                    "qty": o["qty"],
                    "order_id": str(data.get("order_id"))[:16],
                    "closed": False,
                }
            )
        row.legs, row.qty = legs, int(built[0]["order"]["qty"])
        row.status, row.order_id, row.reason = "placed", legs[0]["order_id"], "option basket"

    async def _close_legs(self, aid: str, legs: list[dict[str, Any]], key: str) -> None:
        """Opposite market entries for legs not closed yet (sold legs first: buy them back)."""
        for n, leg in enumerate(sorted(legs, key=lambda x: 0 if x["side"] == "SELL" else 1)):
            if leg.get("closed"):
                continue
            await self.sender.send(
                {
                    "op": "place",
                    "account_id": aid,
                    "order": {
                        "token": leg["token"],
                        "side": "BUY" if leg["side"] == "SELL" else "SELL",
                        "qty": leg["qty"],
                        "product": "NRML",
                        "validity": "DAY",
                        "order_type": "MARKET",
                        "tag": "auto:close",
                    },
                    "client_key": f"{key}-C{n}"[:64],
                }
            )
            leg["closed"] = True

    async def _follow_up_basket(self, row: AutoTrade, rec: Any, now: datetime) -> None:
        inst = ((rec.record or {}).get("candidate") or {}).get("instrument") or {}
        exp = inst.get("expiry")
        if not exp:
            return
        day = datetime.fromisoformat(str(exp)).date()
        close_at = datetime.combine(day, BASKET_EXIT, IST).astimezone(UTC)
        if now >= close_at and market_now(now).is_live:
            legs = [dict(x) for x in row.legs or []]
            await self._close_legs(row.account_id, legs, f"auto-{rec.id}-exp")
            row.legs = legs
            row.status, row.reason, row.updated_at = "done", "squared off on expiry day", now

    async def _follow_up(
        self, db: Session, uid: int, aid: str, risk: dict[str, Any], now: datetime
    ) -> None:
        rows = db.scalars(
            select(AutoTrade).where(AutoTrade.user_id == uid, AutoTrade.status == "placed")
        ).all()
        for row in rows:
            rec = db.get(adb.Recommendation, row.rec_id)
            if rec is not None and row.legs:
                await self._follow_up_basket(row, rec, now)
                continue
            o = db.get(PM.Order, row.order_id) if row.order_id else None
            if o is None or rec is None:
                continue
            aid = row.account_id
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
            if await self.ensure_account(uid, risk) is None:
                continue  # the shared auto account was switched off: no auto trading
            with Session(self.engine) as db:
                for rec in self._candidates(db, uid, now):
                    agent = book_agent(rec)
                    validated = rec_validation(rec) == "validated"
                    aid = await self.ensure_account(
                        uid, risk, str(rec.strategy_id), agent, validated
                    )
                    if aid is None:
                        continue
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
                        strategy_id=str(rec.strategy_id)[:40],
                        agent=str(rec.agent or "")[:40],
                        legs=[],
                        created_at=now,
                        updated_at=now,
                    )
                    blocked = _lifecycle_block(db, rec)
                    if blocked:
                        row.reason = blocked
                    else:
                        await self._place(db, row, rec, aid, risk, now)
                    placed += row.status == "placed"
                    db.add(row)
                    db.commit()
                await self._follow_up(db, uid, account_id(uid), risk, now)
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
