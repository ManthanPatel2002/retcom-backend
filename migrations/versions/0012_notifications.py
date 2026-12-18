"""app.notifications: the in-app inbox (market-intelligence Phase 4).

Frozen definitions (docs/MIGRATIONS.md): plain columns, no model imports. Additive only.
Idempotent: on a fresh database 0003 already creates this table from the current models
(MG-1), so it is created only when it is missing.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

S = "app"
TZ = sa.DateTime(timezone=True)


def upgrade() -> None:
    if "notifications" in set(sa.inspect(op.get_bind()).get_table_names(schema=S)):
        return
    op.create_table(
        "notifications",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("app.users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("severity", sa.String(8), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("body", sa.String(300), nullable=False),
        sa.Column("link", sa.String(120), nullable=False),
        sa.Column("entity_type", sa.String(24), nullable=False),
        sa.Column("entity_id", sa.String(64), nullable=False),
        sa.Column("dedup_key", sa.String(160), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("read_at", TZ, nullable=True),
        schema=S,
    )
    op.create_index(
        "ix_notifications_user_created", "notifications", ["user_id", "created_at"], schema=S
    )
    op.create_index(
        "ix_notifications_user_dedup",
        "notifications",
        ["user_id", "dedup_key", "created_at"],
        schema=S,
    )


def downgrade() -> None:
    if "notifications" in set(sa.inspect(op.get_bind()).get_table_names(schema=S)):
        op.drop_table("notifications", schema=S)
