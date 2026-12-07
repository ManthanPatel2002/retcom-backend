"""app.auto_trades (auto paper trading log)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-07
"""

from collections.abc import Sequence

from alembic import op

from retcom.autopaper.models import AutoTrade

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    AutoTrade.__table__.create(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]


def downgrade() -> None:
    AutoTrade.__table__.drop(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]
