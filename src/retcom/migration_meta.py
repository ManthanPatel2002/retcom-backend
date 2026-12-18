"""What the backend Alembic chain owns (workspace docs/MIGRATIONS.md).

Two independent chains share one Postgres database and never touch each other's schemas:
- backend (this repo): schemas ``public`` (instruments), ``app`` and ``paper``; version table
  ``public.alembic_version``.
- stock-market: schemas ``news``, ``advisor``, ``md``, ``hist``; version table
  ``news.alembic_version``.
There are no foreign keys between the two. Used by migrations/env.py (autogenerate) and by
tests/test_migrations_integrity.py (drift check), so both see the same models.
"""

from __future__ import annotations

from sqlalchemy import MetaData

OWNED_SCHEMAS = frozenset({"public", "app", "paper"})


def target_metadata() -> list[MetaData]:
    """Every backend model's metadata (models are split over three declarative bases)."""
    from retcom import models  # noqa: F401  (registers instruments on Base.metadata)
    from retcom.advisor_chat import models as _chat  # noqa: F401
    from retcom.ask import models as _ask  # noqa: F401
    from retcom.auth.models import metadata as app_md
    from retcom.autopaper import models as _auto  # noqa: F401
    from retcom.db import Base
    from retcom.market import models as _market  # noqa: F401
    from retcom.notifications import models as _notif  # noqa: F401
    from retcom.paper.models import metadata as paper_md
    from retcom.prefs import models as _prefs  # noqa: F401

    return [Base.metadata, app_md, paper_md]


def include_name(name: str | None, type_: str, parent_names: object) -> bool:
    """Autogenerate looks only at this chain's schemas (not stock-market's, not Timescale's)."""
    if type_ == "schema":
        return (name or "public") in OWNED_SCHEMAS
    return name != "alembic_version"
