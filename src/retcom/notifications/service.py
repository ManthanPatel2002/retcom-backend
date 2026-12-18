"""Create inbox entries with dedup + cooldown. Policy: ``defaults/notify.toml`` ([Strategy]
defaults). Only state changes call ``notify``; the cooldown stops the same key repeating."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from importlib import resources
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from retcom.auth.models import User
from retcom.notifications.models import Notification

Kind = Literal["opportunity", "risk", "provider", "job"]
Severity = Literal["info", "warning", "critical"]
KINDS: tuple[Kind, ...] = ("opportunity", "risk", "provider", "job")


@dataclass(frozen=True)
class Policy:
    cooldown: timedelta
    severity: Severity
    states: frozenset[str]


@lru_cache
def policies() -> dict[str, Policy]:
    raw = tomllib.loads(
        resources.files("retcom.notifications").joinpath("defaults/notify.toml").read_text()
    )
    out: dict[str, Policy] = {}
    for k in KINDS:
        c = raw.get(k, {})
        sev = c.get("severity", "info")
        cd = int(c.get("cooldown_s", 3600))
        if sev not in ("info", "warning", "critical") or not 0 <= cd <= 7 * 86400:
            raise ValueError(f"notify.toml: bad [{k}] severity or cooldown_s")
        out[k] = Policy(timedelta(seconds=cd), sev, frozenset(c.get("states", ())))
    return out


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def notify(
    db: Session,
    user_id: int,
    kind: Kind,
    *,
    title: str,
    body: str = "",
    link: str = "",
    entity: tuple[str, str] = ("", ""),
    dedup_key: str,
    now: datetime,
    severity: Severity | None = None,
) -> Notification | None:
    """Add one entry unless the same ``dedup_key`` was added within the kind's cooldown.
    ``link`` must be an in-app path. The caller commits."""
    if link and not (link.startswith("/") and not link.startswith("//")):
        raise ValueError("link must be an in-app path")
    p = policies()[kind]
    recent = db.scalar(
        select(Notification.id)
        .where(
            Notification.user_id == user_id,
            Notification.dedup_key == dedup_key[:160],
            Notification.created_at > now - p.cooldown,
        )
        .limit(1)
    )
    if recent is not None:
        return None
    n = Notification(
        user_id=user_id, kind=kind, severity=severity or p.severity, title=_clip(title, 120),
        body=_clip(body, 300), link=link[:120], entity_type=entity[0][:24],
        entity_id=entity[1][:64], dedup_key=dedup_key[:160], created_at=now, read_at=None,
    )  # fmt: skip
    db.add(n)
    db.flush()
    return n


def active_users(db: Session) -> list[int]:
    """Market-wide events (opportunities, providers) go to every active user."""
    return list(db.scalars(select(User.id).where(User.active).order_by(User.id)))


def admins(db: Session) -> list[int]:
    """System events (job failures) go to active admins only."""
    return list(
        db.scalars(select(User.id).where(User.active, User.role == "admin").order_by(User.id))
    )
