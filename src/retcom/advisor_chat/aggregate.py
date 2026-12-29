"""Turns step results into what the answer may use: an evidence registry (E1, E2, ...), the
contradictions between specialists, the turn verdict, UI cards and notices.

Cards are built from tool data only, never from model text. The model cannot change the verdict
(AC-25): entry plans keep the validation engine's verdict; analysis turns are "insufficient_data"
when no specialist had data, "conflicting_evidence" when views disagree, else "not_applicable"."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from retcom_market.specialists.contract import SpecialistResult
from retcom_market.validation import contradictions as contra
from retcom_market.validation.models import RANK

from retcom.advisor_chat import events as ev
from retcom.advisor_chat import privacy
from retcom.advisor_chat.planner import AGENT_OF, Plan
from retcom.advisor_chat.tools import ToolResult

PREFIX_LABEL = {
    "bars1d": "Daily price bars",
    "quote": "Quote",
    "fund": "Fundamentals history file",
    "fundamentals": "Fundamentals",
    "news": "News item",
    "kb": "Knowledge base",
    "doc": "Company document",
    "chain": "Option chain snapshot",
    "strategy": "Strategy registry",
    "backtest": "Backtest",
    "rec": "Published recommendation",
    "regime": "Market regime snapshot",
    "caveat": "Data caveat",
}
STEP_DATA_MAX = 20_000
HEAVY_KEYS = ("calculations", "points", "bars", "excluded")
ANALYSIS_INTENTS = frozenset(
    {
        "stock_analysis",
        "compare",
        "news_impact",
        "follow_up",
        "long_term_screen",
        "swing_ideas",
        "options_strategy",
    }
)
# SEBI's mandatory F&O risk disclosure (2023; knowledge 08-behaviour-and-compliance [Fact]).
FNO_RISK_NOTE = (
    "Risk disclosure (SEBI): 9 out of 10 individual traders in equity F&O incurred net losses. "
    "Options can lose the full premium paid."
)
FAILED_NOTE = {
    "news": "News could not be checked: the answer may miss recent events.",
    "technical": "Technical analysis failed: no price levels in this answer.",
    "fundamental": "Fundamental data was unavailable.",
    "fundtech": "The combined fundamental + technical check did not run.",
    "options": "The option chain could not be read.",
}


@dataclass
class Evidence:
    by_ref: dict[str, ev.Citation] = field(default_factory=dict)

    def add(
        self,
        ref: str,
        tool: str,
        as_of: datetime | None,
        stale: bool,
        label: str | None = None,
        url: str | None = None,
    ) -> str:
        if ref in self.by_ref:
            return self.by_ref[ref].id
        prefix = ref.split(":", 1)[0] if ":" in ref else ""
        cid = f"E{len(self.by_ref) + 1}"
        self.by_ref[ref] = ev.Citation(
            id=cid,
            kind=prefix or tool,
            ref=ref[:300],
            stale=stale,
            url=url,
            label=(label or f"{PREFIX_LABEL.get(prefix, 'Data')} ({tool})")[:200],
            as_of=as_of.isoformat() if as_of else None,
        )
        return cid

    @property
    def ids(self) -> set[str]:
        return {c.id for c in self.by_ref.values()}


@dataclass
class Aggregate:
    verdict: str
    reasons: list[str]
    contradictions: list[str]
    evidence: Evidence
    step_evidence: dict[str, list[str]]
    cards: list[ev.Card]
    notices: list[str]
    specialists: list[SpecialistResult]
    useful: bool


def specialist_of(r: ToolResult) -> SpecialistResult | None:
    if not r.ok or not isinstance(r.data, dict) or "agent" not in r.data:
        return None
    try:
        return SpecialistResult.model_validate(
            {**r.data, "started_at": r.as_of, "finished_at": r.as_of}
        )
    except ValidationError:
        return None


def register(tool: str, r: ToolResult, e: Evidence) -> list[str]:
    ids: list[str] = []
    if r.tool in ("search_knowledge", "search_documents") and r.ok:
        for it in r.data.get("results", []):
            label = " — ".join(x for x in (it.get("title"), it.get("heading")) if x)
            pub = it.get("published_at")
            ids.append(
                e.add(
                    it["citation"],
                    r.tool,
                    datetime.fromisoformat(pub) if pub else None,
                    bool(it.get("stale")),
                    label or None,
                )
            )
        return ids
    for ref in r.sources:
        ids.append(e.add(ref, tool, r.as_of, r.stale))
    return list(dict.fromkeys(ids))


def _worst(verdicts: list[str]) -> str:
    return max(verdicts, key=lambda v: RANK.get(v, -1)) if verdicts else "not_applicable"


def _facts(r: ToolResult, n: int = 8) -> list[dict[str, Any]]:
    return [
        {"label": f["label"], "value": f["value"], "unit": f.get("unit", "")}
        for f in (r.data.get("facts") or [])
        if f.get("value") not in (None, "") and not isinstance(f.get("value"), bool)
    ][:n]


def _cards(
    plan: Plan, res: dict[str, ToolResult], verdict: str, ev_of: dict[str, list[str]]
) -> list[ev.Card]:
    cards: list[ev.Card] = []
    by_sym: dict[str, dict[str, Any]] = {}
    for s in plan.steps:
        r = res.get(s.id)
        if r is None or not r.ok:
            continue
        sym = s.args.get("symbol") or s.args.get("underlying")
        d = r.data
        if s.tool == "plan_entry" and d.get("plan") and verdict in ("ok", "conditional"):
            cards.append(
                ev.Card(
                    kind="trade_plan",
                    title=f"{d['symbol']} · {d['horizon']} plan",
                    data={
                        **d["plan"],
                        "symbol": d["symbol"],
                        "horizon": d["horizon"],
                        "verdict": d["validation"]["verdict"],
                        "reward_risk": d["validation"]["reward_risk"],
                        "quote_live": d.get("quote_live"),
                        "atr_pct": d.get("atr_pct"),
                        "evidence": ev_of[s.id],
                    },
                )
            )
        elif s.tool == "get_quote" and sym:
            by_sym.setdefault(sym, {})["price"] = {
                k: d.get(k) for k in ("price", "live", "ts", "label")
            }
        elif s.tool in ("get_technicals", "get_fundamentals") and sym:
            by_sym.setdefault(sym, {})[AGENT_OF[s.tool]] = {
                "view": (d.get("view") or {}).get("bias"),
                "facts": _facts(r),
            }
        elif s.tool == "compare_symbols":
            cards.append(ev.Card(kind="metrics", title="Comparison", data=d))
        elif s.tool == "screen_long_term":
            cards.append(
                ev.Card(
                    kind="screen",
                    title="Long-term screen (research shortlist)",
                    data={k: d.get(k) for k in ("as_of", "universe", "ranked", "caveats", "method")}
                    | {"not_checked": r.missing},
                )
            )
        elif s.tool == "plan_options":
            cards.append(
                ev.Card(kind="options", title=f"{d['underlying']} defined-risk options", data=d)
            )
        elif s.tool == "review_portfolio":
            cards.append(ev.Card(kind="portfolio", title="Paper portfolio review", data=d))
        elif s.tool == "get_paper_results":
            cards.append(ev.Card(kind="portfolio", title="Paper accounts", data=d))
        elif s.tool in ("list_strategies", "strategy_attribution"):
            cards.append(ev.Card(kind="strategy", title="Strategies", data=d))
        elif s.tool == "get_recommendations":
            cards.append(
                ev.Card(kind="recommendations", title="Live paper recommendations", data=d)
            )
    for sym, data in by_sym.items():
        cards.append(ev.Card(kind="metrics", title=sym, data={"symbol": sym, **data}))
    return cards


def build(plan: Plan, res: dict[str, ToolResult]) -> Aggregate:
    e = Evidence()
    step_ev = {s.id: register(s.tool, res[s.id], e) for s in plan.steps if s.id in res}
    notices: list[str] = []
    reasons: list[str] = []
    specs: list[SpecialistResult] = []
    spec_ran = False
    for s in plan.steps:
        r = res.get(s.id)
        if r is None:
            continue
        if s.agent:
            spec_ran = True
            if not r.ok:
                notices.append(FAILED_NOTE.get(s.agent, f"{s.label} failed."))
        elif not r.ok and r.error_code not in ("not_found", "no_data"):
            notices.append(f"{s.label}: {r.message or 'unavailable'}")
        sr = specialist_of(r) if s.agent else None
        if sr is not None:
            specs.append(sr)
        if s.tool == "get_quote" and r.ok and not r.data.get("live"):
            notices.append(f"{s.args.get('symbol')}: price is the last close, not a live quote.")
    if plan.intent == "options_strategy" or any(s.tool == "plan_options" for s in plan.steps):
        notices.append(FNO_RISK_NOTE)
    if plan.dropped:
        notices.append(
            "Some checks were skipped to stay within the turn budget: "
            + ", ".join(plan.dropped[:5])
        )
    useful = any(x.status in ("ok", "partial") for x in specs)
    found = [c.detail for c in contra.find(specs, None)]

    entry = [res[s.id] for s in plan.steps if s.tool == "plan_entry" and s.id in res]
    entry_ok = [r for r in entry if r.ok]
    for r in entry_ok:
        reasons.extend(r.data["validation"]["reasons"])
        found.extend(r.data["validation"]["contradictions"])
    found = list(dict.fromkeys(found))

    if entry_ok:
        verdict = _worst([r.data["validation"]["verdict"] for r in entry_ok])
    elif entry:
        verdict = "insufficient_data"
        reasons.append("The entry plan could not be built: " + (entry[0].message or "no data"))
    elif plan.intent in ANALYSIS_INTENTS:
        verdict = "not_applicable"
        if spec_ran and not useful:
            verdict = "insufficient_data"
            reasons.append("No specialist had enough data for this question.")
        elif found:
            verdict = "conflicting_evidence"
        verdict = _special(plan, res, verdict, reasons)
    else:
        ran = [res[s.id] for s in plan.steps if s.id in res]
        verdict = "insufficient_data" if ran and not any(r.ok for r in ran) else "not_applicable"
    if found and verdict not in ("conflicting_evidence",):
        reasons.extend(f"Conflict: {c}" for c in found)
    cards = _cards(plan, res, verdict, step_ev)
    return Aggregate(
        verdict,
        list(dict.fromkeys(reasons)),
        found,
        e,
        step_ev,
        cards,
        list(dict.fromkeys(notices)),
        specs,
        useful,
    )


def _special(plan: Plan, res: dict[str, ToolResult], verdict: str, reasons: list[str]) -> str:
    """Verdicts of the research workflows (options, screen, ideas) when nothing worse applies."""
    if verdict != "not_applicable":
        return verdict
    by_tool = {s.tool: res.get(s.id) for s in plan.steps}
    opt = by_tool.get("plan_options")
    if plan.intent == "options_strategy" and opt is not None:
        if not opt.ok:
            return "insufficient_data"
        if opt.data.get("status") == "no_trade":
            reasons.extend(opt.data.get("reasons") or [])
            return "no_suitable_setup"
        reasons.append("Research structure only: no validated option strategy behind it.")
        return "conditional"
    scr = by_tool.get("screen_long_term")
    if plan.intent == "long_term_screen" and scr is not None:
        if not scr.ok:
            return "insufficient_data"
        if not scr.data.get("ranked"):
            reasons.append("No company passed the screen with enough data coverage.")
            return "no_suitable_setup"
    recs = by_tool.get("get_recommendations")
    if plan.intent == "swing_ideas" and recs is not None and recs.ok and not recs.data["count"]:
        reasons.append("No setup passed every rule today; no live paper recommendation.")
        return "no_suitable_setup"
    return verdict


def data_pack(plan: Plan, res: dict[str, ToolResult], agg: Aggregate) -> dict[str, Any]:
    """The JSON the model receives: evidence table, verdict, and each step's result, without the
    user's amounts (``privacy``)."""
    steps = []
    for s in plan.steps:
        r = res.get(s.id)
        if r is None:
            continue
        d: Any = privacy.for_model(s.tool, r.data)
        if len(json.dumps(d, default=str)) > STEP_DATA_MAX and isinstance(d, dict):
            d = {k: v for k, v in d.items() if k not in HEAVY_KEYS}
            if len(json.dumps(d, default=str)) > STEP_DATA_MAX:
                d = {"note": "result too large to include; use the cards"}
        steps.append(
            {
                "step": s.id,
                "tool": s.tool,
                "label": s.label,
                "ok": r.ok,
                "error": None if r.ok else r.message,
                "evidence": agg.step_evidence.get(s.id, []),
                "as_of": r.as_of.isoformat() if r.as_of else None,
                "stale": r.stale,
                "missing": r.missing,
                "data": d,
            }
        )
    return {
        "intent": plan.intent,
        "symbols": plan.symbols,
        "horizon": plan.horizon,
        "verdict": agg.verdict,
        "verdict_reasons": [privacy.clean_text(x) for x in agg.reasons],
        "contradictions": agg.contradictions,
        "notices": agg.notices,
        "evidence": [c.model_dump(exclude={"url"}) for c in agg.evidence.by_ref.values()],
        "results": steps,
    }
