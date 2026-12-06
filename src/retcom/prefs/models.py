"""``app.user_settings`` (risk + notification preferences, JSON validated by Pydantic) and
``app.alert_rules`` (price alerts). Engine risk alerts stay in ``paper.alerts`` (reused, PLAN D)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, ForeignKey, Identity, Index, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from retcom.auth.models import TZ, AppBase


class UserSettings(AppBase):
    __tablename__ = "user_settings"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    risk: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    notifications: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(TZ)


class AlertRule(AppBase):
    __tablename__ = "alert_rules"
    __table_args__ = (Index("ix_alert_rules_user_active", "user_id", "active"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    token: Mapped[str] = mapped_column(String(20))
    symbol: Mapped[str] = mapped_column(String(40))
    op: Mapped[str] = mapped_column(String(5))  # above | below
    price: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    note: Mapped[str] = mapped_column(String(120), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(TZ)
    triggered_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    triggered_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)


class PushSubscription(AppBase):
    """One browser/device that accepted Web Push for a user. The endpoint host is allow-listed
    (``retcom.prefs.push``) so the server only ever posts to known push services."""

    __tablename__ = "push_subscriptions"
    __table_args__ = (Index("ix_push_user", "user_id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    endpoint: Mapped[str] = mapped_column(String(512), unique=True)
    p256dh: Mapped[str] = mapped_column(String(128))
    auth: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TZ)
    last_ok_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
