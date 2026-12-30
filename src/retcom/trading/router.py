"""/api/v1 trading endpoints: accounts, funds, ledger, orders, positions, holdings, trades, GTT,
baskets (+ payoff), reports. Every route needs a signed-in user and checks that the account
belongs to that user on the server. Order writes go to the paper engine through the bridge."""

from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from retcom_market.advisor import db as adb
from retcom_market.sim.rules import IST
from retcom_market.sim.types import Product
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from retcom.auth.deps import CurrentUser
from retcom.auth.models import User
from retcom.db import SessionDep, get_engine
from retcom.market import payoff as PO
from retcom.paper import contracts as funds_contract
from retcom.paper import journal as J
from retcom.paper import models as M
from retcom.paper.commands import GttLeg, OrderIn, Price
from retcom.paper.service import funds_key
from retcom.trading.bridge import BridgeDep, RedisDep

log = logging.getLogger(__name__)
router = APIRouter(tags=["trading"])
PAGE_MAX = 500
_SLUG = re.compile(r"[^a-z0-9]+")


def money(v: Decimal) -> str:
    """Output boundary: rupees with 2 decimals, ROUND_HALF_UP."""
    return str(Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- ownership
def own_account(db: Session, user: User, account_id: str) -> M.Account:
    acc = db.get(M.Account, account_id)
    if acc is None or acc.owner_user_id != user.id or not acc.active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found.")
    return acc


# ---------------------------------------------------------------- accounts + funds
class AccountIn(_In):
    name: str = Field(min_length=1, max_length=40)
    capital: Decimal = Field(gt=0, le=Decimal(100000000), decimal_places=2)


class AccountOut(BaseModel):
    id: str
    name: str
    kind: str
    capital: Decimal
    currency: str


@router.get("/accounts", response_model=list[AccountOut])
def list_accounts(user: CurrentUser, db: SessionDep) -> list[AccountOut]:
    rows = db.scalars(
        select(M.Account)
        .where(M.Account.owner_user_id == user.id, M.Account.active)
        .order_by(M.Account.created_at)
    )
    return [
        AccountOut(id=a.id, name=a.name, kind=a.kind, capital=a.capital, currency=a.currency)
        for a in rows
    ]


@router.post("/accounts", response_model=AccountOut, status_code=201)
async def create_account(
    body: AccountIn, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> AccountOut:
    count = (
        db.scalar(
            select(func.count()).select_from(M.Account).where(M.Account.owner_user_id == user.id)
        )
        or 0
    )
    if count >= 10:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Account limit reached.")
    slug = _SLUG.sub("-", body.name.lower()).strip("-")[:16] or "acct"
    aid = f"u{user.id}-{slug}-{count + 1}"[:32]
    acc = M.Account(
        id=aid,
        owner_user_id=user.id,
        name=body.name,
        kind="manual",
        capital=body.capital,
        currency="INR",
        broker_profile="angelone",
        risk_config={},
        active=True,
    )
    db.add(acc)
    db.commit()
    await bridge.send({"op": "open_account", "account_id": aid, "capital": str(body.capital)})
    return AccountOut(id=aid, name=acc.name, kind=acc.kind, capital=acc.capital, currency="INR")


@router.get("/accounts/{account_id}/funds")
async def get_funds(
    account_id: str, user: CurrentUser, db: SessionDep, r: RedisDep
) -> dict[str, str]:
    """Contract ``paper-funds.v1`` (retcom/paper/contracts.py). A live view that breaks it is
    logged and replaced by the stale ledger view (never served half-valid)."""
    own_account(db, user, account_id)
    raw = await r.get(funds_key(account_id))
    if raw is not None:
        try:
            data = json.loads(raw)
            return funds_contract.to_wire({str(k): str(v) for k, v in data.items()})
        except (ValueError, ValidationError) as e:
            log.warning("funds view for an account broke paper-funds.v1: %s", type(e).__name__)
    cash = db.scalar(
        select(func.coalesce(func.sum(M.LedgerEntry.amount), 0)).where(
            M.LedgerEntry.account_id == account_id
        )
    )
    return funds_contract.to_wire({"currency": "INR", "cash": str(cash), "stale": "1"})


class FundsIn(_In):
    amount: Decimal = Field(gt=0, le=Decimal(100000000), decimal_places=2)


@router.post("/accounts/{account_id}/funds")
async def add_funds(
    account_id: str, body: FundsIn, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> dict[str, Any]:
    own_account(db, user, account_id)
    return await bridge.send(
        {"op": "add_funds", "account_id": account_id, "amount": str(body.amount)}
    )


class LimitsIn(_In):
    max_order_value: Decimal | None = Field(default=None, gt=0)
    max_open_orders: int = Field(default=200, ge=1, le=1000)
    daily_loss_limit: Decimal | None = Field(default=None, gt=0)
    kill_switch: bool = False


@router.post("/accounts/{account_id}/limits")
async def set_limits(
    account_id: str, body: LimitsIn, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> dict[str, Any]:
    own_account(db, user, account_id)
    return await bridge.send(
        # Only the fields the client sent: the engine keeps the other limits as they are.
        {"op": "limits", "account_id": account_id}
        | body.model_dump(mode="json", exclude_unset=True)
    )


@router.get("/accounts/{account_id}/ledger")
def ledger(
    account_id: str,
    user: CurrentUser,
    db: SessionDep,
    limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 100,
    before_seq: int | None = None,
) -> list[dict[str, Any]]:
    own_account(db, user, account_id)
    q = select(M.LedgerEntry).where(M.LedgerEntry.account_id == account_id)
    if before_seq is not None:
        q = q.where(M.LedgerEntry.seq < before_seq)
    rows = db.scalars(q.order_by(M.LedgerEntry.seq.desc()).limit(limit))
    return [
        {
            "seq": e.seq,
            "ts": e.ts,
            "kind": e.kind,
            "amount": money(e.amount),
            "currency": e.currency,
            "note": e.note,
        }
        for e in rows
    ]


# ---------------------------------------------------------------- orders
@router.get("/accounts/{account_id}/orders")
def list_orders(
    account_id: str,
    user: CurrentUser,
    db: SessionDep,
    state: Literal["open", "all"] = "all",
    limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 200,
) -> list[dict[str, Any]]:
    own_account(db, user, account_id)
    q = select(M.Order).where(M.Order.account_id == account_id)
    if state == "open":
        q = q.where(M.Order.status.in_(["OPEN", "PARTIAL", "TRIGGER_PENDING", "AMO"]))
    rows = db.scalars(q.order_by(M.Order.created_at.desc()).limit(limit))
    return [order_out(o) for o in rows]


def order_out(o: M.Order) -> dict[str, Any]:
    return {
        "id": o.id,
        "token": o.token,
        "symbol": o.symbol,
        "exchange": o.exchange,
        "side": o.side,
        "qty": o.qty,
        "filled_qty": o.filled_qty,
        "avg_price": str(o.avg_price),
        "order_type": o.order_type,
        "product": o.product,
        "validity": o.validity,
        "price": None if o.price is None else str(o.price),
        "trigger": None if o.trigger is None else str(o.trigger),
        "status": o.status,
        "reject_reason": o.reject_reason,
        "tag": o.tag,
        "parent_id": o.parent_id,
        "created_at": o.created_at,
        "updated_at": o.updated_at,
    }


REC_TAG = re.compile(r"^rec:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def check_rec_tag(db: Session, tag: str) -> None:
    """A "Paper trade it" order carries ``rec:<recommendation id>``; the id must exist."""
    if not tag.startswith("rec:"):
        return
    if not REC_TAG.match(tag) or db.get(adb.Recommendation, tag[4:]) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown recommendation.")


class PlaceIn(_In):
    order: OrderIn
    client_key: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


@router.post("/accounts/{account_id}/orders", status_code=201)
async def place_order(
    account_id: str, body: PlaceIn, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> dict[str, Any]:
    own_account(db, user, account_id)
    check_rec_tag(db, body.order.tag)
    return await bridge.send(
        {
            "op": "place",
            "account_id": account_id,
            "order": body.order.model_dump(mode="json"),
            "client_key": body.client_key,
        }
    )


class ModifyIn(_In):
    price: Price | None = None
    trigger: Price | None = None
    qty: int | None = Field(default=None, gt=0, le=10_000_000)


@router.patch("/accounts/{account_id}/orders/{order_id}")
async def modify_order(
    account_id: str,
    order_id: str,
    body: ModifyIn,
    user: CurrentUser,
    db: SessionDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    own_account(db, user, account_id)
    return await bridge.send(
        {
            "op": "modify",
            "account_id": account_id,
            "order_id": order_id,
            **body.model_dump(mode="json"),
        }
    )


@router.delete("/accounts/{account_id}/orders/{order_id}")
async def cancel_order(
    account_id: str, order_id: str, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> dict[str, Any]:
    own_account(db, user, account_id)
    return await bridge.send({"op": "cancel", "account_id": account_id, "order_id": order_id})


@router.post("/accounts/{account_id}/orders/cancel-all")
async def cancel_all(
    account_id: str, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> dict[str, Any]:
    own_account(db, user, account_id)
    return await bridge.send({"op": "cancel_all", "account_id": account_id})


class BasketIn(_In):
    orders: list[OrderIn] = Field(min_length=1, max_length=20)
    combined: bool = True


@router.post("/accounts/{account_id}/baskets", status_code=201)
async def place_basket(
    account_id: str, body: BasketIn, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> dict[str, Any]:
    own_account(db, user, account_id)
    return await bridge.send(
        {
            "op": "basket",
            "account_id": account_id,
            "orders": [o.model_dump(mode="json") for o in body.orders],
            "combined": body.combined,
        }
    )


class GttIn(_In):
    token: str = Field(pattern=r"^\d{1,20}$")
    legs: list[GttLeg] = Field(min_length=1, max_length=2)
    days: int = Field(default=365, ge=1, le=365)


@router.post("/accounts/{account_id}/gtt", status_code=201)
async def create_gtt(
    account_id: str, body: GttIn, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> dict[str, Any]:
    own_account(db, user, account_id)
    return await bridge.send(
        {"op": "gtt_create", "account_id": account_id, **body.model_dump(mode="json")}
    )


@router.delete("/accounts/{account_id}/gtt/{gtt_id}")
async def cancel_gtt(
    account_id: str, gtt_id: str, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> dict[str, Any]:
    own_account(db, user, account_id)
    return await bridge.send({"op": "gtt_cancel", "account_id": account_id, "gtt_id": gtt_id})


class CloseIn(_In):
    token: str = Field(pattern=r"^\d{1,20}$")
    product: Product


@router.post("/accounts/{account_id}/positions/close")
async def close_position(
    account_id: str, body: CloseIn, user: CurrentUser, db: SessionDep, bridge: BridgeDep
) -> dict[str, Any]:
    own_account(db, user, account_id)
    return await bridge.send(
        {
            "op": "close",
            "account_id": account_id,
            "token": body.token,
            "product": body.product.value,
        }
    )


# ---------------------------------------------------------------- portfolio views
@router.get("/accounts/{account_id}/positions")
def positions(account_id: str, user: CurrentUser, db: SessionDep) -> list[dict[str, Any]]:
    own_account(db, user, account_id)
    rows = db.scalars(select(M.Position).where(M.Position.account_id == account_id))
    return [
        {
            "token": p.token,
            "product": p.product,
            "qty": p.qty,
            "avg_price": str(p.avg_price),
            "realized": str(p.realized),
            "charges": str(p.charges),
            "buy_qty": p.buy_qty,
            "sell_qty": p.sell_qty,
            "buy_value": str(p.buy_value),
            "sell_value": str(p.sell_value),
        }
        for p in rows
    ]


@router.get("/accounts/{account_id}/holdings")
def holdings(account_id: str, user: CurrentUser, db: SessionDep) -> list[dict[str, Any]]:
    own_account(db, user, account_id)
    rows = db.scalars(select(M.Holding).where(M.Holding.account_id == account_id))
    return [
        {
            "token": h.token,
            "qty": h.qty,
            "t1_qty": h.t1_qty,
            "avg_price": str(h.avg_price),
            "realized": str(h.realized),
        }
        for h in rows
    ]


@router.get("/accounts/{account_id}/trades")
def trades(
    account_id: str,
    user: CurrentUser,
    db: SessionDep,
    since: date | None = None,
    limit: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 200,
) -> list[dict[str, Any]]:
    own_account(db, user, account_id)
    q = select(M.Fill).where(M.Fill.account_id == account_id)
    if since is not None:
        q = q.where(M.Fill.ts >= datetime.combine(since, datetime.min.time(), tzinfo=IST))
    rows = db.scalars(q.order_by(M.Fill.ts.desc()).limit(limit))
    return [
        {
            "id": f.id,
            "order_id": f.order_id,
            "token": f.token,
            "side": f.side,
            "qty": f.qty,
            "price": str(f.price),
            "product": f.product,
            "tag": f.tag,
            "charges": f.charges,
            "charges_total": str(f.charges_total),
            "currency": f.currency,
            "ts": f.ts,
        }
        for f in rows
    ]


# ---------------------------------------------------------------- reports
@router.get("/accounts/{account_id}/reports/daywise")
def daywise(
    account_id: str,
    user: CurrentUser,
    db: SessionDep,
    days: Annotated[int, Query(ge=1, le=366)] = 30,
) -> list[dict[str, Any]]:
    """Cash-flow P&L per IST day from the ledger (realized, MTM, settlement, charges)."""
    own_account(db, user, account_id)
    since = datetime.now(UTC) - timedelta(days=days)
    rows = db.execute(
        select(M.LedgerEntry.ts, M.LedgerEntry.kind, M.LedgerEntry.amount).where(
            M.LedgerEntry.account_id == account_id, M.LedgerEntry.ts >= since
        )
    )
    out: dict[date, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for ts, kind, amount in rows:
        if kind in ("DEPOSIT", "WITHDRAW", "TRADE_VALUE"):
            continue
        out[ts.astimezone(IST).date()][kind.lower()] += amount
    return [
        {
            "day": d,
            **{k: money(v) for k, v in vals.items()},
            "net": money(sum(vals.values(), Decimal(0))),
        }
        for d, vals in sorted(out.items())
    ]


@router.get("/accounts/{account_id}/reports/charges")
def charges_report(
    account_id: str,
    user: CurrentUser,
    db: SessionDep,
    days: Annotated[int, Query(ge=1, le=366)] = 30,
) -> dict[str, str]:
    own_account(db, user, account_id)
    since = datetime.now(UTC) - timedelta(days=days)
    tot: dict[str, Decimal] = defaultdict(Decimal)
    for ch in db.scalars(
        select(M.Fill.charges).where(M.Fill.account_id == account_id, M.Fill.ts >= since)
    ):
        for k, v in ch.items():
            tot[k] += Decimal(v)
    tot["total"] = sum(tot.values(), Decimal(0))
    return {k: money(v) for k, v in tot.items()}


# ---------------------------------------------------------------- payoff (pure calc)
class PayoffLegIn(_In):
    token: str = Field(pattern=r"^\d{1,20}$")
    side: Literal["BUY", "SELL"]
    qty: int = Field(gt=0, le=10_000_000)
    price: Price


class PayoffIn(_In):
    legs: list[PayoffLegIn] = Field(min_length=1, max_length=20)
    spot: Price


@router.post("/payoff")
def payoff(body: PayoffIn, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    from retcom_market.md import store as md_store
    from retcom_market.sim.payoff import PayoffLeg, summarize
    from retcom_market.sim.types import Side

    insts = {
        i.token: i
        for i in md_store.load_instruments(get_engine(), tokens=[lg.token for lg in body.legs])
    }
    if len(insts) != len({lg.token for lg in body.legs}):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown instrument.")
    legs = [PayoffLeg(insts[lg.token], Side(lg.side), lg.qty, lg.price) for lg in body.legs]
    s = summarize(legs, body.spot)
    extra = PO.analytics(legs, body.spot, datetime.now(UTC))
    return {
        "net_premium": str(s.net_premium),
        "max_profit": None if s.max_profit is None else str(s.max_profit),
        "max_loss": None if s.max_loss is None else str(s.max_loss),
        "breakevens": [str(b) for b in s.breakevens],
        "risk_reward": None if s.risk_reward is None else str(s.risk_reward),
        "points": [[str(x), str(y)] for x, y in s.points],
        **extra,
    }


# ---------------------------------------------------------------- journal (graded round trips)
@router.get("/accounts/{account_id}/journal")
def get_journal(
    account_id: str,
    user: CurrentUser,
    db: SessionDep,
    days: Annotated[int, Query(ge=1, le=365)] = 90,
) -> dict[str, Any]:
    own_account(db, user, account_id)
    rows = journal_for(db, account_id, days)
    return {"days": days, "summary": J.summary(rows), "items": rows}


def journal_for(db: Session, account_id: str, days: int) -> list[dict[str, Any]]:
    """Round-trip journal rows of one account (caller checks ownership)."""
    since = datetime.now(UTC) - timedelta(days=days)
    fills = db.scalars(
        select(M.Fill)
        .where(M.Fill.account_id == account_id, M.Fill.ts >= since)
        .order_by(M.Fill.ts)
        .limit(20_000)
    ).all()
    rec_ids = {f.tag[4:] for f in fills if REC_TAG.match(f.tag)}
    plans: dict[str, J.Plan] = {}
    for rec in db.scalars(select(adb.Recommendation).where(adb.Recommendation.id.in_(rec_ids))):
        targets = rec.targets or []
        first = targets[0].get("price") if targets and isinstance(targets[0], dict) else None
        plans[rec.id] = J.Plan(
            side=rec.side.upper(),
            entry=Decimal(str(rec.entry)),
            stop=Decimal(str(rec.stop_loss)),
            target=Decimal(str(first)) if first is not None else None,
            label=f"Agent pick · {rec.timeframe} · conf {rec.confidence_score}%",
        )
    from retcom_market.md import store as md_store

    tokens = sorted({f.token for f in fills})
    symbols = {i.token: i.symbol for i in md_store.load_instruments(get_engine(), tokens=tokens)}
    rows = J.journal(
        [
            J.FillIn(f.token, f.side, f.qty, f.price, f.product, f.tag, f.charges_total, f.ts)
            for f in fills
        ],
        plans,
        symbols,
    )
    return rows
