"""POST /api/v1/advisor/ask (Server-Sent Events) and GET /api/v1/advisor/ask/quota."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from retcom.ask import service as svc
from retcom.auth.deps import CurrentUser
from retcom.config import Settings, get_settings
from retcom.db import SessionDep
from retcom.trading.bridge import RedisDep

router = APIRouter(prefix="/advisor/ask", tags=["ask"])
SettingsDep = Annotated[Settings, Depends(get_settings)]
UUID_RE = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


class AskIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=3, max_length=1000)
    rec_id: str | None = Field(default=None, pattern=UUID_RE)
    symbol: str | None = Field(default=None, pattern=r"^[A-Za-z0-9&._-]{1,30}$")


def sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/quota")
def ask_quota(user: CurrentUser, db: SessionDep, settings: SettingsDep) -> dict[str, Any]:
    q = svc.quota(db, settings, user.id, datetime.now(UTC))
    key = settings.anthropic_api_key
    return {
        "configured": key is not None and bool(key.get_secret_value()),
        "model": settings.ask_model,
        "used_today": q.used_today,
        "daily_limit": q.daily_limit,
        "budget_left": q.budget_left,
    }


@router.post("")
async def ask(
    body: AskIn, user: CurrentUser, db: SessionDep, r: RedisDep, settings: SettingsDep
) -> StreamingResponse:
    now = datetime.now(UTC)
    try:
        client = svc.client(settings)
        await svc.check_limits(db, r, settings, user.id, now)
        ctx, used = svc.build_context(db, now, body.rec_id, body.symbol)
    except svc.AskError as e:
        raise HTTPException(e.status, e.message) from None
    uid = user.id

    async def events() -> AsyncIterator[str]:
        out = svc.Outcome()
        yield sse({"type": "meta", "model": settings.ask_model, "context": used})
        try:
            async for chunk in svc.stream_answer(client, settings, body.question, ctx, out):
                yield sse({"type": "text", "text": chunk})
        except Exception as e:  # noqa: BLE001 - any failure becomes a generic SSE error event
            out.status = "error"
            yield sse({"type": "error", "message": svc.friendly_error(e)})
        finally:
            svc.record(db, settings, uid, now, len(body.question), out)
        if out.status == "refusal":
            yield sse({"type": "error", "message": "Nakshatra can't help with that question."})
        yield sse({"type": "done", "status": out.status, "served_by": out.served_by})

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
