"""/api/v1/notifications: the signed-in user's inbox (own rows only)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, update

from retcom.auth.deps import CurrentUser
from retcom.db import SessionDep
from retcom.notifications.models import Notification
from retcom.notifications.service import Kind

router = APIRouter(prefix="/notifications", tags=["notifications"])


def out(n: Notification) -> dict[str, Any]:
    return {
        "id": n.id, "kind": n.kind, "severity": n.severity, "title": n.title, "body": n.body,
        "link": n.link or None, "entity_type": n.entity_type or None,
        "entity_id": n.entity_id or None, "created_at": n.created_at.isoformat(),
        "read_at": n.read_at.isoformat() if n.read_at else None,
    }  # fmt: skip


@router.get("")
def list_notifications(
    user: CurrentUser,
    db: SessionDep,
    kind: Kind | None = None,
    unread: bool = False,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before_id: Annotated[int | None, Query(ge=1)] = None,
) -> dict[str, Any]:
    n = Notification
    q = select(n).where(n.user_id == user.id)
    if kind is not None:
        q = q.where(n.kind == kind)
    if unread:
        q = q.where(n.read_at.is_(None))
    if before_id is not None:
        q = q.where(n.id < before_id)
    rows = db.scalars(q.order_by(n.id.desc()).limit(limit)).all()
    unread_n = db.scalar(
        select(func.count()).select_from(n).where(n.user_id == user.id, n.read_at.is_(None))
    )
    return {"items": [out(r) for r in rows], "unread": int(unread_n or 0)}


class ReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=200)
    all: bool = False


@router.post("/read")
def mark_read(body: ReadIn, user: CurrentUser, db: SessionDep) -> dict[str, int]:
    if not body.all and not body.ids:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "give ids or all")
    n = Notification
    q = update(n).where(n.user_id == user.id, n.read_at.is_(None))
    if not body.all:
        q = q.where(n.id.in_(body.ids))
    res = db.execute(q.values(read_at=datetime.now(UTC)))
    db.commit()
    return {"updated": int(getattr(res, "rowcount", 0) or 0)}


@router.delete("/{nid}", status_code=status.HTTP_204_NO_CONTENT)
def delete_notification(nid: Annotated[int, Path(ge=1)], user: CurrentUser, db: SessionDep) -> None:
    row = db.get(Notification, nid)
    if row is None or row.user_id != user.id:  # someone else's row looks the same as none
        raise HTTPException(404, "not found")
    db.delete(row)
    db.commit()
