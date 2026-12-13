"""Advisor chat memory, schema ``app`` (migration 0011, frozen DDL).

- conversations: one per chat thread; ``active_symbols`` carries follow-up context.
- messages: final text only (user question, checked answer). No tool payloads, no prompts.
  Assistant rows also hold token usage and cost (rate limits and the monthly cap use them).
- analyses: the audit trail of one answered turn: plan, step statuses, verdict, evidence refs,
  cards (built from tool data), as_of. Old analyses are history, never reused as current prices.
- preferences: only what the user stated, with the message it came from.
- feedback: thumbs up/down on an answer.
Deleting a conversation deletes its messages, analyses and feedback (cascade)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from retcom.auth.models import TZ, AppBase


class Conversation(AppBase):
    __tablename__ = "advisor_conversations"
    __table_args__ = (Index("ix_advisor_conv_user_updated", "user_id", "updated_at"),)

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(TZ)
    updated_at: Mapped[datetime] = mapped_column(TZ)
    active_symbols: Mapped[list[str]] = mapped_column(JSONB, default=list)
    last_intent: Mapped[str | None] = mapped_column(String(32))
    message_count: Mapped[int] = mapped_column(Integer, default=0)


class Message(AppBase):
    __tablename__ = "advisor_messages"
    __table_args__ = (
        Index("ix_advisor_msg_conv_id", "conversation_id", "id"),
        Index("ix_advisor_msg_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("advisor_conversations.id", ondelete="CASCADE")
    )
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZ)
    status: Mapped[str] = mapped_column(String(16), default="ok")  # ok|degraded|error|fixed
    intent: Mapped[str | None] = mapped_column(String(32))
    verdict: Mapped[str | None] = mapped_column(String(32))
    analysis_id: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), default=Decimal(0))


class Analysis(AppBase):
    __tablename__ = "advisor_analyses"
    __table_args__ = (
        Index("ix_advisor_analysis_user_created", "user_id", "created_at"),
        Index("ix_advisor_analysis_conv", "conversation_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("advisor_conversations.id", ondelete="CASCADE")
    )
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(TZ)
    as_of: Mapped[datetime] = mapped_column(TZ)
    schema_version: Mapped[str] = mapped_column(String(32))
    request_id: Mapped[str] = mapped_column(String(64))
    intent: Mapped[str] = mapped_column(String(32))
    symbols: Mapped[list[str]] = mapped_column(JSONB, default=list)
    horizon: Mapped[str | None] = mapped_column(String(16))
    verdict: Mapped[str] = mapped_column(String(32))
    reasons: Mapped[list[str]] = mapped_column(JSONB, default=list)
    contradictions: Mapped[list[str]] = mapped_column(JSONB, default=list)
    plan: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    cards: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    notices: Mapped[list[str]] = mapped_column(JSONB, default=list)
    trace: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    degraded: Mapped[bool] = mapped_column(Boolean, default=False)


class Preference(AppBase):
    __tablename__ = "advisor_preferences"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    risk_tolerance: Mapped[str | None] = mapped_column(String(8))
    horizons: Mapped[list[str]] = mapped_column(JSONB, default=list)
    fno_allowed: Mapped[bool | None] = mapped_column(Boolean)
    max_position_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    source_message_id: Mapped[int | None] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(TZ)


class Feedback(AppBase):
    __tablename__ = "advisor_feedback"
    __table_args__ = (UniqueConstraint("user_id", "message_id", name="uq_advisor_feedback"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    message_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("advisor_messages.id", ondelete="CASCADE")
    )
    rating: Mapped[int] = mapped_column(SmallInteger)  # 1 or -1
    reason: Mapped[str | None] = mapped_column(String(24))
    comment: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(TZ)
