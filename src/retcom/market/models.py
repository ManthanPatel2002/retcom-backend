"""``app.iv_history``: one ATM IV per underlying per IST trading day (nearest expiry), recorded by
the chain endpoint while the market is live. Feeds IV rank / percentile."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from retcom.auth.models import TZ, AppBase


class IvHistory(AppBase):
    __tablename__ = "iv_history"

    underlying: Mapped[str] = mapped_column(String(40), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    atm_iv: Mapped[Decimal] = mapped_column(Numeric(7, 2))  # percent
    updated_at: Mapped[datetime] = mapped_column(TZ)
