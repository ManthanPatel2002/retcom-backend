"""app.push_subscriptions (Web Push devices per user)

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-06
"""

from collections.abc import Sequence

from alembic import op

from retcom.prefs.models import PushSubscription

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    PushSubscription.__table__.create(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]


def downgrade() -> None:
    PushSubscription.__table__.drop(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]
