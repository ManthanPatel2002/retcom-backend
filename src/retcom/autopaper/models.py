"""``app.auto_trades``: one row per (user, advisor pick) — what auto paper trading did with it."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from retcom.auth.models import TZ, AppBase

# placed: entry sent to the paper engine · skipped: a rule said no (reason) · failed: engine said
# no (reason) · done: entry filled, exits are with the engine · expired: pick ran out unfilled
STATUSES = ("placed", "skipped", "failed", "done", "expired")


class AutoTrade(AppBase):
    __tablename__ = "auto_trades"
    __table_args__ = (
        UniqueConstraint("user_id", "rec_id", name="uq_auto_trades_user_rec"),
        Index("ix_auto_trades_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    rec_id: Mapped[str] = mapped_column(String(36))
    account_id: Mapped[str] = mapped_column(String(32))
    symbol: Mapped[str] = mapped_column(String(40))
    side: Mapped[str] = mapped_column(String(4))
    qty: Mapped[int] = mapped_column(Integer, default=0)
    order_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(10))
    reason: Mapped[str] = mapped_column(String(120), default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    strategy_id: Mapped[str] = mapped_column(String(40), default="")
    agent: Mapped[str] = mapped_column(String(40), default="")  # owner trader agent, "" = legacy
    # Option baskets: [{"token", "side", "qty", "order_id", "closed"}] per leg (else empty)
    legs: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(TZ)
    updated_at: Mapped[datetime] = mapped_column(TZ)
