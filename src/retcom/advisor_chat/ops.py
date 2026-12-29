"""Operations for the advisor chat (M14): circuit breakers for Qdrant and the model, in-process
metrics, readiness checks and one structured log line per turn. No message text is logged or
counted; costs are Decimal USD. Counters are per process (reset on restart)."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from retcom.advisor_chat.models import Conversation
from retcom.llm import chat_model, configured
from retcom.llm.provider import LLMError, LLMProvider, M
from retcom.llm.types import Effort, StreamEvent, ToolSpec, Usage

log = logging.getLogger("retcom.advisor_chat")
State = Literal["closed", "open", "half_open"]
TRANSIENT = frozenset({"rate_limited", "overloaded", "connection", "timeout", "provider_error"})
LATENCY_BUCKETS_S = (2, 5, 10, 30, 60)


class BreakerOpen(ConnectionError):
    """The dependency failed repeatedly; calls are skipped until the cool-down ends."""


class Breaker:
    """Closed -> open after ``threshold`` consecutive failures; after ``cooldown_s`` one trial call
    (half-open) decides between closed and open again. Thread-safe (knowledge runs in a thread)."""

    def __init__(
        self,
        name: str,
        threshold: int = 3,
        cooldown_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name, self.threshold, self.cooldown_s, self._clock = name, threshold, cooldown_s, clock
        self._lock = threading.Lock()
        self.state: State = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.trips = 0

    def allow(self) -> bool:
        with self._lock:
            if self.state == "open" and self._clock() - self.opened_at >= self.cooldown_s:
                self.state = "half_open"
                return True
            return self.state != "open"

    @property
    def blocked(self) -> bool:
        """Calls are being skipped now (``state`` stays "open" until the next call tries again)."""
        with self._lock:
            return self.state == "open" and self._clock() - self.opened_at < self.cooldown_s

    def success(self) -> None:
        with self._lock:
            self.state, self.failures = "closed", 0

    def failure(self) -> None:
        with self._lock:
            self.failures += 1
            if self.state == "half_open" or self.failures >= self.threshold:
                if self.state != "open":
                    self.trips += 1
                self.state, self.opened_at = "open", self._clock()

    def snapshot(self) -> dict[str, Any]:
        return {"state": self.state, "failures": self.failures, "trips": self.trips}


LLM_BREAKER = Breaker("llm")
KNOWLEDGE_BREAKER = Breaker("qdrant")


class GuardedKnowledge:
    """Knowledge search behind a breaker (Qdrant or the embedder down -> fail fast)."""

    def __init__(self, inner: Any, breaker: Breaker = KNOWLEDGE_BREAKER) -> None:
        self.inner, self.breaker = inner, breaker

    def search(self, q: Any, now: Any = None) -> Any:
        if not self.breaker.allow():
            raise BreakerOpen(self.breaker.name)
        try:
            out = self.inner.search(q, now)
        except Exception:
            self.breaker.failure()
            raise
        self.breaker.success()
        return out


class GuardedProvider:
    """The model behind a breaker: transient provider errors open it; an open breaker answers
    with ``LLMError('overloaded')`` at once, so the turn falls back to the checked summary
    instead of waiting for timeouts. Refusals and bad output are not outages."""

    def __init__(self, inner: LLMProvider, breaker: Breaker = LLM_BREAKER) -> None:
        self.inner, self.breaker = inner, breaker

    @property
    def model(self) -> str:
        return self.inner.model

    def _check(self) -> None:
        if not self.breaker.allow():
            raise LLMError("overloaded", "circuit open")

    def _failed(self, e: LLMError) -> None:
        if e.code in TRANSIENT:
            self.breaker.failure()

    async def stream_turn(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: Sequence[ToolSpec],
        effort: Effort,
        max_tokens: int,
        allow_tools: bool = True,
    ) -> AsyncIterator[StreamEvent]:
        self._check()
        try:
            async for x in self.inner.stream_turn(
                system=system,
                messages=messages,
                tools=tools,
                effort=effort,
                max_tokens=max_tokens,
                allow_tools=allow_tools,
            ):
                yield x
        except LLMError as e:
            self._failed(e)
            raise
        self.breaker.success()

    async def structured(
        self, *, system: str, prompt: str, output: type[M], effort: Effort, max_tokens: int
    ) -> tuple[M, Usage]:
        self._check()
        try:
            out = await self.inner.structured(
                system=system, prompt=prompt, output=output, effort=effort, max_tokens=max_tokens
            )
        except LLMError as e:
            self._failed(e)
            raise
        self.breaker.success()
        return out


@dataclass
class ChatMetrics:
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    turns: int = 0
    degraded: int = 0
    cancelled: int = 0
    rate_limited: int = 0
    errors: Counter[str] = field(default_factory=Counter)
    verdicts: Counter[str] = field(default_factory=Counter)
    intents: Counter[str] = field(default_factory=Counter)
    steps: Counter[str] = field(default_factory=Counter)  # "tool:status"
    latency: Counter[str] = field(default_factory=Counter)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: Decimal = Decimal(0)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def turn(
        self,
        *,
        intent: str | None,
        verdict: str | None,
        degraded: bool,
        error_code: str | None,
        steps: Sequence[tuple[str, str]],
        usage: Usage,
        cost_usd: Decimal,
        seconds: float,
    ) -> None:
        bucket = next((f"le_{b}s" for b in LATENCY_BUCKETS_S if seconds <= b), "gt_60s")
        with self._lock:
            self.turns += 1
            self.degraded += degraded
            self.cancelled += error_code == "cancelled"
            if error_code:
                self.errors[error_code] += 1
            self.verdicts[verdict or "none"] += 1
            self.intents[intent or "none"] += 1
            self.steps.update(f"{t}:{s}" for t, s in steps)
            self.latency[bucket] += 1
            self.input_tokens += usage.input_tokens
            self.output_tokens += usage.output_tokens
            self.cache_read_tokens += usage.cache_read_tokens
            self.cost_usd += cost_usd

    def limited(self) -> None:
        with self._lock:
            self.rate_limited += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "since": self.started_at.isoformat(),
                "scope": "this process only (reset on restart)",
                "turns": self.turns,
                "degraded": self.degraded,
                "cancelled": self.cancelled,
                "rate_limited": self.rate_limited,
                "errors": dict(self.errors),
                "verdicts": dict(self.verdicts),
                "intents": dict(self.intents),
                "steps": dict(sorted(self.steps.items())),
                "latency": dict(self.latency),
                "tokens": {
                    "input": self.input_tokens,
                    "output": self.output_tokens,
                    "cache_read": self.cache_read_tokens,
                },
                "cost_usd": str(self.cost_usd),
                "breakers": {
                    "llm": LLM_BREAKER.snapshot(),
                    "qdrant": KNOWLEDGE_BREAKER.snapshot(),
                },
            }


METRICS = ChatMetrics()


def log_turn(fields: dict[str, Any]) -> None:
    """One JSON line per turn: ids, intent, verdict, statuses, usage, latency. Never the text."""
    log.info("advisor_turn %s", json.dumps(fields, default=str, separators=(",", ":")))


def _qdrant_auth() -> bool | None:
    try:
        from retcom_market.rag.config import RagEnv

        return RagEnv().qdrant_api_key is not None
    except Exception:  # noqa: BLE001 - optional information only
        return None


def readiness(db: Session, knowledge: Any, redis_ok: bool) -> dict[str, Any]:
    """What the chat needs, each with ok/why. ``ready`` is false only for hard dependencies
    (database, chat tables, Redis); without the model or Qdrant the chat answers with less."""
    checks: dict[str, dict[str, Any]] = {}
    try:
        db.execute(select(1))
        checks["database"] = {"ok": True}
    except Exception as e:  # noqa: BLE001 - report, never crash the health check
        checks["database"] = {"ok": False, "why": type(e).__name__}
    try:
        have = inspect(db.get_bind()).has_table(Conversation.__tablename__, schema="app")
        checks["chat_tables"] = {
            "ok": bool(have),
            "why": None if have else "migration 0011 not applied",
        }
    except Exception as e:  # noqa: BLE001
        checks["chat_tables"] = {"ok": False, "why": type(e).__name__}
    checks["redis"] = {
        "ok": redis_ok,
        "why": None if redis_ok else "no new turns (rate limits need Redis); no live quotes",
    }
    has_key = configured()
    checks["model"] = {
        "ok": has_key and not LLM_BREAKER.blocked,
        "model": chat_model(),
        "why": None
        if has_key and not LLM_BREAKER.blocked
        else ("no API key: plain summaries only" if not has_key else "circuit open"),
    }
    kb_ok = knowledge is not None and KNOWLEDGE_BREAKER.state != "open"
    checks["knowledge"] = {
        "ok": kb_ok,
        "why": None
        if kb_ok
        else ("disabled or not configured" if knowledge is None else "circuit open"),
        "qdrant_auth": _qdrant_auth(),
    }
    hard = ("database", "chat_tables", "redis")
    return {"ready": all(checks[k]["ok"] for k in hard), "checks": checks}
