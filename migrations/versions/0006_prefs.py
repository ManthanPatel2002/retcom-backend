"""app.user_settings (risk + notification prefs) and app.alert_rules (price alerts)

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-05
"""

from collections.abc import Sequence

from alembic import op

from retcom.prefs.models import AlertRule, UserSettings

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for t in (UserSettings, AlertRule):
        t.__table__.create(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]


def downgrade() -> None:
    for t in (AlertRule, UserSettings):
        t.__table__.drop(bind=op.get_bind(), checkfirst=True)  # type: ignore[attr-defined]
