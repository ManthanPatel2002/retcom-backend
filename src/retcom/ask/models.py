"""``app.ask_log`` (no longer written; kept so the table and its migration stay in step, see NOTES.md).
One row per request of the old Ask feature.
The question text is NOT stored (data minimisation); only its length and the token usage."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, ForeignKey, Identity, Index, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from retcom.auth.models import TZ, AppBase


class AskLog(AppBase):
    __tablename__ = "ask_log"
    __table_args__ = (Index("ix_ask_log_user_ts", "user_id", "ts"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    ts: Mapped[datetime] = mapped_column(TZ)
    model: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))  # ok | refusal | error | max_tokens
    question_chars: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal(0))
