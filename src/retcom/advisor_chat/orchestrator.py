"""One chat turn: intent -> plan -> specialists and tools (parallel) -> aggregate and verdict ->
the advisor's checked answer -> cards and citations. Yields advisor-event.v1 events.

Degradation: a failed specialist becomes a notice; no market data means no levels; when the model
is down, times out or refuses, the answer is a plain summary of the checked data (degraded=True).
The caller (API, M9) persists ``TurnState`` after the stream ends."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from retcom.advisor_chat import aggregate, executor, intents, planner, synthesis
from retcom.advisor_chat import events as ev
from retcom.advisor_chat.tools import ToolContext, ToolResult
from retcom.advisor_chat.tools import data as tdata
from retcom.config import Settings
from retcom.llm.provider import ErrorCode, LLMError, LLMProvider
from retcom.llm.types import Usage

log = logging.getLogger(__name__)

EXECUTION_TEXT = (
    "I can't place, execute or automate trades: this app is for research and paper trading "
    "only. I can analyse a stock, check a setup, or build a paper plan with entry, stop and "
    "risk for you to review."
)
LIFECYCLE_TEXT = (
    "I can't approve, promote, retire or roll back a strategy: those changes need the recorded "
    "backtest and paper gates and are made by you in the app (AI Agents → Strategy Factory). I "
    "can show a strategy's gate results, lineage and what approval would still need."
)
OFF_TOPIC_TEXT = (
    "I can only help with Indian market research: stocks, F&O, strategies, risk and your paper "
    "portfolio. Ask me about a company, a setup or a concept."
)
NO_SYMBOL_TEXT = "Which company do you mean? Please give the NSE symbol or the company name."
PREFS_UNAVAILABLE = "I can't save preferences yet, so I won't assume anything you didn't say."
SUMMARY = " This is a plain summary of the checked data."
BUSY_TEXT = "The free AI models are busy right now. Please try again in a few minutes."
# Why there is no AI-written answer, in the user's words (code from the provider).
WHY: dict[ErrorCode, str] = {
    "not_configured": "The AI writer is not set up: OPENROUTER_API_KEY is missing on the server.",
    "auth": "OpenRouter refused the API key. Check OPENROUTER_API_KEY on the server.",
    "budget": "Today's AI request limit is used up. It resets at 05:30 IST.",
    "timeout": "The AI model took too long.",
    "refusal": "The AI model declined to write this answer.",
    "invalid_output": "The AI model sent an answer that could not be read.",
}
MAX_CITATIONS = 20
MAX_LOOKUP_WORDS = 40


@dataclass
class TurnRequest:
    text: str
    conversation_id: str
    request_id: str
    history: list[dict[str, Any]] = field(default_factory=list)  # API messages, final texts only
    context_symbols: list[str] = field(default_factory=list)
    idea: intents.Idea | None = None  # the published idea the user has open


@dataclass
class TurnState:
    """Everything the API stores after the turn (no raw tool payloads in messages)."""

    intent: intents.IntentResult | None = None
    plan: planner.Plan | None = None
    results: dict[str, ToolResult] = field(default_factory=dict)
    trace: list[executor.TraceRow] = field(default_factory=list)
    agg: aggregate.Aggregate | None = None
    synth: synthesis.Synthesis = field(default_factory=synthesis.Synthesis)
    usage: Usage = field(default_factory=Usage)
    cost_usd: Decimal = Decimal(0)
    final_text: str = ""
    cards: list[ev.Card] = field(default_factory=list)
    citations: list[ev.Citation] = field(default_factory=list)
    error_code: str | None = None


ProviderFactory = Callable[[], LLMProvider]
PreferenceHook = Callable[[str], str]


def make_lookup(db: Session) -> intents.Lookup:
    """Symbol lookup over the security master. Lowercase words match exact symbols only."""
    cache: dict[str, list[str]] = {}
    calls = 0

    def lookup(word: str) -> list[str]:
        nonlocal calls
        key = word.upper()
        if word in cache:
            return cache[word]
        if calls >= MAX_LOOKUP_WORDS:
            return []
        calls += 1
        rows = [r for r in tdata.resolve(db, key, limit=6) if r["kind"] == "EQ"]
        syms = [r["symbol"] for r in rows]
        if key in syms:
            syms = [key, *[s for s in syms if s != key]]
        elif not word[:1].isupper():
            syms = []  # name match only for capitalised words or model-given names
        cache[word] = syms[:5]
        return cache[word]

    return lookup


def _usage_dict(u: Usage, cost: Decimal) -> dict[str, Any]:
    return {
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "cache_read_tokens": u.cache_read_tokens,
        "cost_usd": str(cost),
    }


def _citations(text: str, agg: aggregate.Aggregate) -> list[ev.Citation]:
    by_id = {c.id: c for c in agg.evidence.by_ref.values()}
    cited = [by_id[i] for i in synthesis.cited_ids(text) if i in by_id]
    return (cited or list(by_id.values()))[:MAX_CITATIONS]


def _plan_event(plan: planner.Plan) -> ev.Plan:
    return ev.Plan(steps=[ev.PlanStep(id=s.id, label=s.label, kind=s.kind) for s in plan.steps])


async def run_turn(
    req: TurnRequest,
    ctx: ToolContext,
    settings: Settings,
    provider_factory: ProviderFactory,
    state: TurnState,
    on_preference: PreferenceHook | None = None,
) -> AsyncIterator[
    ev.Meta
    | ev.Plan
    | ev.AgentStatus
    | ev.ToolStatus
    | ev.Delta
    | ev.ValidationEv
    | ev.Cards
    | ev.Citations
    | ev.Done
    | ev.ErrorEv
]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settings.advisor_turn_timeout_s
    provider: LLMProvider | None = None
    why: ErrorCode | None = None
    try:
        provider = provider_factory()
    except LLMError as e:
        why = e.code

    ctx.extras["user_text"] = req.text  # tools that need the user's own consent check it
    # 1. intent (rules; the model only when the rules cannot decide)
    lookup = make_lookup(ctx.db)
    res = intents.detect(req.text, lookup, bool(req.history))
    if req.idea is not None:
        res = intents.about_idea(res, req.text, req.idea)
    if res.source == "default" and provider is not None and res.clarify is None:
        try:
            guess, u = await asyncio.wait_for(
                provider.structured(
                    system=intents.INTENT_SYSTEM,
                    prompt=req.text,
                    output=intents.IntentGuess,
                    effort=settings.advisor_intent_effort,
                    max_tokens=2048,
                ),
                timeout=20,
            )
            state.usage.add(u)
            state.cost_usd = state.usage.cost_usd
            res = intents.apply_guess(res, guess, lookup)
        except (LLMError, TimeoutError):
            pass  # keep the rules' default
    state.intent = res
    yield ev.Meta(
        request_id=req.request_id,
        conversation_id=req.conversation_id,
        intent=res.intent,
        symbols=res.symbols,
        horizon=res.horizon,
    )

    # 2. answers that need no data
    fixed: str | None = None
    if res.clarify:
        fixed = res.clarify
    elif res.intent == "out_of_scope":
        fixed = (
            EXECUTION_TEXT
            if intents.is_execution_request(req.text)
            else LIFECYCLE_TEXT
            if intents.is_lifecycle_request(req.text)
            else OFF_TOPIC_TEXT
        )
    elif res.intent == "preference_update":
        fixed = on_preference(req.text) if on_preference else PREFS_UNAVAILABLE
    else:
        cfg = planner.load()
        stocks = [s for s in res.symbols if s not in intents.INDEXES.values()]
        if cfg.intent[res.intent].needs_symbol and not stocks:
            fixed = NO_SYMBOL_TEXT
    if fixed is not None:
        state.final_text = fixed
        yield ev.ValidationEv(verdict="not_applicable")
        yield ev.Done(final_text=fixed, usage=_usage_dict(state.usage, state.cost_usd))
        return

    # 3. plan and run (two waves at most; no agent calls another)
    plan = planner.build(res, req.text, req.context_symbols, idea=req.idea)
    state.plan = plan
    yield _plan_event(plan)
    async for step_event in executor.run(
        plan.steps, ctx, state.results, state.trace, cfg.budgets.max_parallel
    ):
        yield step_event
    wave2 = planner.expand(plan, state.results)
    if wave2:
        yield _plan_event(plan)
        async for step_event in executor.run(
            wave2, ctx, state.results, state.trace, cfg.budgets.max_parallel
        ):
            yield step_event

    # 4. aggregate: evidence, contradictions, verdict (fixed before the model writes)
    agg = aggregate.build(plan, state.results)
    state.agg = agg
    yield ev.ValidationEv(
        verdict=agg.verdict,
        reasons=agg.reasons[:10],
        contradictions=agg.contradictions[:10],
    )

    # 5. the answer
    out = state.synth
    pack = aggregate.data_pack(plan, state.results, agg)
    if provider is not None:
        try:
            async with asyncio.timeout_at(deadline):
                async for d in synthesis.run(
                    provider,
                    plan=plan,
                    agg=agg,
                    pack=pack,
                    question=req.text,
                    history=req.history,
                    ctx=ctx,
                    out=out,
                    effort=settings.advisor_effort,
                    max_tokens=settings.advisor_max_tokens,
                    max_iterations=settings.advisor_max_iterations,
                    max_tool_calls=cfg.budgets.max_llm_tool_calls,
                ):
                    yield d
        except TimeoutError:
            why = "timeout"
        except LLMError as e:
            log.warning("advisor synthesis failed: %s (%s)", e.code, e.detail)
            why = e.code
    if why is None and not out.final_text:
        why = "invalid_output"
    if why is not None:
        out.degraded = True
        out.final_text = synthesis.fallback_text(plan, agg, state.results)
        out.notices.append(WHY.get(why, BUSY_TEXT) + SUMMARY)
    state.usage.add(out.usage)
    state.cost_usd = state.usage.cost_usd
    state.final_text = out.final_text
    state.cards = agg.cards
    state.citations = _citations(out.final_text, agg)
    if state.cards:
        yield ev.Cards(cards=state.cards)
    if state.citations:
        yield ev.Citations(items=state.citations)
    yield ev.Done(
        final_text=out.final_text,
        notices=list(dict.fromkeys(agg.notices + out.notices)),
        usage=_usage_dict(state.usage, state.cost_usd),
        degraded=out.degraded,
    )


async def safe_turn(
    req: TurnRequest,
    ctx: ToolContext,
    settings: Settings,
    provider_factory: ProviderFactory,
    state: TurnState,
    on_preference: PreferenceHook | None = None,
) -> AsyncIterator[Any]:
    """``run_turn`` that never raises: an unexpected failure ends the stream with a generic
    error event; details go to the server log only."""
    try:
        async for e in run_turn(req, ctx, settings, provider_factory, state, on_preference):
            yield e
    except Exception as e:
        log.exception("advisor turn failed: %s", type(e).__name__)
        state.error_code = "internal_error"
        yield ev.ErrorEv(code="internal_error", message="Something went wrong. Please try again.")
