"""app.advisor_* tables for the advisor chat: conversations, messages (final text only),
analyses (audit trail of each answered turn), preferences (stated only), feedback.

Frozen definitions (docs/MIGRATIONS.md): plain columns, no model imports. Additive only.
Idempotent: on a fresh database 0003 already creates these tables from the current models
(MG-1), so each table is created only when it is missing.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "app"
TZ = sa.DateTime(timezone=True)


def _user_fk() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        "user_id",
        sa.BigInteger(),
        sa.ForeignKey("app.users.id", ondelete="CASCADE"),
        nullable=False,
    )


def upgrade() -> None:
    have = set(sa.inspect(op.get_bind()).get_table_names(schema=S))
    if "advisor_conversations" not in have:
        _conversations()
    if "advisor_messages" not in have:
        _messages()
    if "advisor_analyses" not in have:
        _analyses()
    if "advisor_preferences" not in have:
        _preferences()
    if "advisor_feedback" not in have:
        _feedback()


def _conversations() -> None:
    op.create_table(
        "advisor_conversations",
        sa.Column("id", sa.String(32), primary_key=True),
        _user_fk(),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("updated_at", TZ, nullable=False),
        sa.Column("active_symbols", JSONB(), nullable=False),
        sa.Column("last_intent", sa.String(32), nullable=True),
        sa.Column("message_count", sa.Integer(), nullable=False),
        schema=S,
    )
    op.create_index(
        "ix_advisor_conv_user_updated",
        "advisor_conversations",
        ["user_id", "updated_at"],
        schema=S,
    )


def _messages() -> None:
    op.create_table(
        "advisor_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(32),
            sa.ForeignKey("app.advisor_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        _user_fk(),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("intent", sa.String(32), nullable=True),
        sa.Column("verdict", sa.String(32), nullable=True),
        sa.Column("analysis_id", sa.String(32), nullable=True),
        sa.Column("model", sa.String(64), nullable=True),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(12, 6), nullable=False),
        schema=S,
    )
    op.create_index(
        "ix_advisor_msg_conv_id", "advisor_messages", ["conversation_id", "id"], schema=S
    )
    op.create_index(
        "ix_advisor_msg_user_created", "advisor_messages", ["user_id", "created_at"], schema=S
    )


def _analyses() -> None:
    op.create_table(
        "advisor_analyses",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(32),
            sa.ForeignKey("app.advisor_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        _user_fk(),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("as_of", TZ, nullable=False),
        sa.Column("schema_version", sa.String(32), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("intent", sa.String(32), nullable=False),
        sa.Column("symbols", JSONB(), nullable=False),
        sa.Column("horizon", sa.String(16), nullable=True),
        sa.Column("verdict", sa.String(32), nullable=False),
        sa.Column("reasons", JSONB(), nullable=False),
        sa.Column("contradictions", JSONB(), nullable=False),
        sa.Column("plan", JSONB(), nullable=False),
        sa.Column("steps", JSONB(), nullable=False),
        sa.Column("evidence", JSONB(), nullable=False),
        sa.Column("cards", JSONB(), nullable=False),
        sa.Column("notices", JSONB(), nullable=False),
        sa.Column("trace", JSONB(), nullable=False),
        sa.Column("degraded", sa.Boolean(), nullable=False),
        schema=S,
    )
    op.create_index(
        "ix_advisor_analysis_user_created",
        "advisor_analyses",
        ["user_id", "created_at"],
        schema=S,
    )
    op.create_index("ix_advisor_analysis_conv", "advisor_analyses", ["conversation_id"], schema=S)


def _preferences() -> None:
    op.create_table(
        "advisor_preferences",
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("app.users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("risk_tolerance", sa.String(8), nullable=True),
        sa.Column("horizons", JSONB(), nullable=False),
        sa.Column("fno_allowed", sa.Boolean(), nullable=True),
        sa.Column("max_position_pct", sa.Numeric(5, 2), nullable=True),
        sa.Column("source_message_id", sa.BigInteger(), nullable=True),
        sa.Column("updated_at", TZ, nullable=False),
        schema=S,
    )


def _feedback() -> None:
    op.create_table(
        "advisor_feedback",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        _user_fk(),
        sa.Column(
            "message_id",
            sa.BigInteger(),
            sa.ForeignKey("app.advisor_messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("rating", sa.SmallInteger(), nullable=False),
        sa.Column("reason", sa.String(24), nullable=True),
        sa.Column("comment", sa.String(500), nullable=True),
        sa.Column("created_at", TZ, nullable=False),
        sa.UniqueConstraint("user_id", "message_id", name="uq_advisor_feedback"),
        schema=S,
    )


def downgrade() -> None:
    have = set(sa.inspect(op.get_bind()).get_table_names(schema=S))
    for t in (
        "advisor_feedback",
        "advisor_preferences",
        "advisor_analyses",
        "advisor_messages",
        "advisor_conversations",
    ):
        if t in have:
            op.drop_table(t, schema=S)
