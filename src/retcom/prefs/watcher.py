"""Server-side notification watcher (runs inside the paper engine process).

Every ``INTERVAL_S`` it checks all users' active price alerts against the quote cache, marks the
ones that fired (once), publishes them on the user's ``ui:alerts:<id>`` channel (live toast) and
sends Web Push to devices that opted in. It also pushes new paper-engine risk alerts and new
advisor picks (``ui:recs``). Failures are logged by class only and never stop the paper engine.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import ValidationError
from retcom_market.advisor.notify import UiEventV1
from retcom_market.md import bus
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from retcom.paper import models as PM
from retcom.prefs import push
from retcom.prefs.models import AlertRule, PushSubscription, UserSettings
from retcom.system import events as E

log = logging.getLogger("retcom.watcher")
INTERVAL_S = 5.0
MAX_RULES_PER_SWEEP = 5000


def hit(op: str, level: Decimal, ltp: Decimal) -> bool:
    return ltp >= level if op == "above" else ltp <= level


def quote_ltp(raw: Any) -> Decimal | None:
    """LTP from a cached quote JSON; None for anything missing, malformed or non-positive."""
    if not raw:
        return None
    try:
        p = json.loads(raw).get("p")
        ltp = Decimal(str(p)) if p is not None else None
    except (ValueError, AttributeError, InvalidOperation):
        return None
    if ltp is None or not ltp.is_finite() or ltp <= 0:
        return None
    return ltp


def apply_quotes(rules: Sequence[AlertRule], raws: Sequence[Any], now: datetime) -> list[AlertRule]:
    """Mark rules whose level was crossed as triggered (fire once). Returns the fired rules."""
    fired = []
    for rule, raw in zip(rules, raws, strict=True):
        ltp = quote_ltp(raw)
        if ltp is not None and rule.active and hit(rule.op, rule.price, ltp):
            rule.active, rule.triggered_at, rule.triggered_price = False, now, ltp
            fired.append(rule)
    return fired


async def check_rules(
    db: Session, r: Any, rules: Sequence[AlertRule], now: datetime
) -> list[AlertRule]:
    if not rules:
        return []
    raws = await r.mget([bus.qkey(x.token) for x in rules])
    fired = apply_quotes(rules, raws, now)
    if fired:
        db.commit()
    return fired


def prefs(db: Session, user_id: int) -> dict[str, Any]:
    row = db.get(UserSettings, user_id)
    return dict(row.notifications) if row and row.notifications else {}


def alert_text(rule: AlertRule) -> str:
    word = "rose above" if rule.op == "above" else "fell below"
    return f"{rule.symbol} {word} ₹{rule.price} (now ₹{rule.triggered_price})"


class Watcher:
    def __init__(
        self, engine: Engine, r: Any, now_fn: Callable[[], datetime] | None = None
    ) -> None:
        self.engine, self.r = engine, r
        self.now = now_fn or (lambda: datetime.now(UTC))
        self.last_engine_alert: int | None = None

    async def sweep_rules(self) -> int:
        with Session(self.engine) as db:
            rules = db.scalars(
                select(AlertRule)
                .where(AlertRule.active)
                .order_by(AlertRule.id)
                .limit(MAX_RULES_PER_SWEEP)
            ).all()
            fired = await check_rules(db, self.r, rules, self.now())
            for rule in fired:
                await E.publish(
                    self.r,
                    E.alerts_channel(rule.user_id),
                    {
                        "type": "price_alert",
                        "id": rule.id,
                        "symbol": rule.symbol,
                        "op": rule.op,
                        "price": str(rule.price),
                        "triggered_price": str(rule.triggered_price),
                    },
                )
                if prefs(db, rule.user_id).get("push_price_alerts", True):
                    await push.send_to_user(
                        db,
                        rule.user_id,
                        push.message("Price alert", alert_text(rule), "/alerts", f"a{rule.id}"),
                    )
            return len(fired)

    async def sweep_engine_alerts(self) -> int:
        """Push paper-engine risk alerts created since the last sweep (not the backlog at start)."""
        with Session(self.engine) as db:
            if self.last_engine_alert is None:
                self.last_engine_alert = int(db.scalar(select(func.max(PM.Alert.id))) or 0)
                return 0
            rows = db.execute(
                select(PM.Alert, PM.Account.owner_user_id)
                .outerjoin(PM.Account, PM.Account.id == PM.Alert.account_id)
                .where(PM.Alert.id > self.last_engine_alert)
                .order_by(PM.Alert.id)
                .limit(200)
            ).all()
            n = 0
            for alert, uid in rows:
                self.last_engine_alert = alert.id
                if uid is None:  # unknown or ownerless (strategy) account: nobody to notify
                    continue
                n += 1
                await E.publish(
                    self.r,
                    E.alerts_channel(uid),
                    {
                        "type": "risk_alert",
                        "id": alert.id,
                        "kind": alert.kind,
                        "account_id": alert.account_id,
                    },
                )
                if prefs(db, uid).get("push_risk_alerts", True):
                    kind = (
                        str(alert.data.get("type") or alert.kind)[:40]
                        if isinstance(alert.data, dict)
                        else alert.kind
                    )
                    await push.send_to_user(
                        db,
                        uid,
                        push.message(
                            "Paper risk alert", kind.replace("_", " "), "/paper", f"r{alert.id}"
                        ),
                    )
            return n

    async def on_rec(self, payload: dict[str, Any]) -> int:
        """New advisor pick → push to users who opted in (and have a device). The payload must
        be a ``ui-event.v1`` event (stock-market ``advisor.notify.UiEventV1``, the one schema
        authority); anything else is ignored."""
        try:
            ev = UiEventV1.model_validate(payload)
        except ValidationError:
            log.warning("rec push: event refused by the ui-event.v1 contract")
            return 0
        if ev.kind != "rec_proposed":
            return 0
        sym = (ev.symbol or "a stock")[:30]
        side = ev.side or ""
        with Session(self.engine) as db:
            uids = db.scalars(select(PushSubscription.user_id).distinct()).all()
            n = 0
            for uid in uids:
                if prefs(db, uid).get("push_new_recs", True):
                    n += await push.send_to_user(
                        db,
                        uid,
                        push.message(
                            "New advisor pick",
                            f"{side} {sym} (paper only)".strip(),
                            "/advisor",
                            "rec",
                        ),
                    )
            return n

    async def run(self, stop: asyncio.Event) -> None:
        ps = self.r.pubsub()
        await ps.subscribe(E.RECS)
        try:
            while not stop.is_set():
                for step in (self.sweep_rules, self.sweep_engine_alerts):
                    try:
                        await step()
                    except Exception as e:  # noqa: BLE001 - isolation: a watcher bug must never stop the paper engine
                        log.warning("watcher step failed: %s", type(e).__name__)
                deadline = asyncio.get_running_loop().time() + INTERVAL_S
                while (
                    not stop.is_set() and (left := deadline - asyncio.get_running_loop().time()) > 0
                ):
                    msg = await ps.get_message(
                        ignore_subscribe_messages=True, timeout=min(left, 1.0)
                    )
                    if msg and msg.get("type") == "message":
                        try:
                            await self.on_rec(json.loads(msg["data"]))
                        except Exception as e:  # noqa: BLE001 - same isolation for rec pushes
                            log.warning("rec push failed: %s", type(e).__name__)
                    elif not msg:
                        await asyncio.sleep(0)
        finally:
            with contextlib.suppress(Exception):
                await ps.aclose()
