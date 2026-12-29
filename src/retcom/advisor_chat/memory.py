"""Conversation memory for the advisor chat (tables in ``models``).

Rules (plan M8, DPDP minimisation):
- Every read and write is scoped to the user: another user's id is "not found".
- Messages hold final text only. Analyses keep the audit trail (plan, statuses, verdict, evidence
  refs, cards); they are history, never reused as current prices (each turn fetches again).
- Preferences: only what the user stated, parsed by fixed rules, with the source message id.
  Nothing is inferred. Users can list and delete preferences and conversations (hard delete).
- Limits: per minute (Redis), per day (assistant messages) and a global monthly USD cap."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from redis.exceptions import RedisError
from retcom_market.validation.models import Preferences
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from retcom.advisor_chat import privacy
from retcom.advisor_chat.models import Analysis, Conversation, Feedback, Message, Preference
from retcom.advisor_chat.orchestrator import TurnRequest, TurnState
from retcom.auth.service import audit
from retcom.config import Settings

ANALYSIS_SCHEMA = "advisor-analysis.v1"
HISTORY_TURNS = 6
ASSISTANT_CHARS = 4000
TITLE_CHARS = 80
IST_OFFSET = timedelta(hours=5, minutes=30)


class NotFound(Exception):
    """The object does not exist or belongs to someone else (the API answers 404 for both)."""


class LimitsUnavailable(Exception):
    """Redis is down: per-minute limits cannot be checked, so no new turn starts (fail closed)."""


class LimitReached(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def new_id() -> str:
    return secrets.token_hex(16)


# ── conversations and messages ──────────────────────────────────────────────────────────────────
def get_conversation(db: Session, user_id: int, conv_id: str) -> Conversation:
    c = db.get(Conversation, conv_id)
    if c is None or c.user_id != user_id:
        raise NotFound
    return c


def start(db: Session, user_id: int, conv_id: str | None, text: str, now: datetime) -> Conversation:
    if conv_id is not None:
        return get_conversation(db, user_id, conv_id)
    title = " ".join(text.split())[:TITLE_CHARS] or "New chat"
    c = Conversation(
        id=new_id(),
        user_id=user_id,
        title=title,
        created_at=now,
        updated_at=now,
        active_symbols=[],
        last_intent=None,
        message_count=0,
    )
    db.add(c)
    db.flush()
    return c


def history(db: Session, conv: Conversation, turns: int = HISTORY_TURNS) -> list[dict[str, Any]]:
    """The last ``turns`` exchanges as API messages (text only, oldest first)."""
    rows = list(
        db.scalars(
            select(Message)
            .where(Message.conversation_id == conv.id, Message.status != "error")
            .order_by(Message.id.desc())
            .limit(turns * 2)
        )
    )[::-1]
    while rows and rows[0].role != "user":
        rows.pop(0)
    out: list[dict[str, Any]] = []
    for m in rows:
        text = m.content if m.role == "user" else privacy.clean_text(m.content[:ASSISTANT_CHARS])
        if out and out[-1]["role"] == m.role:  # keep strict user/assistant alternation
            out[-1]["content"][0]["text"] += "\n\n" + text
        else:
            out.append({"role": m.role, "content": [{"type": "text", "text": text}]})
    if out and out[-1]["role"] == "user":
        out.pop()  # an unanswered question would break alternation with the new one
    return out


def add_user_message(db: Session, conv: Conversation, text: str, now: datetime) -> Message:
    m = Message(
        conversation_id=conv.id,
        user_id=conv.user_id,
        role="user",
        content=text,
        created_at=now,
        status="ok",
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cost_usd=Decimal(0),
    )
    db.add(m)
    conv.message_count += 1
    conv.updated_at = now
    db.flush()
    return m


STOPPED = "Stopped before the answer was finished."
FAILED = "Something went wrong. Please try again."


def save_turn(
    db: Session,
    conv: Conversation,
    req: TurnRequest,
    state: TurnState,
    now: datetime,
) -> tuple[Message, Analysis | None]:
    """Store the answer (final text + usage) and, when data was used, the analysis record."""
    analysis = None
    intent = state.intent.intent if state.intent else None
    if state.plan is not None and state.agg is not None:
        rows = {t.step_id: t for t in state.trace}
        steps = []
        for s in state.plan.steps:
            r, t = state.results.get(s.id), rows.get(s.id)
            steps.append(
                {
                    "id": s.id,
                    "tool": s.tool,
                    "kind": s.kind,
                    "agent": s.agent,
                    "args": s.args,
                    "status": t.status if t else "not_run",
                    "error_code": r.error_code if r else None,
                    "duration_ms": t.duration_ms if t else None,
                    "as_of": r.as_of.isoformat() if r and r.as_of else None,
                    "stale": r.stale if r else None,
                    "missing": r.missing if r else [],
                }
            )
        analysis = Analysis(
            id=new_id(),
            conversation_id=conv.id,
            user_id=conv.user_id,
            created_at=now,
            as_of=now,
            schema_version=ANALYSIS_SCHEMA,
            request_id=req.request_id[:64],
            intent=state.plan.intent,
            symbols=state.plan.symbols,
            horizon=state.plan.horizon,
            verdict=state.agg.verdict,
            reasons=state.agg.reasons,
            contradictions=state.agg.contradictions,
            plan=[{"id": s.id, "tool": s.tool, "wave": s.wave} for s in state.plan.steps],
            steps=steps,
            evidence=[c.model_dump(mode="json") for c in state.agg.evidence.by_ref.values()],
            cards=[c.model_dump(mode="json") for c in state.cards],
            notices=list(dict.fromkeys(state.agg.notices + state.synth.notices)),
            trace={
                "llm": state.synth.llm_trace,
                "tool_calls": state.synth.tool_calls,
                "rewrites": state.synth.rewrites,
                "intent_source": state.intent.source if state.intent else None,
                "dropped": state.plan.dropped,
            },
            degraded=state.synth.degraded,
        )
        db.add(analysis)
    status = "error" if state.error_code else ("degraded" if state.synth.degraded else "ok")
    u, trace = state.usage, state.synth.llm_trace
    msg = Message(
        conversation_id=conv.id,
        user_id=conv.user_id,
        role="assistant",
        content=state.final_text or (STOPPED if state.error_code == "cancelled" else FAILED),
        created_at=now,
        status=status,
        intent=intent,
        verdict=state.agg.verdict if state.agg else None,
        analysis_id=analysis.id if analysis else None,
        model=str(trace[-1]["served_by"])[:64] if trace else None,  # the model that answered
        input_tokens=u.input_tokens,
        output_tokens=u.output_tokens,
        cache_read_tokens=u.cache_read_tokens,
        cost_usd=state.cost_usd,
    )
    db.add(msg)
    conv.message_count += 1
    conv.updated_at = now
    if intent:
        conv.last_intent = intent
    if state.intent and state.intent.symbols:
        conv.active_symbols = state.intent.symbols[:4]
    db.flush()
    return msg, analysis


def list_conversations(
    db: Session, user_id: int, limit: int, before: datetime | None
) -> list[Conversation]:
    q = select(Conversation).where(Conversation.user_id == user_id)
    if before is not None:
        q = q.where(Conversation.updated_at < before)
    return list(db.scalars(q.order_by(Conversation.updated_at.desc()).limit(limit)))


def list_messages(
    db: Session, conv: Conversation, limit: int, before_id: int | None
) -> list[Message]:
    q = select(Message).where(Message.conversation_id == conv.id)
    if before_id is not None:
        q = q.where(Message.id < before_id)
    return list(db.scalars(q.order_by(Message.id.desc()).limit(limit)))[::-1]


def delete_conversation(db: Session, user_id: int, conv_id: str) -> None:
    c = get_conversation(db, user_id, conv_id)
    db.delete(c)  # FK cascade removes messages, analyses and feedback
    audit(db, user_id, "advisor_conversation_deleted", {"conversation_id": conv_id})
    db.flush()


def delete_all_conversations(db: Session, user_id: int) -> int:
    ids = list(db.scalars(select(Conversation.id).where(Conversation.user_id == user_id)))
    if ids:
        db.execute(delete(Conversation).where(Conversation.id.in_(ids)))
    audit(db, user_id, "advisor_conversations_deleted_all", {"count": len(ids)})
    return len(ids)


def get_analysis(db: Session, user_id: int, analysis_id: str) -> Analysis:
    a = db.get(Analysis, analysis_id)
    if a is None or a.user_id != user_id:
        raise NotFound
    return a


# ── preferences (stated only) ───────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class PrefUpdate:
    risk_tolerance: Literal["low", "medium", "high"] | None = None
    horizons: tuple[str, ...] = ()
    fno_allowed: bool | None = None
    max_position_pct: Decimal | None = None

    def empty(self) -> bool:
        return (
            self.risk_tolerance is None
            and not self.horizons
            and self.fno_allowed is None
            and self.max_position_pct is None
        )


_RISK = (
    ("low", r"\b(conservative|low[- ]risk|risk[- ]averse|safe investor)\b"),
    ("medium", r"\b(moderate|medium[- ]risk|balanced)\b"),
    ("high", r"\b(aggressive|high[- ]risk|risk[- ]taker)\b"),
)
_HORIZON = (
    (
        "long_term",
        (
            r"\b(long[- ]term (investor|investing|only)|invest for (years|the long term)|"
            r"buy and hold)\b"
        ),
    ),
    ("swing", r"\b(swing trader|i (do|trade) swing|swing trades? only)\b"),
    ("intraday", r"\b(intraday trader|day trader|i (do|trade) intraday)\b"),
)
_NO_FNO = re.compile(
    r"\b(no|avoid|don'?t (do|trade|want)|do not (do|trade|want)|never)\b.{0,12}"
    r"\b(f&o|fno|futures|options|derivatives)\b",
    re.IGNORECASE,
)
_YES_FNO = re.compile(r"\bi (do |also )?trade (f&o|fno|options|futures)\b", re.IGNORECASE)
_MAX_POS = re.compile(
    r"\bmax(?:imum)?\s+(\d{1,2}(?:\.\d+)?)\s?%\s*(?:per|in one|in a single)\s+"
    r"(?:stock|position|share|trade)\b",
    re.IGNORECASE,
)


def parse_preferences(text: str) -> PrefUpdate:
    risk = next((v for v, rx in _RISK if re.search(rx, text, re.IGNORECASE)), None)
    horizons = tuple(v for v, rx in _HORIZON if re.search(rx, text, re.IGNORECASE))
    fno = False if _NO_FNO.search(text) else (True if _YES_FNO.search(text) else None)
    m = _MAX_POS.search(text)
    pct = Decimal(m.group(1)) if m and Decimal(0) < Decimal(m.group(1)) <= 100 else None
    return PrefUpdate(risk, horizons, fno, pct)  # type: ignore[arg-type]


def get_preferences(db: Session, user_id: int) -> Preference | None:
    return db.get(Preference, user_id)


def apply_preferences(
    db: Session, user_id: int, upd: PrefUpdate, source_message_id: int | None, now: datetime
) -> Preference:
    p = db.get(Preference, user_id)
    if p is None:
        p = Preference(user_id=user_id, horizons=[], updated_at=now)
        db.add(p)
    if upd.risk_tolerance is not None:
        p.risk_tolerance = upd.risk_tolerance
    if upd.horizons:
        p.horizons = list(upd.horizons)
    if upd.fno_allowed is not None:
        p.fno_allowed = upd.fno_allowed
    if upd.max_position_pct is not None:
        p.max_position_pct = upd.max_position_pct
    p.source_message_id = source_message_id
    p.updated_at = now
    audit(
        db,
        user_id,
        "advisor_preferences_set",
        {"fields": [k for k, v in vars(upd).items() if v not in (None, ())]},
    )
    db.flush()
    return p


def delete_preferences(db: Session, user_id: int) -> bool:
    p = db.get(Preference, user_id)
    if p is None:
        return False
    db.delete(p)
    audit(db, user_id, "advisor_preferences_deleted", {})
    db.flush()
    return True


def preference_reply(upd: PrefUpdate) -> str:
    if upd.empty():
        return (
            "I couldn't find a preference I can save. I can remember your risk level "
            "(low, medium or high), your horizon (intraday, swing, long term), whether you "
            "trade F&O, and a maximum % per position."
        )
    parts = []
    if upd.risk_tolerance:
        parts.append(f"risk tolerance {upd.risk_tolerance}")
    if upd.horizons:
        parts.append("horizon " + ", ".join(h.replace("_", " ") for h in upd.horizons))
    if upd.fno_allowed is not None:
        parts.append("F&O " + ("yes" if upd.fno_allowed else "no"))
    if upd.max_position_pct is not None:
        parts.append(f"max {upd.max_position_pct}% per position")
    return (
        "Saved: " + "; ".join(parts) + ". I use only what you tell me. You can view or "
        "delete these preferences at any time."
    )


def validation_prefs(p: Preference | None) -> Preferences:
    if p is None:
        return Preferences()
    return Preferences(
        risk_tolerance=p.risk_tolerance,
        horizons=tuple(p.horizons),
        fno_allowed=p.fno_allowed,
        max_position_pct=p.max_position_pct,
    )


# ── feedback ────────────────────────────────────────────────────────────────────────────────────
def add_feedback(
    db: Session,
    user_id: int,
    message_id: int,
    rating: int,
    reason: str | None,
    comment: str | None,
    now: datetime,
) -> Feedback:
    m = db.get(Message, message_id)
    if m is None or m.user_id != user_id or m.role != "assistant":
        raise NotFound
    f = db.scalars(
        select(Feedback).where(Feedback.user_id == user_id, Feedback.message_id == message_id)
    ).first()
    if f is None:
        f = Feedback(user_id=user_id, message_id=message_id, rating=rating, created_at=now)
        db.add(f)
    f.rating, f.reason, f.comment, f.created_at = rating, reason, comment, now
    db.flush()
    return f


# ── limits ──────────────────────────────────────────────────────────────────────────────────────
def ist_day_start(now: datetime) -> datetime:
    local = now + IST_OFFSET
    return local.replace(hour=0, minute=0, second=0, microsecond=0) - IST_OFFSET


def month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


@dataclass(frozen=True)
class Quota:
    used_today: int
    daily_limit: int
    month_cost_usd: Decimal
    monthly_cap_usd: Decimal

    @property
    def budget_left(self) -> bool:
        return self.month_cost_usd < self.monthly_cap_usd


def quota(db: Session, settings: Settings, user_id: int, now: datetime) -> Quota:
    used = db.scalar(
        select(func.count())
        .select_from(Message)
        .where(
            Message.user_id == user_id,
            Message.role == "assistant",
            Message.created_at >= ist_day_start(now),
        )
    )
    month = db.scalar(
        select(func.coalesce(func.sum(Message.cost_usd), 0)).where(
            Message.role == "assistant", Message.created_at >= month_start(now)
        )
    )
    return Quota(
        int(used or 0),
        settings.advisor_daily_limit,
        Decimal(month or 0),
        settings.advisor_monthly_usd_cap,
    )


async def check_limits(
    db: Session, redis: Any, settings: Settings, user_id: int, now: datetime
) -> None:
    key = f"advisor:min:{user_id}:{int(now.timestamp()) // 60}"
    try:
        n = await redis.incr(key)
        if n == 1:
            await redis.expire(key, 120)
    except (RedisError, OSError):
        raise LimitsUnavailable from None
    if n > settings.advisor_per_minute:
        raise LimitReached("Too many messages this minute. Please wait a moment.")
    q = quota(db, settings, user_id, now)
    if q.used_today >= q.daily_limit:
        raise LimitReached(f"Daily limit of {q.daily_limit} answers reached. Resets at 00:00 IST.")
    if not q.budget_left:
        raise LimitReached("The monthly advisor budget is used up. It resets next month.")
