"""Write engine changes to ``paper.*`` in one transaction (SQLAlchemy Core, parameterized).

Order rows are upserted from ``order`` events; fills and alerts are appended; ledger rows are
appended from the account ledger (seq = index, idempotent); positions/holdings of dirty accounts
are replaced; the engine snapshot is saved last. Accounts are created on first sight.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from retcom_market.sim import snapshot
from retcom_market.sim.engine import Engine as SimEngine
from retcom_market.sim.engine import Event
from sqlalchemy import Connection, Engine, Table, delete, select
from sqlalchemy.dialects.postgresql import insert

from retcom.paper import models as M


def _t(model: type[M.PaperBase]) -> Table:
    t = model.__table__
    if not isinstance(t, Table):
        raise TypeError("mapped class without a Table")
    return t


def _order_row(eng: SimEngine, oid: str) -> dict[str, Any] | None:
    o = eng.orders.get(oid)
    if o is None:
        return None
    inst = eng.instruments.get(o.token)
    return {
        "id": o.id,
        "account_id": o.account_id,
        "token": o.token,
        "symbol": inst.symbol if inst else o.token,
        "exchange": inst.exchange.value if inst else "",
        "side": o.side.value,
        "qty": o.qty,
        "filled_qty": o.filled_qty,
        "avg_price": o.avg_price,
        "order_type": o.order_type.value,
        "product": o.product.value,
        "validity": o.validity.value,
        "price": o.price,
        "trigger": o.trigger,
        "status": o.status.value,
        "reject_reason": o.reject_reason[:200],
        "tag": o.tag[:64],
        "parent_id": o.parent_id,
        "is_amo": o.is_amo,
        "created_at": o.created_at,
        "updated_at": o.updated_at or o.created_at,
    }


def ensure_accounts(c: Connection, eng: SimEngine, names: dict[str, str] | None = None) -> None:
    t = _t(M.Account)
    have = set(c.execute(select(t.c.id)).scalars())
    for aid, acc in eng.accounts.items():
        if aid in have:
            continue
        capital = sum((e.amount for e in acc.ledger[:1]), Decimal(0))
        c.execute(
            insert(t)
            .values(
                id=aid,
                name=(names or {}).get(aid, aid),
                kind="manual",
                capital=capital,
                currency=acc.currency,
                broker_profile=acc.broker,
                risk_config={},
                active=True,
            )
            .on_conflict_do_nothing()
        )


def write(
    db: Engine,
    eng: SimEngine,
    events: list[Event],
    dirty: set[str],
    extra: dict[str, Any],
    now: datetime,
    keep_since: datetime,
) -> None:
    with db.begin() as c:
        ensure_accounts(c, eng)
        orders_t, ev_t, fills_t, alerts_t = (_t(M.Order), _t(M.OrderEvent), _t(M.Fill), _t(M.Alert))
        seen: set[str] = set()
        for ev in events:
            if ev.kind == "order":
                oid = str(ev.data["id"])
                c.execute(
                    insert(ev_t).values(
                        order_id=oid,
                        account_id=ev.account_id,
                        ts=ev.ts,
                        status=str(ev.data["status"]),
                        filled_qty=int(ev.data["filled"]),
                        note=str(ev.data.get("note", ""))[:200],
                    )
                )
                seen.add(oid)
            elif ev.kind == "fill":
                ch = {k: str(v) for k, v in dict(ev.data["charges"]).items()}
                c.execute(
                    insert(fills_t)
                    .values(
                        id=str(ev.data["id"]),
                        order_id=str(ev.data["order"]),
                        account_id=ev.account_id,
                        token=str(ev.data["token"]),
                        side=str(ev.data["side"]),
                        qty=int(ev.data["qty"]),
                        price=Decimal(str(ev.data["price"])),
                        product=str(ev.data["product"]),
                        tag=str(ev.data.get("tag", ""))[:64],
                        charges=ch,
                        charges_total=sum((Decimal(v) for v in ch.values()), Decimal(0)),
                        currency="INR",
                        ts=ev.ts,
                    )
                    .on_conflict_do_nothing()
                )
            elif ev.kind in ("alert", "settlement", "gtt"):
                c.execute(
                    insert(alerts_t).values(
                        account_id=ev.account_id,
                        ts=ev.ts,
                        kind=ev.kind,
                        data={k: str(v) for k, v in ev.data.items()},
                    )
                )
        for oid in sorted(seen):
            row = _order_row(eng, oid)
            if row is None:
                continue
            st = insert(orders_t).values(**row)
            c.execute(
                st.on_conflict_do_update(
                    index_elements=["id"],
                    set_={k: st.excluded[k] for k in row if k not in ("id", "created_at")},
                )
            )
        for aid in sorted(dirty):
            if aid in eng.accounts:
                _write_account(c, eng, aid, now)
        st_t = _t(M.EngineState)
        snap = {"engine": snapshot.dump(eng, keep_since=keep_since), **extra}
        st = insert(st_t).values(id=1, snapshot=snap, version=snapshot.VERSION, updated_at=now)
        c.execute(
            st.on_conflict_do_update(
                index_elements=["id"],
                set_={
                    "snapshot": st.excluded.snapshot,
                    "version": st.excluded.version,
                    "updated_at": st.excluded.updated_at,
                },
            )
        )


def _write_account(c: Connection, eng: SimEngine, aid: str, now: datetime) -> None:
    acc = eng.accounts[aid]
    led = _t(M.LedgerEntry)
    done = c.execute(
        select(led.c.seq).where(led.c.account_id == aid).order_by(led.c.seq.desc()).limit(1)
    ).scalar()
    start = 0 if done is None else done + 1
    rows = [
        {
            "account_id": aid,
            "seq": i,
            "ts": e.ts,
            "kind": e.kind.value,
            "amount": e.amount,
            "currency": e.currency,
            "ref": e.ref[:40],
            "note": e.note[:200],
        }
        for i, e in enumerate(acc.ledger)
        if i >= start
    ]
    if rows:
        c.execute(insert(led).values(rows).on_conflict_do_nothing())
    pos, hold = _t(M.Position), _t(M.Holding)
    c.execute(delete(pos).where(pos.c.account_id == aid))
    c.execute(delete(hold).where(hold.c.account_id == aid))
    prows = [
        {
            "account_id": aid,
            "token": p.token,
            "product": p.product.value,
            "qty": p.qty,
            "avg_price": p.avg_price,
            "realized": p.realized,
            "charges": p.charges,
            "buy_qty": p.buy_qty,
            "sell_qty": p.sell_qty,
            "buy_value": p.buy_value,
            "sell_value": p.sell_value,
            "updated_at": now,
        }
        for p in acc.positions.values()
    ]
    hrows = [
        {
            "account_id": aid,
            "token": h.token,
            "qty": h.qty,
            "t1_qty": h.t1_qty,
            "avg_price": h.avg_price,
            "realized": h.realized,
            "updated_at": now,
        }
        for h in acc.holdings.values()
        if h.qty or h.realized
    ]
    if prows:
        c.execute(insert(pos).values(prows))
    if hrows:
        c.execute(insert(hold).values(hrows))


def load_state(db: Engine) -> dict[str, Any] | None:
    t = _t(M.EngineState)
    with db.connect() as c:
        snap = c.execute(select(t.c.snapshot).where(t.c.id == 1)).scalar()
    return dict(snap) if snap else None
