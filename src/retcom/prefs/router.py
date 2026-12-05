"""/api/v1/settings and /api/v1/alerts.

Settings: risk + notification preferences per user. Defaults and bounds come from knowledge
05-technical-analysis/risk-management-position-sizing.md (risk per trade 0.5-1%, daily loss limit
2-3%) and 16-risk-and-portfolio/risk-of-ruin-and-drawdown-control.md (daily loss -2%). These are
display/sizing preferences for the paper desk; the engine's own kill switch is set per account.

Alerts: price rules (above/below) checked against the live quote cache when the user reads them;
a rule fires once and is then inactive. Engine risk alerts come from ``paper.alerts`` for the
user's own accounts. Every query is scoped to the logged-in user."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from retcom_market.md import bus
from retcom_market.md import db as mdb
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep
from retcom.paper import models as PM
from retcom.prefs.models import AlertRule, UserSettings
from retcom.trading.bridge import RedisDep

router = APIRouter(tags=["settings"])
MAX_RULES = 50


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class RiskPrefs(_In):
    risk_per_trade_pct: Annotated[
        Decimal, Field(ge=Decimal("0.1"), le=Decimal(2), decimal_places=2)
    ] = Decimal(1)
    daily_loss_cap_pct: Annotated[
        Decimal, Field(ge=Decimal("0.5"), le=Decimal(5), decimal_places=2)
    ] = Decimal(2)
    max_open_positions: Annotated[int, Field(ge=1, le=20)] = 5
    profile: Literal["conservative", "moderate", "aggressive"] = "moderate"


class NotifyPrefs(_In):
    toast_new_recs: bool = True
    toast_price_alerts: bool = True
    toast_risk_alerts: bool = True


class SettingsIn(_In):
    risk: RiskPrefs
    notifications: NotifyPrefs


def _out(row: UserSettings | None) -> dict[str, Any]:
    risk = RiskPrefs.model_validate(row.risk) if row and row.risk else RiskPrefs()
    note = (
        NotifyPrefs.model_validate(row.notifications)
        if row and row.notifications
        else NotifyPrefs()
    )
    return {
        "risk": risk.model_dump(mode="json"),
        "notifications": note.model_dump(mode="json"),
        "updated_at": row.updated_at.isoformat() if row else None,
    }


@router.get("/settings")
def get_settings_(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    return _out(db.get(UserSettings, user.id))


@router.put("/settings")
def put_settings(body: SettingsIn, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    row = db.get(UserSettings, user.id)
    now = datetime.now(UTC)
    risk, note = body.risk.model_dump(mode="json"), body.notifications.model_dump(mode="json")
    if row is None:
        row = UserSettings(user_id=user.id, risk=risk, notifications=note, updated_at=now)
        db.add(row)
    else:
        row.risk, row.notifications, row.updated_at = risk, note, now
    db.commit()
    return _out(row)


# ---------------------------------------------------------------- alerts
class RuleIn(_In):
    token: Annotated[str, Field(pattern=r"^\d{1,20}$")]
    op: Literal["above", "below"]
    price: Annotated[Decimal, Field(gt=0, le=Decimal(10_000_000), decimal_places=2)]
    note: Annotated[str, Field(max_length=120)] = ""


def _rule(r: AlertRule) -> dict[str, Any]:
    return {
        "id": r.id,
        "token": r.token,
        "symbol": r.symbol,
        "op": r.op,
        "price": str(r.price),
        "note": r.note,
        "active": r.active,
        "created_at": r.created_at.isoformat(),
        "triggered_at": r.triggered_at.isoformat() if r.triggered_at else None,
        "triggered_price": None if r.triggered_price is None else str(r.triggered_price),
        "currency": "INR",
    }


def hit(op: str, level: Decimal, ltp: Decimal) -> bool:
    return ltp >= level if op == "above" else ltp <= level


async def evaluate(db: Session, r: Any, user_id: int, now: datetime) -> None:
    rules = db.scalars(
        select(AlertRule).where(AlertRule.user_id == user_id, AlertRule.active)
    ).all()
    if not rules:
        return
    vals = await r.mget([bus.qkey(x.token) for x in rules])
    changed = False
    for rule, raw in zip(rules, vals, strict=True):
        if not raw:
            continue
        try:
            p = json.loads(raw).get("p")
            ltp = Decimal(str(p)) if p is not None else None
        except (ValueError, ArithmeticError):
            continue
        if ltp is None or not ltp.is_finite() or ltp <= 0:
            continue
        if hit(rule.op, rule.price, ltp):
            rule.active, rule.triggered_at, rule.triggered_price = False, now, ltp
            changed = True
    if changed:
        db.commit()


@router.get("/alerts")
async def list_alerts(
    user: CurrentUser,
    db: SessionDep,
    r: RedisDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    now = datetime.now(UTC)
    await evaluate(db, r, user.id, now)
    rules = db.scalars(
        select(AlertRule)
        .where(AlertRule.user_id == user.id)
        .order_by(AlertRule.active.desc(), AlertRule.created_at.desc())
        .limit(MAX_RULES)
    ).all()
    acc_ids = select(PM.Account.id).where(PM.Account.owner_user_id == user.id)
    engine_alerts = db.scalars(
        select(PM.Alert)
        .where(PM.Alert.account_id.in_(acc_ids))
        .order_by(PM.Alert.ts.desc())
        .limit(limit)
    ).all()
    return {
        "rules": [_rule(x) for x in rules],
        "engine": [
            {
                "id": a.id,
                "account_id": a.account_id,
                "ts": a.ts.isoformat(),
                "kind": a.kind,
                "data": a.data,
            }
            for a in engine_alerts
        ],
        "checked_at": now.isoformat(),
    }


@router.post("/alerts/rules", status_code=201)
def create_rule(body: RuleIn, user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    n = db.scalar(select(func.count()).select_from(AlertRule).where(AlertRule.user_id == user.id))
    if (n or 0) >= MAX_RULES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Alert limit reached.")
    inst = db.scalars(
        select(mdb.Instrument)
        .where(mdb.Instrument.token == body.token, mdb.Instrument.active)
        .limit(1)
    ).first()
    if inst is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Instrument not found.")
    row = AlertRule(
        user_id=user.id,
        token=body.token,
        symbol=inst.symbol,
        op=body.op,
        price=body.price,
        note=body.note,
        active=True,
        created_at=datetime.now(UTC),
    )
    db.add(row)
    db.commit()
    return _rule(row)


@router.delete("/alerts/rules/{rule_id}", status_code=204)
def delete_rule(rule_id: int, user: CurrentUser, db: SessionDep) -> None:
    row = db.get(AlertRule, rule_id)
    if row is None or row.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Alert not found.")
    db.delete(row)
    db.commit()
