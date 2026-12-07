"""app.auto_trades: strategy_id + option basket legs (per-strategy auto paper accounts)

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 0008 creates the table from the current model, so on a fresh database the columns exist.
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("auto_trades", schema="app")}
    if "strategy_id" not in have:
        op.add_column(
            "auto_trades",
            sa.Column("strategy_id", sa.String(40), nullable=False, server_default=""),
            schema="app",
        )
    if "legs" not in have:
        op.add_column(
            "auto_trades",
            sa.Column("legs", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
            schema="app",
        )


def downgrade() -> None:
    op.drop_column("auto_trades", "legs", schema="app")
    op.drop_column("auto_trades", "strategy_id", schema="app")
