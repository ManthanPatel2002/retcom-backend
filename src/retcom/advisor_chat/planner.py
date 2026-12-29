"""Routing policy (``defaults/routing.toml``) and the per-turn plan built from it.

A plan is a list of steps in waves: wave 1 runs the intent's fixed steps for the detected symbols;
wave 2 runs the ``from`` steps on symbols taken from a wave-1 result (top N of a screen, say).
Tool names are checked against the registry when the policy loads."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from retcom.advisor_chat.intents import INDEXES, INTENTS, Idea, IntentResult
from retcom.advisor_chat.tools import REGISTRY

ArgValue = str | int | bool

# Tool -> (specialist agent shown in the UI). Other tools show as tool/knowledge/workflow steps.
AGENT_OF = {
    "get_technicals": "technical",
    "get_fundamentals": "fundamental",
    "get_news": "news",
    "get_fundtech": "fundtech",
    "get_option_chain": "options",
}
KNOWLEDGE = frozenset({"search_knowledge", "search_documents"})
WORKFLOW = frozenset(
    {
        "plan_entry",
        "plan_options",
        "compare_symbols",
        "review_portfolio",
        "screen_long_term",
        "strategy_attribution",
    }
)
# Where a "from" step finds its symbols: tool -> (list key in data, symbol key in each item).
SYMBOL_LISTS = {
    "screen_long_term": ("ranked", "symbol"),
    "get_recommendations": ("items", "symbol"),
}
TEXT_MAX = 300


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StepCfg(_Strict):
    tool: str
    per_symbol: bool = False
    args: dict[str, ArgValue] = {}
    from_: str | None = Field(default=None, alias="from")
    top: int = Field(default=3, ge=1, le=5)


class IntentCfg(_Strict):
    steps: list[StepCfg] = []
    llm_tools: list[str] = []
    needs_symbol: bool = False


class Budgets(_Strict):
    max_steps: int = Field(ge=1, le=40)
    max_parallel: int = Field(ge=1, le=8)
    max_llm_tool_calls: int = Field(ge=0, le=20)
    max_symbols: int = Field(ge=1, le=4)


class RoutingCfg(_Strict):
    budgets: Budgets
    intent: dict[str, IntentCfg]

    @model_validator(mode="after")
    def _known(self) -> RoutingCfg:
        missing = set(INTENTS) - set(self.intent)
        extra = set(self.intent) - set(INTENTS)
        if missing or extra:
            raise ValueError(f"routing intents mismatch: missing {missing}, unknown {extra}")
        for name, ic in self.intent.items():
            for t in [s.tool for s in ic.steps] + ic.llm_tools:
                if t not in REGISTRY:
                    raise ValueError(f"{name}: unknown tool {t}")
            for s in ic.steps:
                if s.from_ is not None and s.from_ not in SYMBOL_LISTS:
                    raise ValueError(f"{name}: {s.tool} takes symbols from unsupported {s.from_}")
        return self


@lru_cache(maxsize=1)
def load() -> RoutingCfg:
    text = resources.files("retcom.advisor_chat").joinpath("defaults/routing.toml").read_text()
    return RoutingCfg.model_validate(tomllib.loads(text))


@dataclass(frozen=True)
class Step:
    id: str
    tool: str
    args: dict[str, Any]
    kind: Literal["specialist", "tool", "knowledge", "workflow"]
    label: str
    agent: str | None = None
    wave: int = 1


@dataclass
class Plan:
    intent: str
    symbols: list[str]
    horizon: str | None
    steps: list[Step]
    pending: list[StepCfg] = field(default_factory=list)  # wave-2 "from" steps
    llm_tools: frozenset[str] = frozenset()
    dropped: list[str] = field(default_factory=list)  # over budget, reported to the user


def _kind(tool: str) -> Literal["specialist", "tool", "knowledge", "workflow"]:
    if tool in AGENT_OF:
        return "specialist"
    if tool in KNOWLEDGE:
        return "knowledge"
    if tool in WORKFLOW:
        return "workflow"
    return "tool"


def _fields(tool: str) -> set[str]:
    return set(REGISTRY[tool].input_model.model_fields)


def step_args(
    s: StepCfg, symbol: str | None, symbols: list[str], horizon: str | None, text: str
) -> dict[str, Any]:
    f = _fields(s.tool)
    args: dict[str, Any] = {
        k: (v.replace("{text}", text[:TEXT_MAX]) if isinstance(v, str) else v)
        for k, v in s.args.items()
    }
    if symbol is not None:
        for key in ("symbol", "underlying"):
            if key in f:
                args.setdefault(key, symbol)
    if "symbols" in f:
        args.setdefault("symbols", symbols)
    if "horizon" in f and horizon is not None:
        args.setdefault("horizon", horizon)
    return args


def _label(tool: str, args: dict[str, Any]) -> str:
    sym = args.get("symbol") or args.get("underlying")
    name = AGENT_OF.get(tool, tool).replace("_", " ")
    return f"{name} · {sym}" if sym else name


def build(
    res: IntentResult,
    text: str,
    context_symbols: list[str] | None = None,
    cfg: RoutingCfg | None = None,
    idea: Idea | None = None,
) -> Plan:
    """The plan for one turn. ``context_symbols`` (from the conversation) are used for follow-ups
    when the message names none. Stocks only for stock tools; indexes only for options. An open
    ``idea`` is always read first, with its company's news."""
    cfg = cfg or load()
    ic = cfg.intent[res.intent]
    symbols = res.symbols or (context_symbols or [] if res.intent == "follow_up" else [])
    symbols = symbols[: cfg.budgets.max_symbols]
    stocks = [s for s in symbols if s not in INDEXES.values()]
    plan = Plan(res.intent, symbols, res.horizon, [], llm_tools=frozenset(ic.llm_tools))
    n = 0
    wanted = list(ic.steps)
    if idea is not None:
        n = 1
        plan.steps.append(
            Step("s1", "get_idea", {"rec_id": idea.id}, "tool", f"selected idea · {idea.symbol}")
        )
        if idea.symbol in stocks and all(s.tool != "get_news" for s in wanted):
            wanted.append(StepCfg(tool="get_news", per_symbol=True))
    for s in wanted:
        if s.from_ is not None:
            plan.pending.append(s)
            continue
        targets: list[str | None]
        if s.per_symbol:
            pool = symbols if s.tool in ("get_option_chain", "plan_options") else stocks
            targets = list(pool)
        else:
            targets = [None]
        for sym in targets:
            args = step_args(s, sym, stocks, res.horizon, text)
            if n >= cfg.budgets.max_steps:
                plan.dropped.append(_label(s.tool, args))
                continue
            n += 1
            plan.steps.append(
                Step(
                    f"s{n}", s.tool, args, _kind(s.tool), _label(s.tool, args), AGENT_OF.get(s.tool)
                )
            )
    return plan


def expand(plan: Plan, results: dict[str, Any], cfg: RoutingCfg | None = None) -> list[Step]:
    """Wave-2 steps from wave-1 results. ``results``: step id -> ToolResult."""
    cfg = cfg or load()
    out: list[Step] = []
    n = len(plan.steps)
    by_tool = {st.tool: results.get(st.id) for st in plan.steps}
    for s in plan.pending:
        src = by_tool.get(s.from_ or "")
        if src is None or not src.ok:
            continue
        list_key, sym_key = SYMBOL_LISTS[s.from_ or ""]
        syms = [i.get(sym_key) for i in (src.data.get(list_key) or []) if isinstance(i, dict)]
        for sym in [x for x in dict.fromkeys(syms) if isinstance(x, str)][: s.top]:
            args = step_args(s, sym, [sym], plan.horizon, "")
            if n >= cfg.budgets.max_steps:
                plan.dropped.append(_label(s.tool, args))
                continue
            n += 1
            out.append(
                Step(
                    f"s{n}",
                    s.tool,
                    args,
                    _kind(s.tool),
                    _label(s.tool, args),
                    AGENT_OF.get(s.tool),
                    wave=2,
                )
            )
    plan.steps.extend(out)
    return out
