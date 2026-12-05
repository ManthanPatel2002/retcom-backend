"""app.ask_log for Ask Nakshatra usage (rate limit + monthly budget)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-05
"""

from collections.abc import Sequence

from alembic import op

from retcom.ask.models import AskLog

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    AskLog.__table__.create(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]


def downgrade() -> None:
    AskLog.__table__.drop(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]
