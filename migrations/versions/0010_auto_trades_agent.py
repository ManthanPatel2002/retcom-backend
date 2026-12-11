"""app.auto_trades: owner agent (multi-agent advisor; agent paper sub-accounts, kind='agent')

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 0008 creates the table from the current model, so on a fresh database the column exists.
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("auto_trades", schema="app")}
    if "agent" not in have:
        op.add_column(
            "auto_trades",
            sa.Column("agent", sa.String(40), nullable=False, server_default=""),
            schema="app",
        )


def downgrade() -> None:
    op.drop_column("auto_trades", "agent", schema="app")
