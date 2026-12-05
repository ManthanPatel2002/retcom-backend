"""app.iv_history (ATM IV per underlying per day) for IV rank / percentile

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-05
"""

from collections.abc import Sequence

from alembic import op

from retcom.market.models import IvHistory

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    IvHistory.__table__.create(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]


def downgrade() -> None:
    IvHistory.__table__.drop(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]
