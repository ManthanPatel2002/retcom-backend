"""GET /api/v1/auto-paper: is auto paper trading on, its account, and what it did with recent picks
(own rows only). Turning it on/off is the ``risk.auto_paper`` switch in PUT /settings."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from sqlalchemy import select

from retcom.auth.deps import CurrentUser
from retcom.autopaper.models import AutoTrade
from retcom.autopaper.trader import ACCOUNT_NAME, account_id, counts, summary
from retcom.db import SessionDep
from retcom.paper import models as PM
from retcom.prefs.models import UserSettings

router = APIRouter(tags=["auto-paper"])
LOG_LIMIT = 50


@router.get("/auto-paper")
def auto_paper(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    row = db.get(UserSettings, user.id)
    enabled = bool(row and (row.risk or {}).get("auto_paper") is True)
    acc = db.get(PM.Account, account_id(user.id))
    own = acc is not None and acc.owner_user_id == user.id and acc.active
    rows = db.scalars(
        select(AutoTrade)
        .where(AutoTrade.user_id == user.id)
        .order_by(AutoTrade.created_at.desc(), AutoTrade.id.desc())
        .limit(LOG_LIMIT)
    ).all()
    return {
        "enabled": enabled,
        "account": {"id": acc.id, "name": ACCOUNT_NAME, "capital": str(acc.capital)}
        if own and acc
        else None,
        "counts": counts(db, user.id),
        "recent": summary(rows),
    }
