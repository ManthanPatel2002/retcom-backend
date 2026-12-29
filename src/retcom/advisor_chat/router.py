"""Advisor chat API, under /api/v1/advisor (docs/advisor-chat/API.md).

POST /advisor/chat streams advisor-event.v1 as Server-Sent Events (``event: <type>``).
Every route needs a signed-in user (CurrentUser also checks CSRF on writes). Conversations,
analyses, messages and preferences are owner-scoped: another user's id answers 404.
Errors are generic; details go to the server log with the request id. PAPER/RESEARCH ONLY:
nothing here places orders."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from retcom_market.advisor import db as adb
from retcom_market.llm.router import chat_budget
from sqlalchemy.orm import Session

from retcom.advisor_api.service import style_of
from retcom.advisor_chat import events as ev
from retcom.advisor_chat import memory, ops, orchestrator
from retcom.advisor_chat.intents import INTENTS, Horizon, Idea
from retcom.advisor_chat.models import Conversation
from retcom.advisor_chat.tools import ToolContext, specs
from retcom.advisor_chat.tools.strategies import REC_ID
from retcom.auth.deps import CurrentUser
from retcom.config import Settings, get_settings
from retcom.db import SessionDep
from retcom.llm import advisor_provider, chat_model, configured
from retcom.llm.provider import LLMProvider
from retcom.request_id import pick
from retcom.trading.bridge import RedisDep

log = logging.getLogger("retcom.advisor_chat")
router = APIRouter(prefix="/advisor", tags=["advisor-chat"])
SettingsDep = Annotated[Settings, Depends(get_settings)]
ConvId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
IdPath = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]

SPECIALISTS = (
    {
        "id": "technical",
        "label": "Technical",
        "tool": "get_technicals",
        "covers": "trend, momentum, volatility, relative strength, support and resistance, ATR stops",
    },
    {
        "id": "fundamental",
        "label": "Fundamental",
        "tool": "get_fundamentals",
        "covers": "growth, ROCE, cash conversion, debt, valuation from filed annual data",
    },
    {
        "id": "news",
        "label": "News",
        "tool": "get_news",
        "covers": "recent company news, scheduled events, feed health",
    },
    {
        "id": "fundtech",
        "label": "Fund + Tech",
        "tool": "get_fundtech",
        "covers": "quality shortlist timed with a technical setup (fixed thresholds)",
    },
    {
        "id": "options",
        "label": "Options",
        "tool": "get_option_chain",
        "covers": "PCR, max pain, OI walls, IV, liquidity, defined-risk structures",
    },
)


# ── dependencies (tests override these) ─────────────────────────────────────────────────────────
def clock() -> datetime:
    return datetime.now(UTC)


NowDep = Annotated[datetime, Depends(clock)]


def provider_factory() -> Callable[[], LLMProvider]:
    return lambda: ops.GuardedProvider(advisor_provider())


@lru_cache(maxsize=1)
def _knowledge() -> Any:
    try:
        from retcom_market.rag.service import KnowledgeSearch

        return KnowledgeSearch()
    except Exception as e:  # noqa: BLE001 - a broken RAG config must not break the chat
        log.warning("knowledge search unavailable: %s", type(e).__name__)
        return None


def knowledge(settings: SettingsDep) -> Any:
    k = _knowledge() if settings.advisor_rag_enabled else None
    return ops.GuardedKnowledge(k) if k is not None else None


ProviderDep = Annotated[Callable[[], LLMProvider], Depends(provider_factory)]
KnowledgeDep = Annotated[Any, Depends(knowledge)]


# ── bodies ──────────────────────────────────────────────────────────────────────────────────────
class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ChatIn(_In):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: ConvId | None = None
    rec_id: str | None = Field(default=None, pattern=REC_ID)  # the idea open on the page


class FeedbackIn(_In):
    message_id: int = Field(gt=0)
    rating: Literal[1, -1]
    reason: Literal["wrong_data", "not_helpful", "unsafe", "too_long", "other"] | None = None
    comment: str | None = Field(default=None, max_length=500)


def sse(e: BaseModel) -> str:
    data = e.model_dump(mode="json")
    return f"event: {data['type']}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _conv(c: Conversation) -> dict[str, Any]:
    return {
        "id": c.id,
        "title": c.title,
        "created_at": c.created_at.isoformat(),
        "updated_at": c.updated_at.isoformat(),
        "active_symbols": c.active_symbols,
        "message_count": c.message_count,
    }


def _idea(db: Session, rec_id: str | None) -> Idea | None:
    if rec_id is None:
        return None
    r = db.get(adb.Recommendation, rec_id)
    if r is None:
        raise HTTPException(404, "Idea not found.")
    horizons: dict[str, Horizon] = {
        "intraday": "intraday",
        "swing": "swing",
        "long_term": "long_term",
    }
    return Idea(r.id, r.symbol, horizons.get(style_of(r)))


# ── chat ────────────────────────────────────────────────────────────────────────────────────────
@router.post("/chat")
async def chat(
    body: ChatIn,
    request: Request,
    user: CurrentUser,
    db: SessionDep,
    r: RedisDep,
    settings: SettingsDep,
    make_provider: ProviderDep,
    kb: KnowledgeDep,
    now: NowDep,
) -> StreamingResponse:
    rid = getattr(request.state, "request_id", None) or pick(None)
    idea = _idea(db, body.rec_id)
    try:
        await memory.check_limits(db, r, settings, user.id, now)
        conv = memory.start(db, user.id, body.conversation_id, body.message, now)
    except memory.LimitReached as e:
        ops.METRICS.limited()
        raise HTTPException(429, e.message) from None
    except memory.LimitsUnavailable:
        log.warning("advisor chat refused: rate-limit store unavailable (request %s)", rid)
        raise HTTPException(
            503, "The advisor is unavailable right now. Please try later."
        ) from None
    except memory.NotFound:
        raise HTTPException(404, "Conversation not found.") from None
    hist = memory.history(db, conv)
    user_msg = memory.add_user_message(db, conv, body.message, now)
    prefs = memory.validation_prefs(memory.get_preferences(db, user.id))
    db.commit()
    conv_id, uid, umid, active = conv.id, user.id, user_msg.id, list(conv.active_symbols)
    role: Literal["user", "admin"] = "admin" if user.role == "admin" else "user"
    bind = db.get_bind()

    async def events() -> AsyncIterator[str]:
        t0 = time.monotonic()
        degraded = False
        state = orchestrator.TurnState()
        req = orchestrator.TurnRequest(body.message, conv_id, rid, hist, active, idea)
        saved = False
        with Session(bind) as s:
            ctx = ToolContext(
                db=s,
                user_id=uid,
                role=role,
                now=now,
                redis=r,
                knowledge=kb,
                md_data_dir=settings.advisor_md_data_dir,
                extras={"preferences": prefs},
            )

            def on_pref(text: str) -> str:
                upd = memory.parse_preferences(text)
                if not upd.empty():
                    memory.apply_preferences(s, uid, upd, umid, now)
                    s.commit()
                return memory.preference_reply(upd)

            def save() -> tuple[str | None, str | None]:
                try:
                    c = s.get(Conversation, conv_id)
                    if c is None:  # deleted while answering
                        return None, None
                    msg, an = memory.save_turn(s, c, req, state, now)
                    s.commit()
                    return str(msg.id), an.id if an else None
                except Exception as e:  # noqa: BLE001 - never break the stream on a save error
                    s.rollback()
                    log.error("advisor turn not saved (request %s): %s", rid, type(e).__name__)
                    return None, None

            try:
                async for e in orchestrator.safe_turn(
                    req, ctx, settings, make_provider, state, on_pref
                ):
                    if isinstance(e, ev.Done | ev.ErrorEv):
                        degraded = isinstance(e, ev.Done) and e.degraded
                        mid, aid = save()
                        saved = True
                        if isinstance(e, ev.Done):
                            e = e.model_copy(update={"message_id": mid, "analysis_id": aid})
                    yield sse(e)
            finally:
                if not saved:  # client went away: keep usage for the limits, mark as error
                    state.error_code = state.error_code or "cancelled"
                    save()
                _observe(state, rid, conv_id, degraded, time.monotonic() - t0)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Request-ID": rid},
    )


def _observe(
    state: orchestrator.TurnState, rid: str, conv_id: str, degraded: bool, seconds: float
) -> None:
    """Metrics and one log line per turn; never the message text."""
    verdict = (
        state.agg.verdict
        if state.agg
        else ("not_applicable" if state.final_text and not state.error_code else None)
    )
    steps = [(t.tool, t.status) for t in state.trace]
    intent = state.intent.intent if state.intent else None
    ops.METRICS.turn(
        intent=intent,
        verdict=verdict,
        degraded=degraded,
        error_code=state.error_code,
        steps=steps,
        usage=state.usage,
        cost_usd=state.cost_usd,
        seconds=seconds,
    )
    ops.log_turn(
        {
            "request_id": rid,
            "conversation_id": conv_id,
            "intent": intent,
            "verdict": verdict,
            "degraded": degraded,
            "error_code": state.error_code,
            "steps": [f"{t}:{st}" for t, st in steps],
            "input_tokens": state.usage.input_tokens,
            "output_tokens": state.usage.output_tokens,
            "cost_usd": str(state.cost_usd),
            "seconds": round(seconds, 2),
        }
    )


@router.get("/health")
async def health(
    user: CurrentUser, db: SessionDep, r: RedisDep, settings: SettingsDep, kb: KnowledgeDep
) -> dict[str, Any]:
    """Readiness of what the chat depends on (no secrets, no counts)."""
    try:
        redis_ok = bool(await r.ping())
    except Exception:  # noqa: BLE001 - report, never crash the health check
        redis_ok = False
    return ops.readiness(db, kb, redis_ok)


@router.get("/metrics")
def metrics(user: CurrentUser) -> dict[str, Any]:
    """Admin only: in-process counters (turns, verdicts, step statuses, latency, tokens, cost)."""
    if user.role != "admin":
        raise HTTPException(403, "Only an admin can read metrics.")
    return ops.METRICS.snapshot()


@router.get("/chat/quota")
def chat_quota(
    user: CurrentUser, db: SessionDep, settings: SettingsDep, now: NowDep
) -> dict[str, Any]:
    q = memory.quota(db, settings, user.id, now)
    ai = chat_budget(db, now)
    ready = configured()
    return {
        "configured": ready,
        "provider": "openrouter",
        "model": chat_model(),
        # why the next answer would be a plain summary, if it would
        "writer": "no_key"
        if not ready
        else "limit"
        if ai.left == 0
        else "busy"
        if ops.LLM_BREAKER.blocked
        else "ready",
        "ai_requests_today": ai.used,
        "ai_requests_limit": ai.limit,
        "ai_resets_at": ai.resets_at.isoformat(),
        "used_today": q.used_today,
        "daily_limit": q.daily_limit,
        "budget_left": q.budget_left,
    }


@router.get("/agents")
def agents(user: CurrentUser) -> dict[str, Any]:
    """What the chat can use: specialists, tools for this role, intents (no secrets)."""
    return {
        "specialists": list(SPECIALISTS),
        "tools": [{"name": t.name, "description": t.description} for t in specs(user.role)],
        "intents": list(INTENTS),
        "model": chat_model(),
        "note": "One advisor model writes the answer; the specialists are deterministic code.",
    }


# ── conversations ───────────────────────────────────────────────────────────────────────────────
@router.get("/conversations")
def list_conversations(
    user: CurrentUser,
    db: SessionDep,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    before: AwareDatetime | None = None,
) -> dict[str, Any]:
    rows = memory.list_conversations(db, user.id, limit, before)
    nxt = rows[-1].updated_at.isoformat() if len(rows) == limit else None
    return {"items": [_conv(c) for c in rows], "next_before": nxt}


@router.get("/conversations/{conv_id}")
def get_conversation(
    conv_id: IdPath,
    user: CurrentUser,
    db: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before_id: Annotated[int | None, Query(gt=0)] = None,
) -> dict[str, Any]:
    try:
        c = memory.get_conversation(db, user.id, conv_id)
    except memory.NotFound:
        raise HTTPException(404, "Conversation not found.") from None
    msgs = memory.list_messages(db, c, limit, before_id)
    return {
        **_conv(c),
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "created_at": m.created_at.isoformat(),
                "status": m.status,
                "intent": m.intent,
                "verdict": m.verdict,
                "analysis_id": m.analysis_id,
            }
            for m in msgs
        ],
        "next_before_id": msgs[0].id if len(msgs) == limit else None,
    }


@router.delete("/conversations/{conv_id}", status_code=204)
def delete_conversation(conv_id: IdPath, user: CurrentUser, db: SessionDep) -> Response:
    try:
        memory.delete_conversation(db, user.id, conv_id)
    except memory.NotFound:
        raise HTTPException(404, "Conversation not found.") from None
    db.commit()
    return Response(status_code=204)


@router.delete("/conversations")
def delete_all_conversations(user: CurrentUser, db: SessionDep) -> dict[str, int]:
    n = memory.delete_all_conversations(db, user.id)
    db.commit()
    return {"deleted": n}


@router.get("/analysis/{analysis_id}")
def get_analysis(
    analysis_id: IdPath,
    user: CurrentUser,
    db: SessionDep,
) -> dict[str, Any]:
    try:
        a = memory.get_analysis(db, user.id, analysis_id)
    except memory.NotFound:
        raise HTTPException(404, "Analysis not found.") from None
    return {
        "id": a.id,
        "conversation_id": a.conversation_id,
        "created_at": a.created_at.isoformat(),
        "as_of": a.as_of.isoformat(),
        "schema_version": a.schema_version,
        "intent": a.intent,
        "symbols": a.symbols,
        "horizon": a.horizon,
        "verdict": a.verdict,
        "reasons": a.reasons,
        "contradictions": a.contradictions,
        "steps": a.steps,
        "evidence": a.evidence,
        "cards": a.cards,
        "notices": a.notices,
        "degraded": a.degraded,
        "note": "Historical record: prices and levels were valid at as_of only.",
    }


# ── feedback and preferences ────────────────────────────────────────────────────────────────────
@router.post("/feedback", status_code=204)
def feedback(body: FeedbackIn, user: CurrentUser, db: SessionDep, now: NowDep) -> Response:
    try:
        memory.add_feedback(
            db, user.id, body.message_id, body.rating, body.reason, body.comment, now
        )
    except memory.NotFound:
        raise HTTPException(404, "Message not found.") from None
    db.commit()
    return Response(status_code=204)


@router.get("/preferences")
def get_preferences(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    p = memory.get_preferences(db, user.id)
    if p is None:
        return {"set": False}
    return {
        "set": True,
        "risk_tolerance": p.risk_tolerance,
        "horizons": p.horizons,
        "fno_allowed": p.fno_allowed,
        "max_position_pct": None if p.max_position_pct is None else str(p.max_position_pct),
        "updated_at": p.updated_at.isoformat(),
    }


@router.delete("/preferences", status_code=204)
def delete_preferences(user: CurrentUser, db: SessionDep) -> Response:
    memory.delete_preferences(db, user.id)
    db.commit()
    return Response(status_code=204)
